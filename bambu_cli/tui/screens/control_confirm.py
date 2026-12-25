"""Reusable confirmation modal for live print control (pause, resume, stop).

Modeled on ``ConfirmModal``: all MQTT command calls run in a Textual thread
worker (``thread=True``), buttons are disabled while the command is in flight,
duplicate submissions are refused, and ``Cancel`` has focus by default so an
accidental ``Enter`` press never sends a command. The service re-checks the
printer on confirm against the snapshot the dialog was opened on.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any, Literal

from textual.app import ComposeResult
from textual.containers import Horizontal, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Static

from bambu_cli.tui.form_focus import focus_initial_control
from bambu_cli.tui.keymap import BACK_KEY, HELP_KEY
from bambu_cli.tui.services import ControlResult, StatusSnapshot, _short_error, job_name

PrintControlAction = Literal["pause", "resume", "stop"]
ButtonVariant = Literal["default", "primary", "success", "warning", "error"]


@dataclass(frozen=True)
class _ControlCopy:
    border_title: str
    heading: str
    body: str
    confirm_label: str
    confirm_variant: ButtonVariant
    running_text: str


_CONTROL_COPY: dict[PrintControlAction, _ControlCopy] = {
    "pause": _ControlCopy(
        border_title="Pause print",
        heading="Pause the current print?",
        body="The printer will pause at the next safe point.",
        confirm_label="Pause print",
        confirm_variant="warning",
        running_text="Checking the printer, then sending pause…",
    ),
    "resume": _ControlCopy(
        border_title="Resume print",
        heading="Resume the paused print?",
        body="The printer will resume the current job.",
        confirm_label="Resume print",
        confirm_variant="primary",
        running_text="Checking the printer, then sending resume…",
    ),
    "stop": _ControlCopy(
        border_title="Stop print",
        heading="Stop the current print?",
        body="This cancels the print and cannot be undone.",
        confirm_label="Stop print",
        confirm_variant="error",
        running_text="Checking the printer, then sending stop…",
    ),
}


class ControlConfirmModal(ModalScreen[ControlResult | None]):
    """Confirm pause, resume, or stop before sending an MQTT command."""

    BINDINGS = [
        (BACK_KEY, "cancel", "Cancel"),
        (HELP_KEY, "app.help", "Help"),
    ]

    def __init__(
        self,
        args: argparse.Namespace,
        control_service: Any,
        action: PrintControlAction,
        snapshot: StatusSnapshot,
    ) -> None:
        super().__init__()
        self._args = args
        self._control_service = control_service
        self._action: PrintControlAction = action
        self._copy = _CONTROL_COPY[action]
        self._snapshot = snapshot
        self._job_label = job_name(snapshot)
        self._control_running = False

    def on_mount(self) -> None:
        self.query_one("#control-body").border_title = self._copy.border_title
        focus_initial_control(self, "#control-cancel")

    def compose(self) -> ComposeResult:
        detail = f"Job: {self._job_label}\n{self._copy.body}" if self._job_label else self._copy.body
        yield VerticalScroll(
            Static(self._copy.heading, id="control-title", markup=False),
            Static(detail, id="control-detail", markup=False),
            Horizontal(
                Button(
                    self._copy.confirm_label,
                    id="control-confirm",
                    variant=self._copy.confirm_variant,
                    compact=True,
                ),
                Button("Cancel", id="control-cancel", compact=True),
                id="control-buttons",
            ),
            Static("", id="control-status", markup=False),
            id="control-body",
        )
        yield Footer()

    @property
    def action_name(self) -> PrintControlAction:
        return self._action

    @property
    def busy_with_job(self) -> bool:
        """True while the MQTT command worker runs (blocks overlays like help)."""
        return self._control_running

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "control-confirm":
            self._submit()
        elif event.button.id == "control-cancel":
            self.action_cancel()

    def action_cancel(self) -> None:
        """Dismiss without sending any command (refused while in flight)."""
        if self._control_running:
            return
        self.dismiss(None)

    def _submit(self) -> None:
        if self._control_running:
            return
        self._control_running = True
        for button in self.query(Button):
            button.disabled = True
        self.query_one("#control-status", Static).update(self._copy.running_text)
        self.run_worker(
            self._control_worker,
            thread=True,
            exclusive=True,
            group="device-control",
            exit_on_error=False,
        )

    def _control_worker(self) -> None:
        try:
            handler = getattr(self._control_service, self._action)
            result = handler(self._args, self._snapshot)
            if not isinstance(result, ControlResult):
                result = ControlResult(ok=bool(result), action=self._action, message=f"{self._action.title()} sent.")
        except Exception as exc:  # noqa: BLE001 -- a worker must never crash the UI
            result = ControlResult(ok=False, action=self._action, message=_short_error(exc))
        self.app.call_from_thread(self._control_done, result)

    def _ensure_on_top(self) -> None:
        app = self.app
        for _ in range(len(app.screen_stack)):
            if app.screen is self or self not in app.screen_stack:
                return
            app.pop_screen()

    def _control_done(self, result: ControlResult) -> None:
        self._ensure_on_top()
        self._control_running = False
        if not self.is_mounted:
            return
        self.dismiss(result)
