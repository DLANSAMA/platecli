"""Decide which printer reports answer *our* print start.

The report topic is shared: every LAN client sees every reply, and the printer
repeats an old ``print_error`` until something clears it. Taking the first
``project_file`` reply or the first non-zero error as the answer therefore
reported another client's print, or yesterday's fault, as this one's outcome.
"""

from __future__ import annotations

import json
import threading
from typing import Any

from bambu_cli.protocols.mqtt_cmd import status_is_complete
from bambu_cli.report_compat import developer_mode

#: What firmware sends when it does not echo the request's ``sequence_id``.
_NO_SEQUENCE = frozenset({"", "0"})


def _request_identity(payload: Any) -> tuple[str, str]:
    """``(sequence_id, subtask_name)`` of a ``project_file`` payload, "" when unknown."""
    try:
        request = json.loads(payload)["print"]
        return str(request.get("sequence_id") or ""), str(request.get("subtask_name") or "")
    except (AttributeError, KeyError, TypeError, ValueError):
        return "", ""


class PrintAckCollector:
    """Collect the printer's answer to one ``project_file`` command.

    ``payload`` is the command being sent; ``baseline_error`` is the
    ``print_error`` the printer already reported before it was sent.
    """

    def __init__(self, payload: Any = None, *, baseline_error: Any = None) -> None:
        self._sequence_id, self._file = _request_identity(payload)
        self._baseline_error = baseline_error or None
        self.print_error: Any = None
        self.reject_reason: str | None = None
        self.unrecognized_result: str | None = None
        self.command_accepted = threading.Event()
        self.wake = threading.Event()
        self.ack_seen = False
        self.ack_ok = False
        self.developer_off = False
        self.developer_on = False

    @property
    def answered(self) -> bool:
        """Whether the printer said anything that settles the outcome."""
        return bool(
            self.ack_ok
            or self.print_error
            or self.reject_reason is not None
            or self.unrecognized_result is not None
            or self.developer_off
        )

    def _is_our_ack(self, report: dict[str, Any]) -> bool:
        if report.get("command") != "project_file":
            return False
        sequence = str(report.get("sequence_id") or "")
        if self._sequence_id not in _NO_SEQUENCE and sequence not in _NO_SEQUENCE:
            return sequence == self._sequence_id
        # No usable id on one side: fall back to the file name, when there is one.
        name = report.get("subtask_name")
        return not (self._file and isinstance(name, str) and name and name != self._file)

    def handle_print_report(self, raw_print: dict[str, Any], normalized_print: dict[str, Any]) -> None:
        """Fold one ``print`` report into the outcome (runs on the network thread)."""
        is_ack = self._is_our_ack(raw_print)
        if raw_print.get("command") == "project_file" and not is_ack:
            return  # the reply to another client's print start
        if is_ack:
            self.ack_seen = True
        should_wake = False
        mode = developer_mode(raw_print)
        if mode is True:
            self.developer_on = True
        elif mode is False and not self.ack_ok:
            # Authorization control drops or refuses unsigned print starts, but an
            # accepted one can report this just before its ack: the waiting thread
            # gives that ack a short grace.
            self.developer_off = True
            should_wake = True
        error = raw_print.get("print_error")
        if error == 0 and not is_ack:
            # The old fault was cleared, so the same code later is a new fault.
            self._baseline_error = None
        # A full snapshot before the ack describes the printer before our command.
        stale_snapshot = status_is_complete(normalized_print) and not self.ack_seen
        if error and error == self._baseline_error:
            # A fault from before the command, which our own ack can echo too: the
            # ack's result, not this code, says whether the start was accepted.
            error = None
        if error and not stale_snapshot:
            self.print_error = error
            self.command_accepted.set()
            should_wake = True
        if is_ack:
            result = raw_print.get("result")
            if (
                result is None
                or result is True
                or (isinstance(result, str) and result.strip().lower() in ("", "success"))
            ):
                if not error:
                    self.ack_ok = True
            elif result is False or isinstance(result, str):
                self.reject_reason = str(raw_print.get("reason") or result)
            else:
                self.unrecognized_result = repr(result)
            self.command_accepted.set()
            should_wake = True
        if should_wake:
            self.wake.set()
