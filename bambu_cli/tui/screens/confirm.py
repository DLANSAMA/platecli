"""The print-confirmation modal — the TUI's single physical-action gate.

This module is the **only** place in ``bambu_cli/tui`` that may build a job
namespace with ``confirm=True``; every other screen stops at a prepared file.
Grep ``confirm=True`` under ``bambu_cli/tui`` and exactly one call site answers:
the "Start print" button below. Upload-only takes the same path with
``confirm=False`` (the wizard's semantics: the file is uploaded, the print is
not started).

Workdir ownership (documented once, here, because it spans two screens):

* ``PrepareScreen`` creates the temp workdir and owns it until the user asks to
  print. Opening this modal *transfers* ownership (``PrepareScreen.take_result``
  clears its handle) so the sliced file survives the prepare screen's unmount.
* While this modal is open it is the sole owner. Every exit decides:
  - **Start print / Upload only** — after the job succeeds the file lives on the
    printer, so the workdir is deleted, exactly as the wizard deletes it after
    ``cmd_job`` returns.
  - **Cancel** — the wizard's decline path: ``preserve_printable`` moves the
    sliced file out of the temp dir and the "Nothing sent. Sliced file kept at
    …" message names it. Nothing is silently thrown away.
  - **Esc / back** — no decision was made, so ownership goes *back* to the
    prepare screen and the preview is still there. This is the only exit that
    neither prints nor consumes the file.
  - **App exit with the modal open** — the wizard's cancellation path deletes
    its workdir in a ``finally``; this does the same on unmount when it still
    owns the run.

A failed job keeps ownership here so the user can retry or cancel deliberately.
"""

from __future__ import annotations

import argparse
import contextlib
import io
from functools import partial
from typing import Any

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal
from textual.screen import ModalScreen
from textual.widgets import Button, Footer, Static
from textual.worker import Worker, WorkerState

from bambu_cli.errors import BambuError
from bambu_cli.interactive.core import (
    active_printer_capabilities,
    ams_change_problem,
    build_job_namespace,
    cleanup_workdir,
    decline_message,
)
from bambu_cli.operation import OperationControl, call_with_control
from bambu_cli.tui.form_focus import FormScroll, focus_initial_control
from bambu_cli.tui.keymap import BACK_KEY, HELP_ALT_KEY, HELP_KEY
from bambu_cli.tui.widgets.busy import BusyStatus

# Outcome kinds handed back to the prepare screen.
PRINTED = "printed"
UPLOADED = "uploaded"
DECLINED = "declined"
BACK = "back"

_PRINTED_MESSAGE = "Printing. Watching it live — leaving the monitor never stops the print."
_UPLOADED_MESSAGE = "Uploaded, not started. Start it from the printer's screen or with 'plate print'."
_START_UNCONFIRMED_MESSAGE = (
    "The start was sent but the printer never answered. It may be printing: check the printer before starting again."
)
_UPLOADED_ONLY_MESSAGE = "Uploaded, not started. Start it from the printer's screen."


class ConfirmOutcome:
    """What the modal decided, handed to the prepare screen's callback."""

    def __init__(self, kind: str, message: str = "", *, ams_mismatch: bool = False) -> None:
        self.kind = kind
        self.message = message
        self.ams_mismatch = ams_mismatch


class ConfirmModal(ModalScreen[ConfirmOutcome]):
    """Start print / Upload only / Cancel for an already-prepared file."""

    BINDINGS = [
        (BACK_KEY, "back", "Back"),
        (HELP_KEY, "app.help", "Help"),
        Binding(HELP_ALT_KEY, "app.help", "Help", show=False),
    ]

    def __init__(self, args: argparse.Namespace, deps: Any, state: Any, rows: Any = None) -> None:
        super().__init__()
        self._args = args
        self._deps = deps
        self._state = state
        self._rows = list(rows or [])
        self._owns = True
        self._job_running = False
        self._start_unconfirmed = False
        self._job_confirm = False
        self._ams_mismatch = False
        self._capabilities = active_printer_capabilities()

    def on_mount(self) -> None:
        self.query_one("#confirm-body").border_title = "Confirm"
        focus_initial_control(self, "#confirm-print" if self._capabilities.can_start_print else "#confirm-upload")

    def compose(self) -> ComposeResult:
        can_start = self._capabilities.can_start_print
        children: list[Any] = [
            Static(_confirm_title(), id="confirm-title", markup=False),
            Static(_summary_table(self._rows), id="confirm-summary"),
            Static(str(self._state.printable_path or ""), id="confirm-path", markup=False),
        ]
        if not can_start and self._capabilities.print_start_refusal:
            children.append(Static(self._capabilities.print_start_refusal, id="confirm-notice", markup=False))
        children.extend(
            [
                Horizontal(
                    Button(
                        "Start print",
                        id="confirm-print",
                        variant="primary" if can_start else "default",
                        disabled=not can_start,
                        compact=True,
                    ),
                    Button(
                        "Upload only",
                        id="confirm-upload",
                        variant="default" if can_start else "primary",
                        compact=True,
                    ),
                    Button("Cancel", id="confirm-cancel", compact=True),
                    id="confirm-buttons",
                ),
                BusyStatus(id="confirm-busy"),
                Static("", id="confirm-status", markup=False),
            ]
        )
        yield FormScroll(*children, id="confirm-body")
        yield Footer()

    def on_unmount(self) -> None:
        # Still owning the run at unmount means the app is going away mid-decision.
        if self._owns:
            self._owns = False
            cleanup_workdir(self._state)

    # --- events -------------------------------------------------------------

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "confirm-print":
            if not self._capabilities.can_start_print:
                return
            # The one and only place the TUI starts a print.
            self._start_job(confirm=True)
        elif event.button.id == "confirm-upload":
            self._start_job(confirm=False)
        elif event.button.id == "confirm-cancel":
            self.action_cancel()

    def action_back(self) -> None:
        """Leave without deciding: the prepare screen takes the file back."""
        if self._job_running:
            return
        self._owns = False
        self.dismiss(ConfirmOutcome(BACK, ams_mismatch=self._ams_mismatch))

    def action_cancel(self) -> None:
        """Decline: keep the sliced file the way the wizard keeps it."""
        if self._job_running:
            return
        message = _START_UNCONFIRMED_MESSAGE if self._start_unconfirmed else decline_message(self._state)
        cleanup_workdir(self._state)
        self._owns = False
        self.dismiss(ConfirmOutcome(DECLINED, message, ams_mismatch=self._ams_mismatch))

    # --- the job worker -----------------------------------------------------

    def _start_job(self, *, confirm: bool) -> None:
        if self._job_running or self._start_unconfirmed:
            return
        self._job_running = True
        self._job_confirm = confirm
        self._set_app_job_in_flight(True)
        for button in self.query(Button):
            button.disabled = True
        self.query_one("#confirm-status", Static).update("")
        self.query_one("#confirm-busy", BusyStatus).start("Uploading")
        self.run_worker(
            partial(self._job_worker, confirm),
            thread=True,
            exclusive=True,
            group="job",
            exit_on_error=False,
        )

    def _on_job_progress(self, stage: str, percent: int | None, detail: str | None) -> None:
        try:
            self.app.call_from_thread(self._apply_job_progress, stage, percent, detail)
        except RuntimeError:
            pass

    def _apply_job_progress(self, stage: str, percent: int | None, detail: str | None) -> None:
        if not self._job_running or not self.is_mounted:
            return
        self.query_one("#confirm-busy", BusyStatus).update_progress(stage, percent, detail)

    def _job_worker(self, confirm: bool) -> tuple[bool, str | None, bool]:
        error: str | None = None
        ams_mismatch = False
        # cmd_job logs to the console; inside a full-screen app that would draw
        # over the UI, so its output is captured here and a short tail of it is
        # appended to the message when the job fails (on success it is dropped —
        # the UI already says what happened).
        # NOTE: redirect_stdout/redirect_stderr are PROCESS-global, not
        # thread-local: while this worker runs, anything any other thread prints
        # lands in this buffer too. That is harmless today because no other
        # worker prints; a future one that does must not rely on stdout.
        buffer = io.StringIO()
        control = OperationControl(on_progress=self._on_job_progress)
        try:
            problem = (
                ams_change_problem(self._deps.get_ams_detector(), self._args, self._state, retries=0)
                if confirm
                else None
            )
            if problem is not None:
                ams_mismatch = True
                raise BambuError(problem)
            job_ns = build_job_namespace(self._state, self._args, confirm=confirm)
            with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
                call_with_control(self._deps.get_steps().get_job(), job_ns, control=control)
        except BambuError as exc:
            error = str(exc) or "The job failed."
            # Sent but unanswered: the printer may already be printing.
            self._start_unconfirmed = confirm and exc.extra.get("sent") is True
        except Exception as exc:  # noqa: BLE001 -- a worker must never crash the UI
            error = str(exc) or f"The job failed ({type(exc).__name__})."
        if error is not None:
            error = _with_output_tail(error, buffer.getvalue())
        return confirm, error, ams_mismatch

    def on_worker_state_changed(self, event: Worker.StateChanged) -> None:
        """Finalize the job after its thread worker has exited cleanly.

        Dismissing the modal from inside ``call_from_thread`` in ``_job_worker``
        races with Textual's unmount cleanup (``workers.cancel_node(self)``),
        which can cancel the still-returning worker thread. Handling completion
        here guarantees the worker is already in a terminal state before
        ``dismiss()`` unmounts this screen.
        """
        if event.worker.group != "job":
            return
        if event.state == WorkerState.SUCCESS:
            result = event.worker.result
            if isinstance(result, tuple) and len(result) == 3:
                confirm, error, ams_mismatch = result
                self._job_done(bool(confirm), error, ams_mismatch=bool(ams_mismatch))
            elif isinstance(result, tuple) and len(result) == 2:
                confirm, error = result
                self._job_done(bool(confirm), error)
            else:
                self._job_done(self._job_confirm, None)
        elif event.state == WorkerState.ERROR:
            exc = event.worker.error
            message = str(exc) if exc else "The job failed."
            self._job_done(self._job_confirm, message)
        elif event.state == WorkerState.CANCELLED:
            self._job_running = False
            self._set_app_job_in_flight(False)

    @property
    def busy_with_job(self) -> bool:
        """True while the job worker runs — nothing may be pushed over us then.

        Read by ``PlateApp.action_help``: a modal that is not top-of-stack
        cannot deliver its outcome, so overlays are refused for this window.
        """
        return self._job_running

    def _ensure_on_top(self) -> None:
        """Pop anything stacked above this modal so ``dismiss`` is accepted.

        Textual ignores ``dismiss()`` from a screen that is not on top, and the
        worker's completion callback would then be swallowed — leaving the modal
        frozen with its buttons disabled and the run's outcome lost. Runs on the
        main thread (from ``on_worker_state_changed``), so touching the stack is safe.
        """
        app = self.app
        for _ in range(len(app.screen_stack)):
            if app.screen is self or self not in app.screen_stack:
                return
            app.pop_screen()

    def _job_done(self, confirm: bool, error: str | None, *, ams_mismatch: bool = False) -> None:
        # An overlay (today: the help screen) may have been pushed over us while
        # the worker ran; take the top back before reporting anything.
        self._ensure_on_top()
        self._job_running = False
        self._set_app_job_in_flight(False)
        if ams_mismatch:
            self._ams_mismatch = True
        if self.is_mounted:
            self.query_one("#confirm-busy", BusyStatus).stop()
        if error is not None:
            # Keep ownership: the user can retry or cancel deliberately. After an
            # unanswered start only leaving is offered: a second start, or an
            # upload over the file, could hit a print that is already running.
            if self.is_mounted:
                for button in self.query(Button):
                    button.disabled = button.id != "confirm-cancel" and (
                        self._start_unconfirmed
                        or (button.id == "confirm-print" and not self._capabilities.can_start_print)
                    )
                status = self.query_one("#confirm-status", Static)
                status.update(error)
                status.scroll_visible(animate=False, immediate=True)
                if self._start_unconfirmed:
                    focus_initial_control(self, "#confirm-cancel")
                    return
                focus_initial_control(
                    self,
                    "#confirm-print" if confirm and self._capabilities.can_start_print else "#confirm-upload",
                )
            return
        # The file is on the printer now; the temp copy has done its job.
        cleanup_workdir(self._state)
        self._owns = False
        uploaded_msg = _UPLOADED_MESSAGE if self._capabilities.can_start_print else _UPLOADED_ONLY_MESSAGE
        self.dismiss(
            ConfirmOutcome(
                PRINTED if confirm else UPLOADED,
                _PRINTED_MESSAGE if confirm else uploaded_msg,
                ams_mismatch=self._ams_mismatch,
            )
        )

    def _set_app_job_in_flight(self, value: bool) -> None:
        setter = getattr(self.app, "set_job_in_flight", None)
        if callable(setter):
            setter(value)


def _with_output_tail(message: str, captured: str, *, lines: int = 3, width: int = 200) -> str:
    """Append the last few non-empty lines the job printed to a failure message.

    Bounded on both axes (at most ``lines`` lines, each truncated to ``width``)
    so a chatty failure cannot flood the modal. The result is rendered by a
    ``Static(markup=False)``, so no escaping is needed.
    """
    tail = [line.strip() for line in (captured or "").splitlines() if line.strip()]
    if not tail:
        return message
    kept = [line[:width] for line in tail[-lines:]]
    return message + "\n" + "\n".join(kept)


def _confirm_title() -> str:
    """Build the confirmation header naming the active printer profile and IP."""
    from bambu_cli.context import current_printer_name, current_settings, current_simulation
    from bambu_cli.textsafe import display_safe

    settings = current_settings()
    name = display_safe(current_printer_name() or "").strip()
    ip = display_safe(settings.printer_ip or "").strip()
    has_ip = bool(ip and ip != "0.0.0.0")
    if current_simulation():
        return f"Send this to {name} (simulated)?" if name else "Send this to the simulated printer?"
    if name and has_ip:
        return f"Send this to {name} ({ip})?"
    if name:
        return f"Send this to {name}?"
    if has_ip:
        return f"Send this to {ip}?"
    return "Send this to the printer?"


def _summary_table(rows: Any) -> Any:
    """Render the preview rows as a compact label/value grid (empty if none).

    The grid itself now lives in ``widgets/summary.py``: the prepare screen
    renders the same rows and had its own (wrap-broken) formatter, and one grid
    is the only way the two stay identical. Deferred import to keep this module
    importable without touching rich until a modal is actually built.
    """
    from bambu_cli.tui.widgets.summary import summary_grid

    return summary_grid(rows)
