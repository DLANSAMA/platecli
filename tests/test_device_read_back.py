"""pause / resume / stop / light report success only when the printer shows the effect."""

import argparse
import json

import pytest

from bambu_cli.commands import cmd_gcode, cmd_light, cmd_pause, cmd_resume, cmd_stop
from bambu_cli.commands import device
from bambu_cli.constants import EXIT_TIMEOUT
from bambu_cli.errors import BambuError, CommandUnconfirmed, NetworkError, PrinterStatusIncomplete, TLSError

DEVELOPER_MODE_OFF = {"fun": "3EC1AFFF9CFF"}


class _Printer:
    """Answers each status read with the next of ``replies`` (the last one repeats)."""

    simulation_mode = False

    def __init__(self, *replies, send=True):
        self.replies = list(replies)
        self.send = send
        self.log = []

    def send_command(self, payload, **_kw):
        self.log.append("send")
        if isinstance(self.send, BaseException):
            raise self.send
        return self.send

    def status(self, *, retries=2, fresh=False, **_kw):
        assert fresh is True, "a cached report from before the command proves nothing"
        self.log.append("status")
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, BaseException):
            raise reply
        return reply


def _run(command, printer, **fields):
    args = argparse.Namespace(confirm=True, json=True, printer=None, **fields)
    ctx = argparse.Namespace(printer=lambda: printer, printer_name=None, printer_explicit=False)
    command(args, ctx=ctx)


def _light(mode):
    return {"gcode_state": "IDLE", "lights_report": [{"node": "chamber_light", "mode": mode}]}


CASES = [
    (cmd_pause, {}, "paused", {"gcode_state": "RUNNING"}, {"gcode_state": "PAUSE"}),
    (cmd_resume, {}, "resumed", {"gcode_state": "PAUSE"}, {"gcode_state": "RUNNING"}),
    (cmd_stop, {}, "stopped", {"gcode_state": "RUNNING"}, {"gcode_state": "FAILED"}),
    (cmd_light, {"action": "on"}, "changed", _light("off"), _light("on")),
]


@pytest.mark.parametrize(("command", "fields", "result", "before", "after"), CASES)
def test_success_waits_for_the_effect(command, fields, result, before, after, capsys):
    printer = _Printer(before, before, after)
    _run(command, printer, **fields)
    assert printer.log == ["send", "status", "status", "status"]  # sent first, nothing delays a stop
    assert json.loads(capsys.readouterr().out)[result] is True


@pytest.mark.parametrize(("command", "fields", "result", "before", "after"), CASES)
def test_no_effect_is_unconfirmed(command, fields, result, before, after, capsys):
    printer = _Printer(before)
    with pytest.raises(CommandUnconfirmed) as caught:
        _run(command, printer, **fields)
    assert caught.value.exit_code == EXIT_TIMEOUT
    assert caught.value.extra[result] is None
    assert caught.value.extra["sent"] is True
    assert printer.log.count("send") == 1
    assert capsys.readouterr().out == ""


def test_a_dropped_command_names_developer_mode():
    with pytest.raises(CommandUnconfirmed, match="still reports RUNNING.*Developer Mode is off"):
        _run(cmd_stop, _Printer({"gcode_state": "RUNNING", **DEVELOPER_MODE_OFF}))


def test_an_unacknowledged_command_that_took_effect_is_a_success(capsys):
    lost_ack = CommandUnconfirmed("no ack", extra={"sent": True, "acknowledged": False})
    _run(cmd_pause, _Printer({"gcode_state": "PAUSE"}, send=lost_ack))
    assert json.loads(capsys.readouterr().out)["paused"] is True


def test_an_unacknowledged_command_with_no_effect_stays_unconfirmed():
    lost_ack = CommandUnconfirmed("no ack", extra={"sent": True, "acknowledged": False})
    with pytest.raises(CommandUnconfirmed, match="no ack") as caught:
        _run(cmd_stop, _Printer({"gcode_state": "RUNNING"}, send=lost_ack))
    assert caught.value.extra["stopped"] is None


def test_a_command_that_was_not_sent_is_a_plain_failure():
    printer = _Printer({"gcode_state": "RUNNING"}, send=False)
    with pytest.raises(BambuError) as caught:
        _run(cmd_stop, printer)
    assert not isinstance(caught.value, CommandUnconfirmed)
    assert caught.value.extra["stopped"] is False
    assert printer.log == ["send"]


@pytest.mark.parametrize("failure", [NetworkError("down"), PrinterStatusIncomplete("partial"), None])
def test_an_unreadable_status_never_counts_as_success(failure):
    with pytest.raises(CommandUnconfirmed, match="could not be read"):
        _run(cmd_stop, _Printer(failure))


def test_a_certificate_failure_ends_the_read_back_at_once():
    printer = _Printer(TLSError("pin mismatch", transport="mqtt", reason="pin_mismatch"))
    with pytest.raises(CommandUnconfirmed):
        _run(cmd_stop, printer)
    assert printer.log == ["send", "status"]


def test_ctrl_c_while_watching_says_the_command_was_sent():
    with pytest.raises(CommandUnconfirmed) as caught:
        _run(cmd_stop, _Printer(KeyboardInterrupt()))
    assert caught.value.extra["sent"] is True


def test_light_ignores_other_lamps():
    other = {"lights_report": [{"node": "work_light", "mode": "on"}, "junk", {}]}
    assert device._light_is("on")(other) is False
    assert device._light_is("on")({"lights_report": None}) is False


def test_gcode_says_so_when_the_printer_ignores_lan_commands():
    with pytest.raises(CommandUnconfirmed, match="Developer Mode is off") as caught:
        _run(cmd_gcode, _Printer(DEVELOPER_MODE_OFF), code="G28")
    assert caught.value.extra["sent"] is True


@pytest.mark.parametrize("status", [{"gcode_state": "IDLE"}, NetworkError("down")])
def test_gcode_is_reported_as_sent_not_as_run(status, capsys):
    _run(cmd_gcode, _Printer(status), code="G28")
    assert json.loads(capsys.readouterr().out)["status"] == "sent"
