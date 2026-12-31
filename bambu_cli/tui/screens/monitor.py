"""Live job monitor: poll printer status until the print reaches a terminal state.

The poll loop runs in a Textual *thread* worker because ``printer.status()``
blocks on a ``threading.Event``; it is cancelled through a ``threading.Event``
that ``on_unmount`` sets, so no worker (and no timer) outlives the screen — a
leaked worker fails the ``-W error::ResourceWarning`` CI mode. The poll interval
is injected (``TuiDeps.poll_interval``) so pilot tests never sleep.

The screen holds no domain logic: whether a state is terminal is
``MonitorService.is_terminal`` (which uses the very set
``protocols.mqtt.monitor_status`` uses), and every rendered value comes from
``services.job_view`` / ``services.temp_view``, the dashboard's own helpers, so
the two screens describe a print in the same words.

**Detaching is not cancelling.** ``Esc`` pops this screen and stops *watching*;
it never sends a stop/pause command, so a print keeps running exactly as it does
when the CLI monitor is interrupted. It returns to whatever pushed the monitor —
the dashboard via ``m``, or the prepare screen after a print was started there.
"""

from __future__ import annotations

import argparse
import threading
from datetime import datetime
from functools import partial
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Footer, Static

from bambu_cli.tui.form_focus import ReadOnlyScroll
from bambu_cli.tui.keymap import (
    BACK_KEY,
    HELP_KEY,
    PAUSE_RESUME_KEY,
    QUIT_KEY,
    REFRESH_KEY,
    STOP_PRINT_KEY,
    TOGGLE_LIGHT_KEY,
    key_label,
)
from bambu_cli.tui.screens.control_confirm import ControlConfirmModal
from bambu_cli.tui.services import (
    HEATERS,
    ControlResult,
    MonitorWatchState,
    StatusSnapshot,
    TempHistory,
    WatchPhase,
    _short_error,
    can_stop_job,
    job_view,
    pause_or_resume_action,
    temp_view,
    wifi_text,
)
from bambu_cli.tui.widgets.job_hero import JobHero
from bambu_cli.tui.widgets.temps import TempCard
from bambu_cli.tui.widgets.topbar import TopBar


class MonitorScreen(Screen):
    """Follows a running print until FINISH/FAILED/STOP/IDLE."""

    BINDINGS = [
        (REFRESH_KEY, "refresh", "Refresh"),
        (PAUSE_RESUME_KEY, "pause_resume", "Pause/Resume"),
        (STOP_PRINT_KEY, "stop_print", "Stop"),
        (TOGGLE_LIGHT_KEY, "toggle_light", "Light"),
        (BACK_KEY, "detach", "Back (keeps printing)"),
        (HELP_KEY, "app.help", "Help"),
        Binding(QUIT_KEY, "app.quit", "Quit", priority=True),
    ]

    def __init__(
        self,
        args: argparse.Namespace,
        deps: Any,
        *,
        title: str | None = None,
        expect_start: bool = False,
    ) -> None:
        super().__init__()
        self._args = args
        self._deps = deps
        self._title = title or "Watching the current job live."
        self._service = deps.get_monitor_service()
        self._control_service = deps.get_control_service()
        self._interval = float(deps.get_poll_interval())
        self._watch = MonitorWatchState(
            expect_start=expect_start,
            startup_grace_polls=int(deps.get_startup_grace_polls()),
        )
        self._cond = threading.Condition()
        self._stop: threading.Event | None = None
        self._wake_requested = False
        self._left_screen = False
        self._light_busy = False
        self._latest_snapshot: StatusSnapshot | None = None
        self._history = TempHistory()
        self.clock = datetime.now
        self.polls = 0
        self.finished = False
        self.watch_phase: WatchPhase = self._watch.phase

    def compose(self) -> ComposeResult:
        yield TopBar("Monitor", id="topbar")
        with ReadOnlyScroll(id="monitor-body"):
            yield Static(self._title, id="monitor-title", markup=False)
            yield JobHero(id="job-progress")
            with Horizontal(id="monitor-temps"):
                for key, title, *_ in HEATERS:
                    yield TempCard(title, id=f"monitor-temp-{key}")
            yield Static("", id="monitor-hint", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        self._start_polling()

    def on_screen_suspend(self) -> None:
        self._stop_polling()

    def on_screen_resume(self) -> None:
        self._start_polling()

    def on_unmount(self) -> None:
        # Stop watching; never stop the print.
        self._left_screen = True
        self._stop_polling()
        closer = getattr(self._service, "close", None)
        if callable(closer):
            closer()

    # --- polling ------------------------------------------------------------

    def _start_polling(self) -> None:
        with self._cond:
            if self._left_screen or self.finished or self._stop is not None:
                return
            stop = threading.Event()
            self._stop = stop
            self._wake_requested = False
        self.run_worker(
            partial(self._poll_worker, stop),
            thread=True,
            exclusive=True,
            group="job-monitor",
            exit_on_error=False,
        )

    def _stop_polling(self) -> None:
        with self._cond:
            stop = self._stop
            self._stop = None
            if stop is not None:
                stop.set()
            self._cond.notify_all()

    def refresh_status(self) -> None:
        """Wake an active poll wait immediately, or restart polling if stopped."""
        if self._left_screen:
            return
        if self.is_mounted:
            self.query_one("#job-progress", JobHero).border_subtitle = "refreshing…"
        with self._cond:
            if self._stop is not None and not self._stop.is_set():
                self._wake_requested = True
                if self.finished:
                    self.finished = False
                self._cond.notify_all()
                return
        self._watch.reset_for_refresh()
        self.finished = False
        self.watch_phase = self._watch.phase
        self._start_polling()

    def _poll_worker(self, stop: threading.Event) -> None:
        try:
            while True:
                with self._cond:
                    if stop.is_set():
                        return
                    self._wake_requested = False
                try:
                    snapshot = self._service.poll(self._args)
                except Exception as exc:  # noqa: BLE001 -- never leave MonitorScreen frozen on "refreshing…"
                    if stop.is_set():
                        return
                    message = str(exc).strip() or f"Monitor poll failed ({type(exc).__name__})."
                    snapshot = StatusSnapshot(ok=False, error=message)
                    phase = self._watch.observe(snapshot)
                    try:
                        self.app.call_from_thread(self._apply, snapshot, phase)
                    except RuntimeError:
                        return
                    return
                if stop.is_set():
                    return
                phase = self._watch.observe(snapshot)
                try:
                    self.app.call_from_thread(self._apply, snapshot, phase)
                except RuntimeError:
                    return
                with self._cond:
                    if stop.is_set():
                        return
                    if self._watch.stopped:
                        if self._wake_requested:
                            self._wake_requested = False
                            self._watch.reset_for_refresh()
                            continue
                        if self._stop is stop:
                            self._stop = None
                        return
                    if not self._wake_requested:
                        self._cond.wait(timeout=self._interval)
                    if stop.is_set():
                        return
        finally:
            with self._cond:
                if self._stop is stop:
                    self._stop = None

    def _apply(self, snapshot: StatusSnapshot, phase: WatchPhase) -> None:
        self.polls += 1
        if self._left_screen:
            return
        self._latest_snapshot = snapshot
        now = self.clock()
        self._history.add(snapshot)
        view = job_view(snapshot, now)
        self.query_one("#topbar", TopBar).show_status(view.badge, wifi_text(snapshot))
        hero = self.query_one("#job-progress", JobHero)
        hero.show(view)
        hero.border_subtitle = Text(
            f"updated {now:%H:%M:%S}" if snapshot.ok else f"press {key_label(REFRESH_KEY)} to retry"
        )
        for key, _title, current_key, target_key, scale in HEATERS:
            card = self.query_one(f"#monitor-temp-{key}", TempCard)
            card.show(temp_view(snapshot, current_key, target_key), self._history.series(key), scale)
        hint = self.query_one("#monitor-hint", Static)
        self.watch_phase = phase
        if phase == "finished":
            self.finished = True
            hint.update(
                f"{view.badge.label}: this job is over, so there is nothing left to watch · ctrl+r refreshes · Esc goes back"
            )
        elif phase == "start_timed_out":
            self.finished = True
            hint.update("No active job reported yet — press ctrl+r to check again · Esc goes back")
        elif phase == "waiting_for_start":
            self.finished = False
            if snapshot.ok:
                hint.update("Waiting for the printer to start the job… · ctrl+r refreshes · Esc goes back")
            else:
                hint.update(
                    "Status unavailable — still waiting for the job to start · ctrl+r refreshes · Esc goes back"
                )
        else:
            self.finished = False
            if snapshot.ok:
                hint.update("Esc detaches without stopping the print · alt+p pause/resume · alt+x stop · alt+l light")
            else:
                hint.update("Status unavailable — still watching · Esc goes back")

    # --- events -------------------------------------------------------------

    def action_refresh(self) -> None:
        """Poll immediately, or restart polling after the monitor has stopped."""
        self.refresh_status()

    def action_pause_resume(self) -> None:
        snapshot = self._latest_snapshot
        action, reason = pause_or_resume_action(snapshot)
        if action is None or snapshot is None:
            self.notify(reason or "No active or paused print.", severity="warning")
            return
        self.app.push_screen(
            ControlConfirmModal(self._args, self._control_service, action, snapshot),
            callback=self._on_control_result,
        )

    def action_stop_print(self) -> None:
        snapshot = self._latest_snapshot
        allowed, reason = can_stop_job(snapshot)
        if not allowed or snapshot is None:
            self.notify(reason or "No active or paused print to stop.", severity="warning")
            return
        self.app.push_screen(
            ControlConfirmModal(self._args, self._control_service, "stop", snapshot),
            callback=self._on_control_result,
        )

    def action_toggle_light(self) -> None:
        if self._light_busy:
            return
        self._light_busy = True
        snapshot = self._latest_snapshot
        self.run_worker(
            partial(self._light_worker, snapshot),
            thread=True,
            exclusive=True,
            group="device-light",
            exit_on_error=False,
        )

    def _light_worker(self, snapshot: StatusSnapshot | None) -> None:
        try:
            result = self._control_service.toggle_chamber_light(self._args, snapshot)
        except Exception as exc:  # noqa: BLE001 -- never crash the UI
            result = ControlResult(ok=False, action="light", message=_short_error(exc))
        self.app.call_from_thread(self._on_light_done, result)

    def _on_light_done(self, result: ControlResult) -> None:
        self._light_busy = False
        if self._left_screen or not self.is_mounted:
            return
        if result.ok:
            self.notify(result.message)
            self.refresh_status()
        else:
            self.notify(result.message, severity="warning")

    def _on_control_result(self, result: ControlResult | None) -> None:
        if result is None or self._left_screen or not self.is_mounted:
            return
        self.notify(result.message, severity="information" if result.ok else "warning")
        # Also after a refusal, so a reopened dialog starts from the current job.
        self.refresh_status()

    def action_detach(self) -> None:
        """Leave the monitor. Detaching never cancels the print or the job."""
        self.app.pop_screen()
