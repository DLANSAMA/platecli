"""2025 firmware in `status` / `doctor`: packed temperatures, Developer Mode, model checks."""

from __future__ import annotations

import argparse
import json
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from bambu_cli.commands import cmd_doctor, cmd_status
from bambu_cli.commands.status import DEVELOPER_MODE_OFF_WARNING
from bambu_cli.errors import BambuError, PrinterStatusIncomplete
from bambu_cli.printer import BambuPrinter
from bambu_cli.protocols import mqtt_cmd, mqtt_monitor
from bambu_cli.protocols.mqtt_cmd import status_is_complete
from bambu_cli.protocols.mqtt_session import MqttSession

SERIAL = "01S00C000000000"


def _pack(current, target=0):
    return (target << 16) | current


def _h2d_frame(**extra):
    """An H2D report in the shape ha-bambulab documents: temperatures only under device."""
    frame = {
        "gcode_state": "RUNNING",
        "mc_percent": 41,
        "device": {
            "extruder": {
                "state": 2,
                "info": [{"id": 0, "temp": _pack(215, 220)}, {"id": 1, "temp": _pack(30, 0)}],
            },
            "bed": {"info": {"temp": _pack(60, 65)}},
            "ctc": {"info": {"temp": _pack(38)}},
        },
    }
    frame.update(extra)
    return frame


def _message(payload):
    msg = mock.MagicMock()
    msg.payload = json.dumps(payload).encode()
    return msg


class _PahoFake:
    """Just enough paho for the one-shot ``get_status``: replies to connect with ``frames``."""

    def __init__(self, frames):
        self.frames = frames
        self.on_connect = self.on_message = None

    def user_data_set(self, data):
        pass

    def connect(self, host, port, keepalive=10):
        self.on_connect(self, None, None, 0)
        for frame in self.frames:
            self.on_message(self, None, _message({"print": frame}))

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload, qos=0):
        return mock.MagicMock(rc=0, mid=1)

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


def _printer():
    return BambuPrinter(ip="192.168.1.9", serial=SERIAL, access_code="code")


# --- 1. normalize_report on every merge path ------------------------------------------------


def test_one_shot_get_status_is_complete_from_packed_temperatures_only():
    client = _PahoFake([_h2d_frame()])
    with mock.patch("bambu_cli.protocols.mqtt.create_mqtt_client", return_value=client):
        status = mqtt_cmd.get_status(_printer(), timeout=1, retries=0)
    assert status_is_complete(status)
    assert (status["nozzle_temper"], status["nozzle_target_temper"]) == (215, 220)
    assert (status["bed_temper"], status["bed_target_temper"]) == (60, 65)
    assert status["chamber_temper"] == 38
    assert status["gcode_state"] == "RUNNING" and status["mc_percent"] == 41


def test_one_shot_get_status_merges_packed_delta_into_earlier_state():
    first = {"gcode_state": "IDLE", "mc_percent": 0}
    delta = {"device": {"bed": {"info": {"temp": _pack(25)}}}}
    third = {"device": {"extruder": {"state": 1, "info": [{"id": 0, "temp": _pack(24)}]}}}
    client = _PahoFake([first, delta, third])
    with mock.patch("bambu_cli.protocols.mqtt.create_mqtt_client", return_value=client):
        status = mqtt_cmd.get_status(_printer(), timeout=1, retries=0)
    assert status_is_complete(status)
    assert status["bed_temper"] == 25 and status["nozzle_temper"] == 24


class _SessionClient(_PahoFake):
    on_publish = None

    def connect(self, host, port, keepalive=10):
        self.on_connect(self, None, None, 0)

    def publish(self, topic, payload, qos=0):
        if "pushing" in payload:
            for frame in self.frames:
                self.on_message(self, None, _message({"print": frame}))
        if self.on_publish:
            self.on_publish(self, None, 1)
        return mock.MagicMock(rc=0, mid=1)


def test_held_session_is_complete_from_packed_temperatures_only():
    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: _SessionClient([_h2d_frame()]), sleep=lambda _s: None)
    printer._mqtt_session = session
    try:
        status = mqtt_cmd.get_status(printer, timeout=1, retries=0)
    finally:
        session.close()
    assert status_is_complete(status)
    assert status["bed_temper"] == 60 and status["nozzle_temper"] == 215


class _MonitorClient:
    def __init__(self, frames):
        self.frames = frames
        self.on_connect = self.on_message = None
        self.userdata = None
        self._worker = None

    def user_data_set(self, data):
        self.userdata = data

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload, qos=0):
        pass

    def loop_start(self):
        self.on_connect(self, self.userdata, None, 0)
        for frame in self.frames:
            self.on_message(self, self.userdata, _message({"print": frame}))

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


def test_monitor_events_carry_temperatures_unpacked_from_device(capsys):
    frames = [_h2d_frame(), {"gcode_state": "FINISH", "mc_percent": 100}]
    client = _MonitorClient(frames)
    printer = SimpleNamespace(simulation_mode=False, serial=SERIAL, mqtt_timeout=2)
    with (
        mock.patch.object(mqtt_monitor, "_client_factory", lambda f: lambda p, **_kw: client),
        mock.patch.object(mqtt_monitor, "_connect", lambda p, c: None),
    ):
        mqtt_monitor.monitor_status(argparse.Namespace(json=True), printer)
    events = [json.loads(line) for line in capsys.readouterr().out.strip().splitlines()]
    assert events[0]["nozzle_temper"] == 215 and events[0]["bed_target_temper"] == 65
    assert events[-1]["event"] == "terminal" and events[-1]["bed_temper"] == 60


_GARBAGE = [
    {"device": "x"},
    {"device": [1, 2]},
    {"device": {"extruder": None, "bed": 5, "ctc": []}},
    {"device": {"extruder": {"state": "a", "info": "b"}, "bed": {"info": []}, "ctc": {"info": {"temp": "hot"}}}},
    {"device": {"extruder": {"state": 10**30, "info": [None, 3, {"id": "z", "temp": 1.5}, {"id": 0, "temp": -1}]}}},
    {"device": {"bed": {"info": {"temp": True}}, "ctc": {"info": {"temp": 10**40}}}},
    {"device": {"extruder": {"state": 2, "info": [{"id": 0, "temp": None}]}}, "chamber_temper": "warm"},
]


@pytest.mark.parametrize("garbage", _GARBAGE)
def test_garbage_in_device_never_raises_on_any_merge_path(garbage):
    frame = {"gcode_state": "IDLE", "mc_percent": 0}
    frame.update(garbage)
    client = _PahoFake([frame])
    with mock.patch("bambu_cli.protocols.mqtt.create_mqtt_client", return_value=client):
        status = mqtt_cmd.get_status(_printer(), timeout=0.2, retries=0, require_complete=False)
    assert status["gcode_state"] == "IDLE"

    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: _SessionClient([frame]), sleep=lambda _s: None)
    printer._mqtt_session = session
    try:
        held = mqtt_cmd.get_status(printer, timeout=0.2, retries=0, require_complete=False)
    finally:
        session.close()
    assert held["gcode_state"] == "IDLE"

    monitor = _MonitorClient([frame, {"gcode_state": "FINISH", "mc_percent": 100}])
    printer = SimpleNamespace(simulation_mode=False, serial=SERIAL, mqtt_timeout=2)
    with (
        mock.patch.object(mqtt_monitor, "_client_factory", lambda f: lambda p, **_kw: monitor),
        mock.patch.object(mqtt_monitor, "_connect", lambda p, c: None),
        mock.patch.object(mqtt_monitor.logger, "warning") as warning,
    ):
        mqtt_monitor.monitor_status(argparse.Namespace(json=True), printer)
    warning.assert_not_called()


# --- 2. plate status ---------------------------------------------------------------------------


@pytest.fixture
def log(monkeypatch):
    backend = mock.MagicMock()
    monkeypatch.setattr("bambu_cli.logging_utils._BACKEND", backend)
    return backend


def _status_ctx(snapshot):
    printer = SimpleNamespace(status=lambda: snapshot)
    return SimpleNamespace(printer=lambda: printer)


def _snapshot(**extra):
    snapshot = {
        "gcode_state": "IDLE",
        "mc_percent": 0,
        "bed_temper": 25,
        "bed_target_temper": 0,
        "nozzle_temper": 25,
        "nozzle_target_temper": 0,
    }
    snapshot.update(extra)
    return snapshot


def _run_status_json(snapshot, capsys):
    cmd_status(argparse.Namespace(json=True, monitor=False), _status_ctx(snapshot))
    return json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({"fun": "3EC1AFFF9CFF"}, False),
        ({"fun": "3EC18FFF9CFF"}, True),
        ({"flag3": 0x10}, False),
        ({"flag3": 0}, True),
        ({}, None),
    ],
)
def test_status_json_carries_developer_mode(extra, expected, capsys):
    payload = _run_status_json(_snapshot(**extra), capsys)
    assert "developer_mode" in payload
    assert payload["developer_mode"] is expected
    assert payload["printer"]["gcode_state"] == "IDLE"
    assert "developer_mode" not in payload["printer"]


def test_status_human_warns_only_when_developer_mode_is_off(log):
    cmd_status(argparse.Namespace(json=False, monitor=False), _status_ctx(_snapshot(fun="3EC1AFFF9CFF")))
    log.warning.assert_called_once_with(DEVELOPER_MODE_OFF_WARNING)
    assert "LAN Only Mode" in DEVELOPER_MODE_OFF_WARNING and "Developer Mode below it" in DEVELOPER_MODE_OFF_WARNING

    for extra in ({"fun": "3EC18FFF9CFF"}, {}):
        log.reset_mock()
        cmd_status(argparse.Namespace(json=False, monitor=False), _status_ctx(_snapshot(**extra)))
        log.warning.assert_not_called()


def _ams(trays, unit_id="0"):
    return {"tray_now": "0", "ams": [{"id": unit_id, "humidity": "4", "temp": "25.0", "tray": trays}]}


def test_status_human_names_trays_like_the_printer_screen(log):
    trays = [{"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 90}, {"id": "1"}]
    ams = _ams(trays)
    ams["ams"].append({"id": "1", "humidity": "3", "temp": "24.0", "tray": [{"id": "2", "tray_type": "PETG"}]})
    cmd_status(argparse.Namespace(json=False, monitor=False), _status_ctx(_snapshot(ams=ams)))
    lines = [call.args[0] for call in log.info.call_args_list]
    assert any("AMS A (humidity 4" in line for line in lines)
    assert any("A1: PLA #F2F2F2 | 90%" in line for line in lines)
    assert any("A2: empty" in line for line in lines)
    assert any("AMS B (humidity 3" in line for line in lines)
    assert any("B3: PETG" in line for line in lines)
    assert not any("Slot" in line for line in lines)


def test_status_json_trays_keep_numeric_ids(capsys):
    trays = [{"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 90}]
    payload = _run_status_json(_snapshot(ams=_ams(trays)), capsys)
    unit = payload["ams"]["units"][0]
    assert unit["id"] == 0 and unit["trays"][0]["slot"] == 0
    assert "label" not in unit["trays"][0]


# --- 3. plate doctor ------------------------------------------------------------------------------


def _doctor(tmp_path, monkeypatch, *, status, modules=None, model="P1S", verbose=False, **settings):
    orca = tmp_path / "orca"
    if not orca.exists():
        orca.write_text("#!/bin/sh\n", encoding="utf-8")
        orca.chmod(0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True, exist_ok=True)
    printer = SimpleNamespace(
        status=status if callable(status) else (lambda **_kw: status),
        get_version=lambda **_kw: modules,
        get_ftp_client=lambda **_kw: mock.MagicMock(),
        storage_layout=lambda **_kw: "/model/",
    )
    values = {
        "printer_ip": "192.168.1.9",
        "mqtt_port": 8883,
        "insecure_tls": False,
        "printer_model": model,
        "camera_direct_only": False,
        "camera_allow_streamer": False,
        "orca_slicer": str(orca),
        "profiles_dir": str(profiles),
    }
    values.update(settings)
    ctx = SimpleNamespace(settings=SimpleNamespace(**values), printer=lambda: printer)
    monkeypatch.setattr("bambu_cli.commands.doctor.load_config", lambda: None)
    out = tmp_path / "caps.json"
    args = argparse.Namespace(json=True, output=str(out), verbose=verbose)
    with mock.patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None):
        cmd_doctor(args, ctx)
    return out


def _doctor_json(capsys):
    return json.loads(capsys.readouterr().out)


def _warnings(log):
    return [call.args[0] for call in log.warning.call_args_list]


def test_doctor_developer_mode_off_warns_and_still_succeeds(tmp_path, monkeypatch, capsys, log):
    _doctor(tmp_path, monkeypatch, status=_snapshot(fun="3EC1AFFF9CFF"))
    payload = _doctor_json(capsys)
    assert payload["ok"] is True and payload["developer_mode"] is False
    assert any(DEVELOPER_MODE_OFF_WARNING in line for line in _warnings(log))


def test_doctor_developer_mode_on_has_no_warning(tmp_path, monkeypatch, capsys, log):
    _doctor(tmp_path, monkeypatch, status=_snapshot(fun="3EC18FFF9CFF"))
    assert _doctor_json(capsys)["developer_mode"] is True
    assert _warnings(log) == []
    assert any("does not ask for signed LAN commands" in call.args[0] for call in log.info.call_args_list)


def test_doctor_developer_mode_unknown_is_null_and_quiet_unless_verbose(tmp_path, monkeypatch, capsys, log):
    _doctor(tmp_path, monkeypatch, status=_snapshot())
    payload = _doctor_json(capsys)
    assert "developer_mode" in payload and payload["developer_mode"] is None
    assert _warnings(log) == []
    assert not any("could not tell" in call.args[0] for call in log.info.call_args_list)

    _doctor(tmp_path, monkeypatch, status=_snapshot(), verbose=True)
    capsys.readouterr()
    assert any("could not tell" in call.args[0] for call in log.info.call_args_list)


def _note(tmp_path, monkeypatch, capsys, model, **settings):
    out = _doctor(tmp_path, monkeypatch, status=_snapshot(), model=model, **settings)
    capsys.readouterr()
    return json.loads(out.read_text(encoding="utf-8"))["capabilities"]


def test_camera_notes_come_from_the_model_table(tmp_path, monkeypatch, capsys, log):
    p1s = _note(tmp_path, monkeypatch, capsys, "P1S")
    assert p1s["camera_snapshot"] is True
    assert "P1S" in p1s["camera_snapshot_note"] and "A2L" in p1s["camera_snapshot_note"]
    assert "LAN Only Liveview" not in p1s["camera_snapshot_note"]

    h2d = _note(tmp_path, monkeypatch, capsys, "H2D")
    assert h2d["camera_snapshot"] is False
    assert "RTSP" in h2d["camera_snapshot_note"]
    assert "H2D Pro" in h2d["camera_snapshot_note"]
    assert "LAN Only Liveview" in h2d["camera_snapshot_note"]

    a2l = _note(tmp_path, monkeypatch, capsys, "A2L")
    assert a2l["camera_snapshot"] is True

    unknown = _note(tmp_path, monkeypatch, capsys, "ZZ9")
    assert unknown["camera_snapshot"] is False


def test_camera_note_variants_follow_the_streamer_options(tmp_path, monkeypatch, capsys, log):
    direct_only = _note(tmp_path, monkeypatch, capsys, "P2S", camera_direct_only=True)
    assert "camera_direct_only is set" in direct_only["camera_snapshot_note"]
    assert "P2S" in direct_only["camera_snapshot_note"]
    allowed = _note(tmp_path, monkeypatch, capsys, "X1C", camera_allow_streamer=True)
    assert "camera_allow_streamer is set" in allowed["camera_snapshot_note"]


def test_doctor_warns_when_the_printer_reports_another_model(tmp_path, monkeypatch, capsys, log):
    modules = [{"name": "ota", "sw_ver": "01.02.03.04", "product_name": "Bambu Lab H2D Pro"}]
    _doctor(tmp_path, monkeypatch, status=_snapshot(), modules=modules, model="P1S")
    payload = _doctor_json(capsys)
    assert payload["reported_model"] == "H2DPRO"
    assert (
        "   ⚠️  config.json says P1S but the printer reports Bambu Lab H2D Pro: run plate setup --model H2DPRO"
        in _warnings(log)
    )


def test_doctor_stays_quiet_when_reported_model_matches_or_is_missing(tmp_path, monkeypatch, capsys, log):
    same = [{"name": "ota", "sw_ver": "1", "product_name": "Bambu Lab A1 mini"}]
    _doctor(tmp_path, monkeypatch, status=_snapshot(), modules=same, model="A1M")
    assert _doctor_json(capsys)["reported_model"] == "A1M"
    assert _warnings(log) == []

    for modules in ([{"name": "ota", "sw_ver": "1"}], [{"name": "ota", "product_name": "Mystery"}], [], None):
        _doctor(tmp_path, monkeypatch, status=_snapshot(), modules=modules, model="A1M")
        payload = _doctor_json(capsys)
        assert "reported_model" in payload and payload["reported_model"] is None
    assert _warnings(log) == []


def test_doctor_warns_when_configured_model_is_not_a_known_one(tmp_path, monkeypatch, capsys, log):
    modules = [{"name": "ota", "product_name": "Bambu Lab P2S"}]
    _doctor(tmp_path, monkeypatch, status=_snapshot(), modules=modules, model="Q9")
    assert any("config.json says Q9" in line and "plate setup --model P2S" in line for line in _warnings(log))


def test_doctor_reads_flag3_authorization_bit_as_developer_mode_off(tmp_path, monkeypatch, capsys, log):
    calls = []

    def status(**kw):
        calls.append(kw)
        return _snapshot(flag3=0x228F | 0x10)

    _doctor(tmp_path, monkeypatch, status=status)
    payload = _doctor_json(capsys)
    assert payload["developer_mode"] is False
    assert any(DEVELOPER_MODE_OFF_WARNING in line for line in _warnings(log))
    assert calls == [{"timeout": mock.ANY, "retries": 0}]


def test_doctor_falls_back_to_liveness_probe_when_only_deltas_arrive(tmp_path, monkeypatch, capsys, log):
    calls = []

    def status(**kw):
        calls.append(kw)
        if kw.get("require_complete", True):
            raise PrinterStatusIncomplete("only deltas")
        return _snapshot()

    _doctor(tmp_path, monkeypatch, status=status)
    payload = _doctor_json(capsys)
    assert payload["ok"] is True and payload["developer_mode"] is None
    assert calls == [
        {"timeout": mock.ANY, "retries": 0},
        {"timeout": mock.ANY, "retries": 0, "require_complete": False},
    ]


def test_doctor_mqtt_step_still_fails_when_no_reply(tmp_path, monkeypatch, capsys, log):
    calls = []

    def status(**kw):
        calls.append(kw)
        return None

    with pytest.raises(BambuError):
        _doctor(tmp_path, monkeypatch, status=status)
    payload = _doctor_json(capsys)
    assert payload["ok"] is False and payload["failed_step"] == "mqtt"
    assert len(calls) == 1


def test_doctor_complete_snapshot_without_fun_or_flag3_is_null_with_one_read(tmp_path, monkeypatch, capsys, log):
    calls = []

    def status(**kw):
        calls.append(kw)
        return _snapshot()

    _doctor(tmp_path, monkeypatch, status=status)
    assert _doctor_json(capsys)["developer_mode"] is None
    assert len(calls) == 1
