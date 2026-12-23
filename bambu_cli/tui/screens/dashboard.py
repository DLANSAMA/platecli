"""Read-only printer dashboard: the job, the heaters and the AMS, live.

The blocking ``StatusService.fetch`` (``printer.status()`` waits on a
``threading.Event``) runs in a Textual *thread* worker so the UI never freezes;
its result is applied to the widgets on the main thread via
``App.call_from_thread`` (widget updates must not run off-thread). The service
holds one MQTT session for the process, so a refresh does not open a new TLS
connection. A refresh fires on ``r`` and on a 10 s interval that is only armed
while this screen is active (disarmed on suspend, re-armed on resume) and
cancelled on unmount — a leaked timer would trip the ``-W error::ResourceWarning``
CI mode.

A failed fetch is an ordinary ``StatusSnapshot(ok=False)`` value: the job
panel says the printer cannot be reached, and the app keeps running. Every word
and number on screen comes from a pure helper in ``tui.services``; the heater
history is a ``TempHistory`` this screen owns, so it starts empty each launch.
"""

from __future__ import annotations

import argparse
from datetime import datetime
from typing import Any

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import Screen
from textual.widgets import Button, Footer

from bambu_cli.tui.form_focus import ReadOnlyScroll
from bambu_cli.tui.keymap import (
    HELP_KEY,
    MONITOR_KEY,
    NEW_PRINT_KEY,
    QUIT_KEY,
    REFRESH_KEY,
    SWITCH_PROFILE_KEY,
    key_label,
)
from bambu_cli.tui.services import HEATERS, StatusSnapshot, TempHistory, ams_view, job_view, temp_view, wifi_text
from bambu_cli.tui.widgets.ams_strip import AmsStrip
from bambu_cli.tui.widgets.job_hero import JobHero
from bambu_cli.tui.widgets.temps import TempCard
from bambu_cli.tui.widgets.topbar import TopBar

_REFRESH_INTERVAL = 10.0


class DashboardScreen(Screen):
    """Default screen: the job, the two heaters, then the AMS trays."""

    BINDINGS = [
        (REFRESH_KEY, "refresh", "Refresh"),
        (SWITCH_PROFILE_KEY, "app.switch_profile", "Printer"),
        (NEW_PRINT_KEY, "app.new_print", "New print"),
        (MONITOR_KEY, "app.monitor", "Monitor"),
        (HELP_KEY, "app.help", "Help"),
        Binding(QUIT_KEY, "quit", "Quit", priority=True),
    ]

    def __init__(self, args: argparse.Namespace, status_provider: Any) -> None:
        super().__init__()
        self._args = args
        self._status_provider = status_provider
        self._timer: Any = None
        self._fetching = False
        self._profile_epoch = 0
        self._history = TempHistory()
        # Injected by tests that pin the ETA clock; the real screen asks the OS.
        self.clock = datetime.now

    def compose(self) -> ComposeResult:
        yield TopBar("Dashboard", id="topbar")
        with ReadOnlyScroll(id="dashboard-body"):
            yield JobHero(id="job-hero")
            with Horizontal(id="temps"):
                for key, title, *_ in HEATERS:
                    yield TempCard(title, id=f"temp-{key}")
            yield AmsStrip(id="ams-panel")
            with Horizontal(id="dashboard-actions"):
                yield Button("New print", id="dashboard-new-print", variant="primary", compact=True)
                yield Button("Monitor", id="dashboard-monitor", compact=True)
                yield Button("Refresh", id="dashboard-refresh", compact=True)
                yield Button("Help", id="dashboard-help", compact=True)
        yield Footer()

    def _needs_profile_selection(self) -> bool:
        if bool(getattr(self._args, "sim", False)):
            return False
        from bambu_cli.config import has_unresolved_multi_printer
        from bambu_cli.context import current_printer_name, current_raw_config

        return current_printer_name() is None and has_unresolved_multi_printer(current_raw_config())

    def on_mount(self) -> None:
        self._arm_timer()
        if not self._needs_profile_selection():
            self.refresh_status()

    def on_profile_switched(self) -> None:
        """Reset heater history, refresh TopBar, and fetch status for the newly active profile."""
        self._profile_epoch += 1
        self._history = TempHistory()
        self._fetching = False
        if self.is_mounted:
            self.query_one("#topbar", TopBar).refresh_printer()
            self.refresh_status()

    def _arm_timer(self) -> None:
        if self._timer is None:
            self._timer = self.set_interval(_REFRESH_INTERVAL, self.refresh_status)

    def _disarm_timer(self) -> None:
        if self._timer is not None:
            self._timer.stop()
            self._timer = None

    def on_screen_resume(self) -> None:
        self._arm_timer()

    def on_screen_suspend(self) -> None:
        self._disarm_timer()

    def on_unmount(self) -> None:
        # Cancel the interval so no timer outlives the screen (ResourceWarning).
        self._disarm_timer()

    # --- refresh plumbing ---------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        button_id = event.button.id
        app: Any = self.app
        if button_id == "dashboard-new-print":
            app.action_new_print()
        elif button_id == "dashboard-monitor":
            app.action_monitor()
        elif button_id == "dashboard-refresh":
            self.action_refresh()
        elif button_id == "dashboard-help":
            app.action_help()

    def action_refresh(self) -> None:
        self.refresh_status()

    async def action_quit(self) -> None:
        # Route through the app so the in-flight-job guard applies here too.
        await self.app.action_quit()

    def refresh_status(self) -> None:
        """Kick off a background fetch unless one is already in flight."""
        if self._fetching:
            return
        self._fetching = True
        epoch = self._profile_epoch
        self.query_one("#job-hero", JobHero).border_subtitle = "refreshing…"
        # thread=True: fetch blocks on MQTT; exit_on_error=False keeps a worker
        # exception from tearing down the app (the service already never raises,
        # but this is belt-and-braces for the safety-critical "never crash").
        self.run_worker(
            lambda: self._fetch_worker(epoch),
            thread=True,
            exclusive=True,
            group="status-fetch",
            name="status-fetch",
            exit_on_error=False,
        )

    def _fetch_worker(self, epoch: int) -> None:
        snapshot = self._status_provider.fetch(self._args)
        # Apply on the main thread; widget mutations must not run off-thread.
        try:
            self.app.call_from_thread(self._apply_snapshot, snapshot, epoch)
        except RuntimeError:
            pass

    def _apply_snapshot(self, snapshot: StatusSnapshot, epoch: int | None = None) -> None:
        if epoch is not None and epoch != self._profile_epoch:
            return
        self._fetching = False
        if not self.is_mounted:
            return
        now = self.clock()
        self._history.add(snapshot)
        view = job_view(snapshot, now)
        self.query_one("#topbar", TopBar).show_status(view.badge, wifi_text(snapshot))
        hero = self.query_one("#job-hero", JobHero)
        hero.show(view)
        hero.border_subtitle = Text(
            f"updated {now:%H:%M:%S}" if snapshot.ok else f"press {key_label(REFRESH_KEY)} to retry"
        )
        for key, _title, current_key, target_key, scale in HEATERS:
            card = self.query_one(f"#temp-{key}", TempCard)
            card.show(temp_view(snapshot, current_key, target_key), self._history.series(key), scale)
        self.query_one("#ams-panel", AmsStrip).show(ams_view(snapshot), reachable=snapshot.ok)
