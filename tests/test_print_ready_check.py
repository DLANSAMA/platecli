"""A print is only started on a printer that says, now, that it is not working."""

import argparse
import json

import pytest

from bambu_cli.constants import EXIT_NETWORK_ERROR, EXIT_PRINTER_ERROR
from bambu_cli.errors import BambuError, PrinterStatusIncomplete
from bambu_cli.protocols import mqtt
from bambu_cli.protocols.print_ack import PrintAckCollector


class _Printer:
    def __init__(self, reply):
        self.reply = reply
        self.kwargs = []

    def status(self, **kwargs):
        self.kwargs.append(kwargs)
        if isinstance(self.reply, BaseException):
            raise self.reply
        return self.reply

    def print_url(self, filename, timeout=None, model=None):
        return f"file:///sdcard/model/{filename}"


@pytest.mark.parametrize("state", ["IDLE", "FINISH", "FAILED", "STOP", "idle"])
def test_ready_states_are_accepted(state):
    printer = _Printer({"gcode_state": state, "print_error": 7})
    assert mqtt.ensure_ready_to_print(printer, "a.3mf")["print_error"] == 7
    assert printer.kwargs == [{"retries": 0, "fresh": True}]


@pytest.mark.parametrize("state", ["RUNNING", "PREPARE", "PAUSE", "SLICING", "SOMETHING_NEW", "", None])
def test_every_other_state_counts_as_busy(state):
    with pytest.raises(BambuError) as caught:
        mqtt.ensure_ready_to_print(_Printer({"gcode_state": state, "gcode_file": "other.3mf"}), "a.3mf")
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert caught.value.detail["cause"] == "printer_busy"
    assert caught.value.extra == {"file": "a.3mf", "printed": False, "sent": False}


@pytest.mark.parametrize("reply", [None, {}, PrinterStatusIncomplete("partial")])
def test_an_unreadable_state_refuses(reply):
    with pytest.raises(BambuError) as caught:
        mqtt.ensure_ready_to_print(_Printer(reply), "a.3mf")
    assert caught.value.exit_code == EXIT_NETWORK_ERROR
    assert caught.value.detail["cause"] == "printer_state_unknown"
    assert caught.value.extra["sent"] is False


@pytest.mark.parametrize("dry_run", [True, False])
def test_plate_print_sends_nothing_to_a_busy_printer(monkeypatch, dry_run):
    from bambu_cli.commands.print_cmd import cmd_print

    calls = []
    monkeypatch.setattr(mqtt, "execute_print_command", lambda *_a, **kw: calls.append(kw["dry_run"]))
    args = argparse.Namespace(file="a.3mf", confirm=not dry_run, dry_run=dry_run, json=False)
    ctx = argparse.Namespace(
        printer=lambda: _Printer({"gcode_state": "RUNNING"}), settings=argparse.Namespace(printer_model="P1P")
    )
    with pytest.raises(BambuError, match="busy"):
        cmd_print(args, ctx=ctx)
    assert calls == ([True] if dry_run else [])  # the dry run only looked for the file


# --- telling our start's answer from everything else on the shared topic ---------------------------

PAYLOAD = json.dumps({"print": {"sequence_id": "123456789", "command": "project_file", "subtask_name": "a.3mf"}})


def _collect(*reports, baseline_error=None):
    collector = PrintAckCollector(PAYLOAD, baseline_error=baseline_error)
    for report in reports:
        collector.handle_print_report(report, report)
    return collector


def _ack(sequence_id="123456789", **fields):
    return {"command": "project_file", "sequence_id": sequence_id, "result": "success", **fields}


def test_our_own_ack_answers():
    assert _collect(_ack()).answered


def test_another_clients_ack_does_not_answer():
    assert not _collect(_ack("42")).answered
    assert not _collect(_ack("42", result="fail", reason="nope")).answered


@pytest.mark.parametrize("missing", ["", "0"])
def test_an_ack_without_an_id_is_matched_by_file_name(missing):
    assert _collect(_ack(missing, subtask_name="a.3mf")).answered
    assert not _collect(_ack(missing, subtask_name="other.3mf")).answered


def test_a_leftover_error_is_not_this_prints_outcome():
    assert not _collect({"print_error": 5}, baseline_error=5).answered
    assert _collect({"print_error": 6}, baseline_error=5).answered
    assert _collect({"print_error": 0}, {"print_error": 5}, baseline_error=5).answered


def test_our_ack_echoing_a_leftover_error_is_still_an_acceptance():
    collector = _collect(_ack(print_error=5), baseline_error=5)
    assert collector.ack_ok
    assert collector.print_error is None


def test_our_ack_with_a_new_error_or_a_refusal_is_a_failure():
    assert _collect(_ack(print_error=6), baseline_error=5).print_error == 6
    assert _collect({"print_error": 0}, _ack(print_error=5), baseline_error=5).print_error == 5
    refused = _collect(_ack(result="fail", reason="busy", print_error=5), baseline_error=5)
    assert refused.reject_reason == "busy"
    assert not refused.ack_ok
