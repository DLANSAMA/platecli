"""The Textual application shell for ``plate tui``.

``PlateApp`` wires the injected ``TuiDeps`` into the screens and owns global
bindings and the stylesheet. It holds no domain logic: the dashboard fetches
through ``TuiDeps.get_status_provider()`` (a ``StatusService`` in production, a
scripted fake in pilot tests), and starting a print is the confirm modal's job
alone (``screens/confirm.py``).

The status fetch never raises (``StatusService`` captures failures into a
``StatusSnapshot(ok=False)``), so a printer error renders inline instead of
crashing the app; process termination never happens here (that lives only in
``cli.py``). Pipeline and job workers catch ``BambuError`` and render it inline,
and ``q`` refuses to quit while an upload/print-start worker is still running.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

from textual.app import App
from textual.binding import Binding
from textual.screen import ModalScreen

from bambu_cli.interactive.core import preflight_problem
from bambu_cli.textsafe import display_safe
from bambu_cli.tui.deps import TuiDeps
from bambu_cli.tui.keymap import HELP_ALT_KEY, HELP_KEY, QUIT_KEY
from bambu_cli.tui.screens.confirm import ConfirmModal
from bambu_cli.tui.screens.dashboard import DashboardScreen
from bambu_cli.tui.screens.help import HelpScreen
from bambu_cli.tui.screens.monitor import MonitorScreen
from bambu_cli.tui.screens.prepare import PreflightErrorScreen, PrepareScreen
from bambu_cli.tui.screens.profiles import ProfileSwitchModal
from bambu_cli.tui.theme import THEMES, resolve_theme
from bambu_cli.tui.widgets.topbar import TopBar

_CSS_PATH = Path(__file__).with_name("styles.tcss")


class PlateApp(App):
    """Full-screen terminal UI for platecli (dashboard, prepare, confirm, monitor)."""

    CSS_PATH = _CSS_PATH
    TITLE = "platecli"
    ENABLE_COMMAND_PALETTE = False

    # Only help and ctrl+q stay bound app-wide; navigation bindings live on
    # the specific screens that support them so modals and editing forms cannot
    # accidentally push screens or exit.
    BINDINGS = [
        Binding(QUIT_KEY, "quit", "Quit", show=False, priority=True),
        Binding(HELP_KEY, "help", "Help", show=False),
        Binding(HELP_ALT_KEY, "help", "Help", show=False),
    ]

    def __init__(self, args: argparse.Namespace, deps: TuiDeps | None = None) -> None:
        super().__init__()
        for theme in THEMES:
            self.register_theme(theme)
        self.theme = resolve_theme()
        # Textual itself reads TEXTUAL_THEME as the reactive's starting value,
        # before our themes are registered. When that is the name we just
        # resolved, the assignment above changes nothing, no watcher runs, and
        # the app keeps the fallback dark styling under a light theme name.
        # Re-apply it explicitly so the theme's classes and CSS are set.
        self.mutate_reactive(App.theme)
        self._args = args
        self._deps = deps if deps is not None else TuiDeps()
        # True while an upload / print-start worker is running: quitting then
        # would abandon a physical action mid-flight, so the quit binding
        # refuses instead (the modal re-enables it when the worker returns).
        self._job_in_flight = False
        self._profile_switch_in_flight = False
        self._profile_switch_epoch = 0
        self._profile_switch_target: str | None = None

    def on_mount(self) -> None:
        self.push_screen(
            DashboardScreen(
                self._args,
                self._deps.get_status_provider(),
                control_service=self._deps.get_control_service(),
            ),
        )
        if not bool(getattr(self._args, "sim", False)) and self._needs_initial_profile_choice():
            self.push_screen(ProfileSwitchModal(required=True), self._on_profile_selected)

    def _needs_initial_profile_choice(self) -> bool:
        from bambu_cli.config import has_unresolved_multi_printer
        from bambu_cli.context import current_printer_name, current_raw_config

        return current_printer_name() is None and has_unresolved_multi_printer(current_raw_config())

    @property
    def profile_switch_target(self) -> str | None:
        """The profile a switch is moving to, or ``None`` when none is in flight."""
        return self._profile_switch_target if self._profile_switch_in_flight else None

    def _refresh_topbars(self) -> None:
        for screen in self.screen_stack:
            if isinstance(screen, DashboardScreen) and screen.is_mounted:
                screen.query_one("#topbar", TopBar).refresh_printer()

    def _can_switch_profile(self) -> bool:
        """Refuse profile switching during an in-flight job/switch or active prepare/confirm/monitor flow."""
        if self._job_in_flight or self._profile_switch_in_flight:
            return False
        if isinstance(self.screen, (ModalScreen, PrepareScreen, ConfirmModal, MonitorScreen)):
            return False
        return not any(isinstance(screen, (PrepareScreen, ConfirmModal, MonitorScreen)) for screen in self.screen_stack)

    def action_switch_profile(self) -> None:
        """Open the printer profile picker from the dashboard."""
        if not self._can_switch_profile():
            if self._job_in_flight:
                self.notify("Upload in progress — wait for it to finish before switching printers.", severity="warning")
            elif self._profile_switch_in_flight:
                self.notify("Switching printer — wait for it to finish before switching again.", severity="warning")
            return
        self.push_screen(ProfileSwitchModal(), self._on_profile_selected)

    def _on_profile_selected(self, chosen: str | None) -> None:
        if not chosen:
            return
        if self._profile_switch_in_flight:
            self.notify("Switching printer — wait for it to finish before switching again.", severity="warning")
            return
        from bambu_cli.context import current_printer_name

        if chosen == current_printer_name():
            return
        self._profile_switch_in_flight = True
        self._profile_switch_target = chosen
        self._profile_switch_epoch += 1
        self._refresh_topbars()
        epoch = self._profile_switch_epoch
        had_printer_attr = hasattr(self._args, "printer")
        prev_printer = getattr(self._args, "printer", None)
        self._args.printer = chosen
        self.run_worker(
            lambda: self._switch_profile_worker(
                chosen,
                epoch=epoch,
                had_printer_attr=had_printer_attr,
                prev_printer=prev_printer,
            ),
            thread=True,
            exclusive=True,
            group="profile-switch",
            name="profile-switch",
            exit_on_error=False,
        )

    def _switch_profile_worker(
        self,
        printer_name: str,
        *,
        epoch: int | None = None,
        had_printer_attr: bool = True,
        prev_printer: str | None = None,
    ) -> None:
        error: str | None = None
        try:
            provider = self._deps.get_status_provider()
            switcher = getattr(provider, "switch_profile", None)
            if callable(switcher):
                switcher(printer_name)
            else:
                from bambu_cli.config import apply_config, is_multi_printer_config
                from bambu_cli.context import current_printer_name, current_raw_config

                raw = current_raw_config()
                if not raw or not is_multi_printer_config(raw):
                    raise ValueError(f"Could not switch printer profile to '{printer_name}'.")
                apply_config(raw, printer_name=printer_name)
                if current_printer_name() is None:
                    raise ValueError(f"Could not switch printer profile to '{printer_name}'.")
        except Exception as exc:  # noqa: BLE001 -- never crash the UI on a switch error
            error = str(exc) or f"Could not switch printer profile to '{printer_name}'."
        try:
            self.call_from_thread(
                self._finish_profile_switch,
                printer_name,
                error,
                epoch=epoch,
                had_printer_attr=had_printer_attr,
                prev_printer=prev_printer,
            )
        except RuntimeError:
            pass

    def _finish_profile_switch(
        self,
        printer_name: str,
        error: str | None,
        *,
        epoch: int | None = None,
        had_printer_attr: bool = True,
        prev_printer: str | None = None,
    ) -> None:
        if epoch is not None and epoch != self._profile_switch_epoch:
            return
        self._profile_switch_in_flight = False
        safe_name = display_safe(printer_name)
        if error is not None:
            if had_printer_attr:
                self._args.printer = prev_printer
            elif hasattr(self._args, "printer"):
                delattr(self._args, "printer")
            self._refresh_topbars()
            self.notify(display_safe(error), severity="error", markup=False)
            return
        self._args.printer = printer_name
        for screen in self.screen_stack:
            if isinstance(screen, DashboardScreen):
                screen.on_profile_switched()
        self.notify(f"Switched printer to {safe_name}.", markup=False)

    def _can_push_screen(self, target_types: type[Any] | tuple[type[Any], ...]) -> bool:
        """Refuse pushing a top-level flow over a busy screen, modal, or duplicate."""
        if getattr(self.screen, "busy_with_job", False):
            return False
        if isinstance(self.screen, ModalScreen):
            return False
        return not any(isinstance(screen, target_types) for screen in self.screen_stack)

    def action_new_print(self) -> None:
        """Open the prepare flow — or explain why the printer is not configured yet.

        Checks only printer configuration (shared ``interactive.core.preflight_problem``)
        so pre-sliced files can still be prepared and printed without OrcaSlicer;
        ``PrepareScreen`` surfaces a non-blocking notice and checks OrcaSlicer
        when a sliceable model is prepared.
        """
        if not self._can_push_screen((PrepareScreen, PreflightErrorScreen)):
            return
        problem = preflight_problem(self._args)
        if problem:
            self.push_screen(PreflightErrorScreen(problem))
            return
        self.push_screen(PrepareScreen(self._args, self._deps))

    def set_job_in_flight(self, value: bool) -> None:
        self._job_in_flight = bool(value)

    @property
    def job_in_flight(self) -> bool:
        return self._job_in_flight

    def action_help(self) -> None:
        """Open the key reference (never stacks a second copy).

        Refused while the top screen is busy with a job worker: an overlay
        pushed over the confirm modal would take the top-of-stack away from it,
        and a screen that is not on top cannot dismiss itself with its result.
        The modal repairs that case anyway (see ``ConfirmModal._job_done``), but
        the honest fix is not to cover a screen that is mid-transaction.
        """
        if isinstance(self.screen, HelpScreen):
            return
        if getattr(self.screen, "busy_with_job", False):
            self.notify("Finishing the upload — try help again in a moment.", severity="warning")
            return
        self.push_screen(HelpScreen())

    def action_monitor(self) -> None:
        """Watch the running job. Leaving the monitor never stops the print."""
        self.open_monitor()

    def open_monitor(self, *, expect_start: bool = False) -> None:
        if not self._can_push_screen(MonitorScreen):
            return
        self.push_screen(MonitorScreen(self._args, self._deps, expect_start=expect_start))

    def action_refresh(self) -> None:
        # Delegate to the active screen when it can refresh (the dashboard).
        screen: Any = self.screen
        refresh = getattr(screen, "refresh_status", None)
        if callable(refresh):
            refresh()

    async def on_unmount(self) -> None:
        await asyncio.to_thread(self._cleanup_resources)

    def _cleanup_resources(self) -> None:
        self.release_mqtt()
        self.close_pipeline()

    def release_mqtt(self) -> None:
        """Tear down the dashboard MQTT session. Idempotent."""
        provider = getattr(self._deps, "status_provider", None)
        closer = getattr(provider, "close", None)
        if callable(closer):
            closer()

    def close_pipeline(self) -> None:
        """Release cached STEP conversion directories held by the pipeline. Idempotent."""
        pipeline = getattr(self._deps, "pipeline", None)
        closer = getattr(pipeline, "close", None)
        if callable(closer):
            closer()

    async def action_quit(self) -> None:
        """Quit, unless a job worker is mid-flight (then say so and stay)."""
        if self._job_in_flight:
            self.notify("Upload in progress — wait for it to finish.", severity="warning")
            return
        await asyncio.to_thread(self._cleanup_resources)
        self.exit()


def run_app(args: argparse.Namespace, deps: TuiDeps | None = None) -> None:
    """Construct and run the Textual app (blocks until the user quits).

    Kept as a plain function so ``entry.cmd_tui`` imports Textual only when it
    actually launches the UI, and so tests can drive ``PlateApp`` directly via
    ``run_test()`` without going through this blocking call.
    """
    app = PlateApp(args, deps)
    try:
        app.run()
    finally:
        app._cleanup_resources()
