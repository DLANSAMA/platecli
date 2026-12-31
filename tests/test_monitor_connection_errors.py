"""`status --monitor` must fail loudly when it never reaches the printer.

Before the 2026-09-22 fix a refused connection (wrong access code, rc=5) set
the "terminal" event and returned normally: exit 0, no NDJSON on stdout, so an
agent could not tell "never connected" from success. A socket/TLS error
escaped as a raw OSError ("Unexpected error", exit 5), and a broker that never
answered CONNACK left the monitor waiting forever.
"""

from __future__ import annotations

import argparse
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from bambu_cli.constants import EXIT_NETWORK_ERROR
from bambu_cli.errors import PrinterConnectionError
from bambu_cli.protocols import mqtt_monitor


class _Client:
    def __init__(self, on_loop_start=None):
        self.on_connect = self.on_message = None
        self._on_loop_start = on_loop_start
        self.stopped = False
        self.userdata = None

    def user_data_set(self, data):
        # paho hands this object back as the callbacks' userdata argument.
        self.userdata = data

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload, qos=0):
        pass

    def loop_start(self):
        if self._on_loop_start:
            self._on_loop_start(self)

    def loop_stop(self):
        self.stopped = True

    def disconnect(self):
        pass


def _printer(timeout=0.2):
    return SimpleNamespace(simulation_mode=False, serial="SN", mqtt_timeout=timeout)


def _run(client, *, connect=lambda p, c: None, timeout=0.2, json_mode=True):
    with (
        mock.patch.object(mqtt_monitor, "_client_factory", lambda f: lambda printer, **_kw: client),
        mock.patch.object(mqtt_monitor, "_connect", connect),
    ):
        return mqtt_monitor.monitor_status(argparse.Namespace(json=json_mode), _printer(timeout))


def test_refused_connection_is_a_network_error(capsys):
    client = _Client(on_loop_start=lambda c: c.on_connect(c, None, None, 5))
    with pytest.raises(PrinterConnectionError) as caught:
        _run(client)
    assert caught.value.exit_code == EXIT_NETWORK_ERROR
    assert "rc=5" in str(caught.value) and "access code" in str(caught.value)
    assert capsys.readouterr().out == ""
    assert client.stopped


def test_socket_error_on_connect_is_a_network_error():
    def refuse(printer, client):
        raise ConnectionRefusedError(111, "Connection refused")

    with pytest.raises(PrinterConnectionError) as caught:
        _run(_Client(), connect=refuse)
    assert caught.value.exit_code == EXIT_NETWORK_ERROR
    assert "Connection refused" in str(caught.value)


def test_silent_broker_times_out_instead_of_waiting_forever():
    outcome = {}

    def target():
        try:
            _run(_Client(), timeout=0.1)
            outcome["result"] = "returned"
        except PrinterConnectionError as exc:
            outcome["result"] = exc

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout=5)
    assert not worker.is_alive(), "monitor never gave up on a silent broker"
    assert isinstance(outcome.get("result"), PrinterConnectionError)
    assert outcome["result"].exit_code == EXIT_NETWORK_ERROR


def test_messages_count_as_connected(capsys):
    import json

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        msg = mock.MagicMock()
        msg.payload = json.dumps({"print": {"gcode_state": "FINISH", "mc_percent": 100}}).encode()
        c.on_message(c, c.userdata, msg)

    _run(_Client(on_loop_start=deliver))
    assert '"terminal"' in capsys.readouterr().out


def test_hostile_mqtt_payloads_dropped_and_finish_terminates(capsys):
    import json

    deep_json = (b'{"a":' * 35) + b"1" + (b"}" * 35)
    hostile_payloads = [
        deep_json,
        b"[1]",
        b"\xff\xfe",
        json.dumps({"print": {"gcode_state": "FINISH", "mc_percent": 100}}).encode(),
    ]

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        for payload in hostile_payloads:
            msg = mock.MagicMock()
            msg.payload = payload
            c.on_message(c, c.userdata, msg)

    _run(_Client(on_loop_start=deliver))
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [entry["event"] for entry in lines] == ["update", "terminal"]
    assert lines[-1]["gcode_state"] == "FINISH"
    assert lines[-1]["mc_percent"] == 100


def test_non_numeric_mc_percent_coerced_in_monitor_status(capsys):
    import json

    payloads = [
        {"print": {"gcode_state": "RUNNING", "mc_percent": "bad"}},
        {"print": {"gcode_state": "RUNNING", "mc_percent": None}},
        {"print": {"gcode_state": "RUNNING", "mc_percent": True}},
        {"print": {"gcode_state": "RUNNING", "mc_percent": "42"}},
        {"print": {"gcode_state": "FINISH", "mc_percent": "100"}},
    ]

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        for payload in payloads:
            msg = mock.MagicMock()
            msg.payload = json.dumps(payload).encode()
            c.on_message(c, c.userdata, msg)

    _run(_Client(on_loop_start=deliver), json_mode=True)
    lines = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert [(entry["event"], entry["mc_percent"]) for entry in lines] == [
        ("update", 0),
        ("update", 42),
        ("update", 100),
        ("terminal", 100),
    ]
    assert all(type(entry["mc_percent"]) is int for entry in lines)


def test_non_numeric_mc_percent_coerced_in_human_progress_mode():
    import json

    payloads = [
        {"print": {"gcode_state": "RUNNING", "mc_percent": "bad"}},
        {"print": {"gcode_state": "RUNNING", "mc_percent": None}},
        {"print": {"gcode_state": "RUNNING", "mc_percent": "42"}},
        {"print": {"gcode_state": "FINISH", "mc_percent": "100"}},
    ]

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        for payload in payloads:
            msg = mock.MagicMock()
            msg.payload = json.dumps(payload).encode()
            c.on_message(c, c.userdata, msg)

    with (
        mock.patch("sys.stdout.isatty", return_value=False),
        mock.patch.object(mqtt_monitor.logger, "info") as info_mock,
    ):
        _run(_Client(on_loop_start=deliver), json_mode=False)

    logged = " ".join(str(call) for call in info_mock.call_args_list)
    assert "Progress=0%" in logged
    assert "Progress=42%" in logged
    assert "Progress=100%" in logged
    assert "Progress=bad%" not in logged
    assert "Progress=None%" not in logged


def test_status_event_explicit_none_gcode_state_defaults_to_unknown():
    event = mqtt_monitor._status_event({"gcode_state": None, "mc_percent": 10}, "update")
    assert event["gcode_state"] == "UNKNOWN"
    assert event["mc_percent"] == 10


# --- how a followed print ends --------------------------------------------------------------------


def _reports(*states):
    import json

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        for state in states:
            msg = mock.MagicMock()
            msg.payload = json.dumps({"print": {"gcode_state": state, "mc_percent": 5}}).encode()
            c.on_message(c, c.userdata, msg)

    return deliver


def _events(capsys):
    import json

    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]


@pytest.mark.parametrize("state", ["FAILED", "STOP"])
def test_a_print_that_did_not_finish_is_not_exit_0(state, capsys):
    from bambu_cli.errors import PrinterError

    with pytest.raises(PrinterError, match=state) as caught:
        _run(_Client(on_loop_start=_reports("RUNNING", state)))
    assert caught.value.extra == {"gcode_state": state, "job_seen": True}
    assert _events(capsys)[-1]["event"] == "terminal"


def test_a_leftover_finish_is_marked_as_not_a_print_we_saw(capsys):
    _run(_Client(on_loop_start=_reports("FINISH")))
    assert _events(capsys)[-1]["job_seen"] is False


def test_a_leftover_finish_does_not_end_a_print_that_is_starting(monkeypatch, capsys):
    from bambu_cli.protocols import mqtt_monitor

    monkeypatch.setattr(mqtt_monitor, "START_GRACE_S", 30.0)
    _run(_Client(on_loop_start=_reports("FINISH", "PREPARE", "RUNNING", "FINISH")))
    events = _events(capsys)
    assert [e["event"] for e in events] == ["update"] * 4 + ["terminal"]
    assert events[-1]["job_seen"] is True


def test_an_unknown_state_after_a_leftover_finish_is_not_reported_as_an_ending(monkeypatch, capsys):
    monkeypatch.setattr(mqtt_monitor, "START_GRACE_S", 0.0)
    monkeypatch.setattr(mqtt_monitor, "SILENCE_S", 0.01)

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        # Both arrive before the wait loop looks again.
        _reports("FINISH", "INIT")(c)

    with pytest.raises(PrinterConnectionError, match="no status"):
        _run(_Client(on_loop_start=deliver))
    assert "terminal" not in [e["event"] for e in _events(capsys)]


def test_a_connection_that_stays_down_ends_with_a_network_error(monkeypatch):
    from bambu_cli.protocols import mqtt_monitor

    monkeypatch.setattr(mqtt_monitor, "RECONNECT_LIMIT_S", 0.0)

    def drop(c):
        _reports("RUNNING")(c)
        c.on_disconnect(c, c.userdata, 0, 7, None)

    with pytest.raises(PrinterConnectionError, match="could not reconnect") as caught:
        _run(_Client(on_loop_start=drop))
    assert caught.value.exit_code == EXIT_NETWORK_ERROR


def test_a_connected_but_silent_printer_ends_with_a_network_error(monkeypatch):
    from bambu_cli.protocols import mqtt_monitor

    monkeypatch.setattr(mqtt_monitor, "SILENCE_S", 0.01)
    with pytest.raises(PrinterConnectionError, match="no status"):
        _run(_Client(on_loop_start=_reports("RUNNING")))


def _states(*states):
    import json

    def deliver(c):
        c.on_connect(c, c.userdata, None, 0)
        for state in states:
            c.on_message(c, c.userdata, SimpleNamespace(payload=json.dumps({"print": {"gcode_state": state}}).encode()))

    return _Client(on_loop_start=deliver)


@pytest.mark.parametrize(
    ("states", "message"),
    [
        (("RUNNING", "IDLE"), "went idle without reporting"),
        (("RUNNING", "FAILED"), "did not finish"),
        # Left over from an earlier print: say so, do not blame a print that is not there.
        (("FAILED",), "No print is running"),
        # INIT is not a print, so this FAILED is a leftover too.
        (("INIT", "FAILED"), "No print is running"),
    ],
)
def test_an_ending_other_than_finish_is_not_a_success(states, message, monkeypatch):
    from bambu_cli.errors import PrinterError

    monkeypatch.setattr(mqtt_monitor, "ALREADY_OVER_GRACE_S", 0.0, raising=False)
    with pytest.raises(PrinterError, match=message) as caught:
        _run(_states(*states))
    assert caught.value.exit_code == 4
