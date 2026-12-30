"""Print start per printer model: URL and flags, dual-nozzle refusal, Developer Mode.

Newer printers refuse ``file:///sdcard/...`` and decide calibration from
integer flags; dual-nozzle printers need an AMS mapping platecli does not build;
and a printer with authorization control and Developer Mode off drops or
refuses unsigned print starts.
"""

from __future__ import annotations

import argparse
import json
import re
import threading
import time
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from bambu_cli.cliparse import build_parser
from bambu_cli.constants import (
    EXIT_CONFIG_ERROR,
    EXIT_PRINTER_ERROR,
    EXIT_TIMEOUT,
    PRINTER_MODEL_DIR,
)
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.errors import BambuError
from bambu_cli.job import JobSteps, _run_job, dual_nozzle_refusal, generate_print_payload
from bambu_cli.printer import BambuPrinter
from bambu_cli.printer_models import PRINTER_MODELS, dual_nozzle_slice_refusal, get_model
from bambu_cli.protocols import mqtt as mqtt_mod
from bambu_cli.protocols import mqtt_print
from tests.json_contract_base import make_ready_file, read_json, run_main

SDCARD_MODELS = [m for m in PRINTER_MODELS.values() if m.sdcard_url]
FTP_MODELS = [m for m in PRINTER_MODELS.values() if not m.sdcard_url]
DUAL_MODELS = [m for m in PRINTER_MODELS.values() if m.dual_nozzle]

# What the hardware-tested P1 printers are sent, byte for byte. Changing this
# string changes what real printers receive.
P1P_PAYLOAD = (
    '{"print": {"sequence_id": "0", "command": "project_file", "param": "Metadata/plate_1.gcode", '
    '"subtask_name": "Cube Test.gcode.3mf", "url": "file:///sdcard/model/Cube%20Test.gcode.3mf", '
    '"bed_type": "auto", "timelapse": false, "bed_leveling": true, "flow_cali": true, "vibration_cali": true, '
    '"layer_inspect": false, "use_ams": false, "profile_id": "0", "project_id": "0", "subtask_id": "0", '
    '"task_id": "0"}}'
)

DEVELOPER_MODE_OFF_MESSAGE = (
    "The printer refused the print: Developer Mode is off. Bambu's authorization control blocks print starts "
    "from LAN tools until it is on: on the printer's screen, turn on LAN Only Mode in the network (WLAN) "
    "settings, then Developer Mode below it."
)
DEVELOPER_MODE_BEFORE_SEND_MESSAGE = (
    "Not starting the print: Developer Mode is off. Bambu's authorization control blocks print starts "
    "from LAN tools until it is on: on the printer's screen, turn on LAN Only Mode in the network (WLAN) "
    "settings, then Developer Mode below it."
)
DEVELOPER_MODE_TIMEOUT_HINT = (
    " If Developer Mode is off, the printer ignores print starts from LAN tools without answering: "
    "run plate status to check."
)

# `fun` strings from real firmware: the signature-required bit is 0x20000000.
FUN_DEVELOPER_MODE_OFF = "3EC1AFFF9CFF"
FUN_DEVELOPER_MODE_ON = "3EC18FFF9CFF"


def dual_message(short_name):
    return (
        f"platecli can't start prints on the {short_name} yet: dual-nozzle printers need a per-nozzle AMS "
        "mapping that platecli does not build. Upload with plate upload <file> and start the print on the "
        "printer's screen."
    )


# --- print-start payload ------------------------------------------------------


def _pin_id(payload):
    """The payload with its random nine-digit sequence_id replaced by ``"0"``."""
    pinned, count = re.subn(r'"sequence_id": "[1-9]\d{8}"', '"sequence_id": "0"', payload)
    assert count == 1
    return pinned


def test_each_print_start_has_its_own_sequence_id():
    ids = {json.loads(generate_print_payload("a.3mf"))["print"]["sequence_id"] for _ in range(20)}
    assert len(ids) == 20


def test_p1p_payload_is_pinned_byte_for_byte():
    assert _pin_id(generate_print_payload("Cube Test.gcode.3mf")) == P1P_PAYLOAD
    assert _pin_id(generate_print_payload("Cube Test.gcode.3mf", model=get_model("P1P"))) == P1P_PAYLOAD


@pytest.mark.parametrize("model", SDCARD_MODELS, ids=lambda m: m.key)
def test_sdcard_models_keep_todays_payload(model):
    assert _pin_id(generate_print_payload("Cube Test.gcode.3mf", model=model)) == P1P_PAYLOAD


def test_unknown_model_keeps_todays_payload():
    assert _pin_id(generate_print_payload("Cube Test.gcode.3mf", model=get_model("NOT-A-PRINTER"))) == P1P_PAYLOAD


@pytest.mark.parametrize("model", FTP_MODELS, ids=lambda m: m.key)
def test_newer_models_get_ftp_url_and_integer_calibration_flags(model):
    raw = generate_print_payload("Cube Test.gcode.3mf", model=model)
    cmd = json.loads(raw)["print"]
    assert cmd["url"] == "ftp:///model/Cube%20Test.gcode.3mf"
    assert type(cmd["auto_bed_leveling"]) is int and cmd["auto_bed_leveling"] == 1
    assert type(cmd["extrude_cali_flag"]) is int and cmd["extrude_cali_flag"] == 1
    # Raw text, not just parsed values: true/false must not stand in for 1/0.
    assert '"auto_bed_leveling": 1,' in raw and '"extrude_cali_flag": 1}' in raw
    assert cmd["vibration_cali"] is False
    assert cmd["use_ams"] is False
    assert cmd["bed_leveling"] is True and cmd["flow_cali"] is True


def test_newer_model_flags_follow_the_skip_options():
    cmd = json.loads(
        generate_print_payload(
            "a.3mf", use_ams=True, ams_mapping=[0], bed_leveling=False, flow_cali=False, model=get_model("P2S")
        )
    )["print"]
    assert type(cmd["auto_bed_leveling"]) is int and cmd["auto_bed_leveling"] == 0
    assert type(cmd["extrude_cali_flag"]) is int and cmd["extrude_cali_flag"] == 0
    assert cmd["bed_leveling"] is False and cmd["flow_cali"] is False
    assert cmd["use_ams"] is True
    assert cmd["ams_mapping"] == [0]


def test_p1_payload_has_no_newer_firmware_keys():
    cmd = json.loads(generate_print_payload("a.3mf", model=get_model("P1S")))["print"]
    assert "auto_bed_leveling" not in cmd and "extrude_cali_flag" not in cmd
    assert cmd["vibration_cali"] is True


def test_print_url_directory_is_the_one_the_upload_writes_to(tmp_path):
    from bambu_cli.commands.files import cmd_upload

    uploads = []
    printer = SimpleNamespace(
        simulation_mode=False,
        last_size_verified=True,
        status=lambda *a, **k: {"gcode_state": "IDLE"},
        upload_file=lambda local, remote, **kw: uploads.append(remote) or True,
        remote_file_path=lambda filename, **kw: f"{PRINTER_MODEL_DIR}{filename}",
    )
    path = make_ready_file(tmp_path, "part.3mf")
    cmd_upload(
        argparse.Namespace(file=str(path), dry_run=False, json=False, progress=False),
        ctx=argparse.Namespace(printer=lambda: printer),
    )
    assert uploads == [f"{PRINTER_MODEL_DIR}part.3mf"]
    for model, scheme in ((get_model("P2S"), "ftp://"), (get_model("P1P"), "file:///sdcard")):
        url = json.loads(generate_print_payload("part.3mf", model=model))["print"]["url"]
        assert url == f"{scheme}{uploads[0]}"


def _print_ns(**overrides):
    values = dict(file="a.3mf", confirm=True, dry_run=False, json=False, plate=None)
    values.update(overrides)
    return argparse.Namespace(**values)


def _print_ctx(model_key, printer=None):
    return argparse.Namespace(
        printer=printer
        or (lambda: BambuPrinter("1.2.3.4", "SN", "code", simulation_mode=True)),
        settings=argparse.Namespace(printer_model=model_key),
    )


@pytest.mark.parametrize(("key", "url_prefix"), [("P2S", "ftp:///model/"), ("P1S", "file:///sdcard/model/")])
def test_cmd_print_uses_the_configured_model(monkeypatch, key, url_prefix):
    from bambu_cli.commands import print_cmd

    sent = {}
    monkeypatch.setattr(
        "bambu_cli.protocols.mqtt.execute_print_command",
        lambda printer, payload, basename, dry_run=False, **_kw: sent.update(payload=json.loads(payload)),
    )
    print_cmd.cmd_print(_print_ns(), ctx=_print_ctx(key))
    assert sent["payload"]["print"]["url"] == f"{url_prefix}a.3mf"


# --- dual-nozzle refusal ------------------------------------------------------


def _refused_print(ns, ctx):
    from bambu_cli.commands import print_cmd

    with pytest.raises(BambuError) as caught:
        print_cmd.cmd_print(ns, ctx=ctx)
    return caught.value


@pytest.mark.parametrize("model", DUAL_MODELS, ids=lambda m: m.key)
@pytest.mark.parametrize("flags", [{"confirm": True}, {"confirm": False}, {"confirm": False, "dry_run": True}])
def test_print_refuses_dual_nozzle_before_touching_the_printer(model, flags):
    def no_printer():
        raise AssertionError("the printer must not be reached")

    exc = _refused_print(_print_ns(**flags), _print_ctx(model.key, printer=no_printer))
    assert exc.exit_code == EXIT_CONFIG_ERROR
    assert exc.failed_step == "config"
    assert str(exc) == dual_message(model.short_name)


def test_dual_nozzle_message_is_exact():
    assert dual_nozzle_refusal("H2DPRO") == dual_message("H2D Pro")
    assert dual_nozzle_refusal("P2S") is None
    assert dual_nozzle_refusal("P1P") is None
    # A model platecli does not know is refused too, never guessed.
    assert "not one platecli knows" in dual_nozzle_refusal("NOT-A-PRINTER")
    assert "not set" in dual_nozzle_refusal("")


def test_print_json_envelope_for_dual_nozzle_refusal(monkeypatch, tmp_path, capsys):
    ctx = RuntimeContext(settings=replace(Settings(), printer_model="H2D"), simulation=True)
    monkeypatch.setattr(RuntimeContext, "for_request", classmethod(lambda cls, args: ctx))
    exc = run_main(monkeypatch, tmp_path, ["--sim", "print", "ready.3mf", "--confirm", "--json"])
    assert exc is not None and exc.code == EXIT_CONFIG_ERROR
    payload = read_json(capsys)
    assert payload["status"] == "error"
    assert payload["command"] == "print"
    assert payload["failed_step"] == "config"
    assert payload["exit_code"] == EXIT_CONFIG_ERROR
    assert payload["error"] == dual_message("H2D")
    assert payload["file"] == "ready.3mf"


def _job_ctx(model_key):
    return RuntimeContext(settings=replace(Settings(), printer_model=model_key))


def _spy_steps(calls):
    def spy(name):
        def _run(args):
            calls.append(name)
            return "ready.3mf"

        return _run

    return JobSteps(download=spy("download"), slice=spy("slice"), upload=spy("upload"), print_=spy("print"))


def _job_args(*argv):
    return build_parser().parse_args(list(argv))


@pytest.mark.parametrize("verb", ["job", "send"])
@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
@pytest.mark.parametrize("model", DUAL_MODELS, ids=lambda m: m.key)
def test_job_confirm_refuses_dual_nozzle_before_any_work(tmp_path, capsys, model, extra, verb):
    ready = make_ready_file(tmp_path)
    calls = []
    args = _job_args(verb, str(ready), "--confirm", "--json", *extra)
    with pytest.raises(BambuError) as caught:
        _run_job(_job_ctx(model.key), args, _spy_steps(calls))
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert calls == []
    payload = read_json(capsys)
    assert payload["status"] == "error"
    assert payload["failed_step"] == "config"
    assert payload["exit_code"] == EXIT_CONFIG_ERROR
    assert payload["error"] == dual_message(model.short_name)
    assert payload["printed"] is False and payload["uploaded"] is False


def test_job_url_source_with_confirm_is_refused_before_the_url_is_checked(capsys):
    calls = []
    args = _job_args("job", "https://example.com/model.stl", "--confirm", "--json")
    with pytest.raises(BambuError) as caught:
        _run_job(_job_ctx("H2D"), args, _spy_steps(calls))
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert calls == []
    assert read_json(capsys)["failed_step"] == "config"


def test_job_dry_run_prediction_matches_the_real_run_refusal(tmp_path, capsys):
    ready = make_ready_file(tmp_path)
    outcomes = []
    for extra in ((), ("--dry-run",)):
        args = _job_args("job", str(ready), "--confirm", "--json", *extra)
        with pytest.raises(BambuError) as caught:
            _run_job(_job_ctx("X2D"), args, _spy_steps([]))
        outcomes.append((caught.value.exit_code, caught.value.failed_step, read_json(capsys)["error"]))
    assert outcomes[0] == outcomes[1]


@pytest.mark.parametrize("flags", [(), ("--upload-only",), ("--confirm", "--upload-only")])
def test_job_without_a_print_still_uploads_on_dual_nozzle(tmp_path, capsys, flags):
    ready = make_ready_file(tmp_path)
    calls = []
    args = _job_args("job", str(ready), "--json", *flags)
    _run_job(_job_ctx("H2D"), args, _spy_steps(calls))
    assert calls == ["upload"]
    assert read_json(capsys)["uploaded"] is True


def test_job_dry_run_without_confirm_is_allowed_on_dual_nozzle(tmp_path, capsys):
    ready = make_ready_file(tmp_path)
    args = _job_args("job", str(ready), "--dry-run", "--json")
    _run_job(_job_ctx("H2D"), args, _spy_steps([]))
    payload = read_json(capsys)
    assert payload["status"] == "dry_run_local_skipped"
    assert payload["would_print"] is False


def test_job_confirm_still_prints_on_single_nozzle(tmp_path, capsys):
    ready = make_ready_file(tmp_path)
    calls = []
    _run_job(_job_ctx("P2S"), _job_args("job", str(ready), "--confirm", "--json"), _spy_steps(calls))
    assert calls == ["upload", "print"]
    assert read_json(capsys)["printed"] is True


def test_go_wizard_cannot_start_a_print_on_dual_nozzle(tmp_path):
    from bambu_cli.interactive import core
    from bambu_cli.interactive import session

    sliced = make_ready_file(tmp_path, "sliced.3mf")
    calls = []
    steps = core.GoSteps(
        job=lambda ns: _run_job(_job_ctx("H2D"), ns, _spy_steps(calls)),
        ams_material=lambda args: None,
    )
    deps = SimpleNamespace(get_steps=lambda: steps, get_prompts=lambda: MagicMock())
    state = core.WizardState(printable_path=str(sliced), sliced=True, material="PLA")
    args = argparse.Namespace(json=False, cmd="go")
    with pytest.raises(BambuError) as caught:
        session._run_print(args, deps, state, confirm=True)
    assert caught.value.exit_code == EXIT_CONFIG_ERROR
    assert calls == []


# --- Developer Mode at print start --------------------------------------------


@pytest.fixture(autouse=True)
def _short_developer_mode_grace(monkeypatch):
    """The wait for an ack after a Developer-Mode-off report is 2 s; keep tests quick."""
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 0.05)


class _ScriptedClient:
    """An MQTT client that answers the connect with the reports it is given."""

    def __init__(self, reports):
        self.reports = reports
        self.published = []
        self.subscribed = []
        self.on_connect = None
        self.on_message = None

    def connect(self, *args, **kwargs):
        return 0

    def subscribe(self, topic, *args, **kwargs):
        self.subscribed.append(topic)

    def publish(self, topic, payload, *args, **kwargs):
        self.published.append((topic, payload))

    def loop_start(self):
        self.on_connect(self, None, None, 0)
        for report in self.reports:
            msg = MagicMock()
            msg.payload = json.dumps(report).encode()
            self.on_message(self, None, msg)

    def loop_stop(self):
        pass

    def disconnect(self):
        pass


def _start_print(monkeypatch, reports, *, command_timeout=30):
    monkeypatch.setattr(mqtt_mod, "_mqtt_connect", lambda printer, client: None)
    client = _ScriptedClient(reports)
    printer = SimpleNamespace(serial="SERIAL01", simulation_mode=False)
    mqtt_print.execute_print_command(
        printer, "{}", "x.3mf", command_timeout=command_timeout, client_factory=lambda p, cid: client
    )
    return client


def _failed_print(monkeypatch, reports, **kwargs):
    with pytest.raises(BambuError) as caught:
        _start_print(monkeypatch, reports, **kwargs)
    return caught.value


def _full_report(fun):
    return {"print": {"command": "push_status", "gcode_state": "IDLE", "fun": fun}}


def test_developer_mode_off_report_fails_the_print_at_once(monkeypatch):
    # command_timeout=30 would wait 35 s for an ack: returning proves it stopped.
    exc = _failed_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF)])
    assert str(exc) == DEVELOPER_MODE_OFF_MESSAGE
    assert exc.exit_code == EXIT_PRINTER_ERROR
    assert exc.failed_step == "print"
    assert exc.detail == {"cause": "developer_mode_off"}
    assert exc.extra == {"file": "x.3mf", "printed": False}


def test_developer_mode_off_from_flag3_also_fails(monkeypatch):
    report = {"print": {"command": "push_status", "gcode_state": "IDLE", "flag3": 0x10}}
    assert str(_failed_print(monkeypatch, [report])) == DEVELOPER_MODE_OFF_MESSAGE


def test_developer_mode_off_adds_no_requests(monkeypatch):
    printer = SimpleNamespace(serial="SERIAL01", simulation_mode=False)
    client = _ScriptedClient([_full_report(FUN_DEVELOPER_MODE_OFF)])
    monkeypatch.setattr(mqtt_mod, "_mqtt_connect", lambda printer, client: None)
    with pytest.raises(BambuError):
        mqtt_print.execute_print_command(printer, "{}", "x.3mf", client_factory=lambda p, cid: client)
    assert client.published == [("device/SERIAL01/request", "{}")]


def test_developer_mode_off_error_reaches_the_job_summary(monkeypatch, tmp_path, capsys):
    ready = make_ready_file(tmp_path)

    def print_step(ns):
        _start_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF)])

    steps = JobSteps(upload=lambda ns: "ready.3mf", print_=print_step)
    with pytest.raises(BambuError):
        _run_job(_job_ctx("P1P"), _job_args("job", str(ready), "--confirm", "--json"), steps)
    payload = read_json(capsys)
    assert payload["failed_step"] == "print"
    assert payload["exit_code"] == EXIT_PRINTER_ERROR
    assert payload["printed"] is False
    assert payload["print_error"]["detail"] == {"cause": "developer_mode_off"}
    assert payload["print_error"]["error"] == DEVELOPER_MODE_OFF_MESSAGE


def test_developer_mode_off_error_reaches_the_print_envelope(monkeypatch, tmp_path, capsys):
    def refuse(printer, payload, basename, dry_run=False, **_kw):
        mqtt_print.abort_developer_mode_off(basename)

    monkeypatch.setattr("bambu_cli.protocols.mqtt.execute_print_command", refuse)
    exc = run_main(monkeypatch, tmp_path, ["--sim", "print", "ready.3mf", "--confirm", "--json"])
    assert exc is not None and exc.code == EXIT_PRINTER_ERROR
    payload = read_json(capsys)
    assert payload["failed_step"] == "print"
    assert payload["error"] == DEVELOPER_MODE_OFF_MESSAGE
    assert payload["detail"] == {"cause": "developer_mode_off"}
    assert payload["printed"] is False
    assert payload["file"] == "ready.3mf"


@pytest.mark.parametrize("reason", ["mqtt message verify failed", "MQTT Message Verify Failed (0x1)"])
def test_verify_failed_reject_is_reported_as_developer_mode_off(monkeypatch, reason):
    ack = {"print": {"command": "project_file", "result": "failed", "reason": reason}}
    exc = _failed_print(monkeypatch, [ack])
    assert str(exc) == DEVELOPER_MODE_OFF_MESSAGE
    assert exc.exit_code == EXIT_PRINTER_ERROR
    assert exc.failed_step == "print"
    assert exc.detail == {"cause": "developer_mode_off"}


def test_other_rejects_are_unchanged(monkeypatch):
    ack = {"print": {"command": "project_file", "result": "failed", "reason": "file not found"}}
    exc = _failed_print(monkeypatch, [ack])
    assert exc.exit_code == EXIT_PRINTER_ERROR
    assert exc.detail == {}
    assert "Developer Mode" not in str(exc)


def test_an_ack_before_the_developer_mode_report_is_not_failed(monkeypatch):
    ack = {"print": {"command": "project_file", "result": "success"}}
    _start_print(monkeypatch, [ack, _full_report(FUN_DEVELOPER_MODE_OFF)])


class _ThreadedClient:
    """A client whose network thread delivers ``steps``: a report, or a float pause."""

    def __init__(self, steps):
        self.steps = steps
        self.published = []
        self.on_connect = None
        self.on_message = None
        self.thread = None
        self.errors = []

    def connect(self, *args, **kwargs):
        return 0

    def subscribe(self, topic, *args, **kwargs):
        pass

    def publish(self, topic, payload, *args, **kwargs):
        self.published.append((topic, payload))

    def _run(self):
        try:
            for step in self.steps:
                if isinstance(step, float):
                    threading.Event().wait(step)
                    continue
                msg = MagicMock()
                msg.payload = json.dumps(step).encode()
                self.on_message(self, None, msg)
        except BaseException as exc:  # noqa: BLE001 -- surfaced by the test, never lost on the thread
            self.errors.append(exc)

    def loop_start(self):
        self.on_connect(self, None, None, 0)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # Like paho, stopping the loop does not wait for messages still in flight.
    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def finish(self):
        assert self.thread is not None
        self.thread.join(5)
        assert not self.thread.is_alive()
        assert self.errors == []


def _threaded_print(monkeypatch, steps, *, command_timeout=30):
    monkeypatch.setattr(mqtt_mod, "_mqtt_connect", lambda printer, client: None)
    client = _ThreadedClient(steps)
    printer = SimpleNamespace(serial="SERIAL01", simulation_mode=False)
    outcome = None
    try:
        mqtt_print.execute_print_command(
            printer, "{}", "x.3mf", command_timeout=command_timeout, client_factory=lambda p, cid: client
        )
    except BambuError as exc:
        outcome = exc
    finally:
        client.finish()
    return outcome


SUCCESS_ACK = {"print": {"command": "project_file", "result": "success"}}


def test_a_success_ack_just_after_the_developer_mode_report_is_accepted(monkeypatch):
    # The ack comes 0.1 s after the report, inside the grace: the print started.
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 2.0)
    outcome = _threaded_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF), 0.1, SUCCESS_ACK])
    assert outcome is None


def test_a_developer_mode_report_with_no_ack_fails_after_the_grace(monkeypatch):
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 0.15)
    started = time.monotonic()
    outcome = _threaded_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF)])
    elapsed = time.monotonic() - started
    assert outcome is not None and outcome.detail == {"cause": "developer_mode_off"}
    assert str(outcome) == DEVELOPER_MODE_OFF_MESSAGE
    assert 0.1 <= elapsed < 5  # it waited for the grace but not for the 35 s ack timeout


def test_a_verify_failed_reject_after_the_developer_mode_report_is_developer_mode_off(monkeypatch):
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 2.0)
    reject = {"print": {"command": "project_file", "result": "failed", "reason": "mqtt message verify failed"}}
    outcome = _threaded_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF), 0.05, reject])
    assert outcome is not None and outcome.detail == {"cause": "developer_mode_off"}


def test_another_reject_after_the_developer_mode_report_is_reported_as_a_reject(monkeypatch, caplog):
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 2.0)
    reject = {"print": {"command": "project_file", "result": "failed", "reason": "file not found"}}
    outcome = _threaded_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF), 0.05, reject])
    assert outcome is not None and outcome.detail == {} and outcome.exit_code == EXIT_PRINTER_ERROR
    assert "rejected print of x.3mf: file not found" in caplog.text
    assert "Developer Mode" not in caplog.text


def test_a_print_error_after_the_developer_mode_report_is_reported_as_one(monkeypatch, caplog):
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 2.0)
    error = {"print": {"command": "project_file", "print_error": 1234}}
    outcome = _threaded_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF), 0.05, error])
    assert outcome is not None and outcome.detail == {} and outcome.exit_code == EXIT_PRINTER_ERROR
    assert "Print failed with error code 1234" in caplog.text
    assert "Developer Mode" not in caplog.text


def test_the_grace_never_outlasts_the_command_timeout(monkeypatch):
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 30.0)
    started = time.monotonic()
    # The report is delivered before the wait starts; the ack timeout is 0 s.
    outcome = _failed_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_OFF)], command_timeout=-5)
    assert time.monotonic() - started < 5
    assert outcome.detail == {"cause": "developer_mode_off"}


def test_ack_timeout_hints_at_developer_mode(monkeypatch):
    # A negative timeout makes the ack wait (timeout + 5 s) zero without sleeping.
    exc = _failed_print(monkeypatch, [], command_timeout=-5)
    assert exc.exit_code == EXIT_TIMEOUT
    assert str(exc).endswith(DEVELOPER_MODE_TIMEOUT_HINT)
    assert "check `plate status` before printing again." in str(exc)
    assert exc.extra["printed"] is None and exc.extra["sent"] is True


def test_ack_timeout_has_no_hint_when_developer_mode_was_seen_on(monkeypatch):
    exc = _failed_print(monkeypatch, [_full_report(FUN_DEVELOPER_MODE_ON)], command_timeout=-5)
    assert exc.exit_code == EXIT_TIMEOUT
    assert "Developer Mode" not in str(exc)


def test_ack_timeout_with_no_developer_mode_information_keeps_the_hint(monkeypatch):
    # Firmware that sends neither `fun` nor `flag3`: Developer Mode is unknown, not on.
    delta = {"print": {"command": "push_status", "gcode_state": "IDLE"}}
    exc = _failed_print(monkeypatch, [delta], command_timeout=-5)
    assert str(exc).endswith(DEVELOPER_MODE_TIMEOUT_HINT)


# --- pre-print status read (go / TUI) -----------------------------------------


def _fed_state():
    from bambu_cli.interactive import core

    return core.WizardState(material="PLA", detected_ams_material="PLA", detected_ams_slot=2)


def test_ams_reread_refuses_when_the_snapshot_says_developer_mode_is_off():
    from bambu_cli.interactive import core

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": FUN_DEVELOPER_MODE_OFF})
        on_active_slot(2)
        return "PLA"

    with pytest.raises(BambuError) as caught:
        core.ams_change_problem(detector, argparse.Namespace(), _fed_state())
    assert str(caught.value) == DEVELOPER_MODE_BEFORE_SEND_MESSAGE
    assert "refused" not in str(caught.value)
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert caught.value.failed_step == "print"
    assert caught.value.detail == {"cause": "developer_mode_off"}


@pytest.mark.parametrize("report", [{"fun": FUN_DEVELOPER_MODE_ON}, {"gcode_state": "IDLE"}])
def test_ams_reread_continues_when_developer_mode_is_on_or_unknown(report):
    from bambu_cli.interactive import core

    def detector(args, on_active_slot=None):
        on_active_slot.see_report(report)
        on_active_slot(2)
        return "PLA"

    assert core.ams_change_problem(detector, argparse.Namespace(), _fed_state()) is None


def test_the_real_ams_reader_passes_its_snapshot_to_the_caller(monkeypatch):
    from bambu_cli.interactive import core

    printer = SimpleNamespace(status=lambda: {"fun": FUN_DEVELOPER_MODE_OFF})
    monkeypatch.setattr(
        RuntimeContext, "for_request", classmethod(lambda cls, args: SimpleNamespace(printer=lambda: printer))
    )
    probe = core._DetectionProbe()
    assert core.read_loaded_ams_material(argparse.Namespace(), probe) is None
    assert probe.developer_mode is False


def test_go_wizard_stops_before_the_job_when_developer_mode_is_off(tmp_path):
    from bambu_cli.interactive import core
    from bambu_cli.interactive import session

    jobs = []

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": FUN_DEVELOPER_MODE_OFF})
        on_active_slot(2)
        return "PLA"

    steps = core.GoSteps(job=lambda ns: jobs.append(ns), ams_material=detector)
    deps = SimpleNamespace(get_steps=lambda: steps, get_prompts=lambda: MagicMock())
    state = _fed_state()
    state.printable_path = str(make_ready_file(tmp_path, "sliced.3mf"))
    with pytest.raises(BambuError) as caught:
        session._run_print(argparse.Namespace(json=False, cmd="go"), deps, state, confirm=True)
    assert str(caught.value) == DEVELOPER_MODE_BEFORE_SEND_MESSAGE
    assert jobs == []


def test_go_wizard_keeps_the_sliced_file_when_developer_mode_is_off(tmp_path, monkeypatch):
    from bambu_cli.interactive import core
    from bambu_cli.interactive import session

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    workdir = tmp_path / "work"
    workdir.mkdir()
    sliced = workdir / "sliced.gcode.3mf"
    sliced.write_text("sliced")

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": FUN_DEVELOPER_MODE_OFF})
        on_active_slot(2)
        return "PLA"

    prompts = MagicMock()
    steps = core.GoSteps(job=lambda ns: None, ams_material=detector)
    deps = SimpleNamespace(get_steps=lambda: steps, get_prompts=lambda: prompts)
    state = _fed_state()
    state.workdir = str(workdir)
    state.printable_path = str(sliced)
    state.sliced = True
    try:
        with pytest.raises(BambuError) as caught:
            session._run_print(argparse.Namespace(json=False, cmd="go"), deps, state, confirm=True)
    finally:
        core.cleanup_workdir(state)
    assert str(caught.value) == DEVELOPER_MODE_BEFORE_SEND_MESSAGE
    assert state.kept_path and (tmp_path / "cwd" / "sliced.gcode.3mf").read_text() == "sliced"
    assert core.os.path.exists(state.kept_path)
    printed = [call.args[0] for call in prompts.print.call_args_list]
    assert len(printed) == 1 and "Sliced file kept at" in printed[0]


# --- dual-nozzle slice refusal in the job pipeline -----------------------------


def _slice_refusal(model_key):
    return dual_nozzle_slice_refusal(model_key)


def _run_refused(source, extra, capsys, model="H2D"):
    calls = []
    args = _job_args("job", source, "--json", *extra)
    with pytest.raises(BambuError) as caught:
        _run_job(_job_ctx(model), args, _spy_steps(calls))
    return calls, caught.value, read_json(capsys)


@pytest.mark.parametrize("extra", [(), ("--dry-run",), ("--upload-only",)])
def test_job_local_stl_refused_on_dual_nozzle_before_slicing(tmp_path, capsys, extra):
    stl = tmp_path / "part.stl"
    stl.write_text("solid x\nendsolid x\n")
    calls, exc, payload = _run_refused(str(stl), extra, capsys)
    assert calls == []
    assert exc.exit_code == EXIT_CONFIG_ERROR
    assert payload["failed_step"] == "slice"
    assert payload["error"] == _slice_refusal("H2D")
    assert payload["uploaded"] is False


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_job_stl_url_refused_on_dual_nozzle_before_download(capsys, extra):
    calls, exc, payload = _run_refused("https://example.com/model.stl", extra, capsys)
    assert calls == []
    assert exc.exit_code == EXIT_CONFIG_ERROR
    assert payload["failed_step"] == "slice"
    assert payload["error"] == _slice_refusal("H2D")


def test_job_3mf_url_still_downloads_on_dual_nozzle(tmp_path, capsys):
    calls = []
    args = _job_args("job", "https://example.com/model.3mf", "--json")
    try:
        _run_job(_job_ctx("H2D"), args, _spy_steps(calls))
    except BambuError:
        pass
    assert calls[:1] == ["download"]


@pytest.mark.parametrize("extra", [(), ("--dry-run",)])
def test_job_local_zip_with_stl_refused_on_dual_nozzle_before_extracting(tmp_path, capsys, monkeypatch, extra):
    import zipfile

    def no_extract(*_a, **_k):
        raise AssertionError("the ZIP must not be extracted")

    monkeypatch.setattr("bambu_cli.job.orchestrate._extract_zip_model", no_extract)
    archive = tmp_path / "bundle.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("part.stl", "solid x\nendsolid x\n")
    calls, exc, payload = _run_refused(str(archive), extra, capsys)
    assert calls == []
    assert exc.exit_code == EXIT_CONFIG_ERROR
    assert payload["failed_step"] == "slice"
    assert payload["error"] == _slice_refusal("H2D")


def test_job_url_without_model_extension_still_downloads_on_dual_nozzle(capsys):
    # A ?id= link may land a printer-ready file (Content-Disposition), so it is
    # only judged after the download.
    calls = []
    args = _job_args("job", "https://example.com/dl?id=5", "--json")
    try:
        _run_job(_job_ctx("H2D"), args, _spy_steps(calls))
    except BambuError:
        pass
    assert calls[:1] == ["download"]


def test_job_confirm_refusal_wins_over_slice_refusal(tmp_path, capsys):
    stl = tmp_path / "part.stl"
    stl.write_text("solid x\nendsolid x\n")
    calls, _, payload = _run_refused(str(stl), ("--confirm",), capsys)
    assert calls == [] and payload["failed_step"] == "config"


def test_job_stl_still_slices_on_single_nozzle(tmp_path, capsys):
    stl = tmp_path / "part.stl"
    stl.write_text("solid x\nendsolid x\n")
    calls = []
    try:
        _run_job(_job_ctx("P1P"), _job_args("job", str(stl), "--json"), _spy_steps(calls))
    except BambuError:
        pass
    assert calls[:1] == ["slice"]


# --- external spool: Developer Mode is checked before the upload too --------------


def _spool_state():
    from bambu_cli.interactive import core

    return core.WizardState(material="PLA")


def test_external_spool_reread_refuses_when_developer_mode_is_off():
    from bambu_cli.interactive import core

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": FUN_DEVELOPER_MODE_OFF})
        return None

    with pytest.raises(BambuError) as caught:
        core.ams_change_problem(detector, argparse.Namespace(), _spool_state())
    assert str(caught.value) == DEVELOPER_MODE_BEFORE_SEND_MESSAGE
    assert caught.value.detail == {"cause": "developer_mode_off"}


def test_external_spool_reread_refuses_on_flag3_developer_mode_bit():
    from bambu_cli.interactive import core

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"flag3": 0x10})
        return None

    # flag3 bit 0x10 with no ``fun`` reads as "Developer Mode off".
    with pytest.raises(BambuError, match="Developer Mode is off"):
        core.ams_change_problem(detector, argparse.Namespace(), _spool_state())


@pytest.mark.parametrize("kind", ["none", "raises", "unknown", "on"])
def test_external_spool_reread_fails_open(kind):
    from bambu_cli.interactive import core

    def detector(args, on_active_slot=None):
        if kind == "raises":
            raise RuntimeError("status read failed")
        if kind == "unknown":
            on_active_slot.see_report({"gcode_state": "IDLE"})
        if kind == "on":
            on_active_slot.see_report({"fun": FUN_DEVELOPER_MODE_ON})
        return None

    assert core.ams_change_problem(detector, argparse.Namespace(), _spool_state()) is None


def test_go_wizard_external_spool_stops_before_the_job_and_keeps_the_slice(tmp_path, monkeypatch):
    from bambu_cli.interactive import core
    from bambu_cli.interactive import session

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    workdir = tmp_path / "work"
    workdir.mkdir()
    sliced = workdir / "sliced.gcode.3mf"
    sliced.write_text("sliced")
    jobs = []

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": FUN_DEVELOPER_MODE_OFF})
        return None

    prompts = MagicMock()
    steps = core.GoSteps(job=lambda ns: jobs.append(ns), ams_material=detector)
    deps = SimpleNamespace(get_steps=lambda: steps, get_prompts=lambda: prompts)
    state = _spool_state()
    state.workdir = str(workdir)
    state.printable_path = str(sliced)
    state.sliced = True
    try:
        with pytest.raises(BambuError) as caught:
            session._run_print(argparse.Namespace(json=False, cmd="go"), deps, state, confirm=True)
    finally:
        core.cleanup_workdir(state)
    assert str(caught.value) == DEVELOPER_MODE_BEFORE_SEND_MESSAGE
    assert jobs == []
    assert state.kept_path and (cwd / "sliced.gcode.3mf").read_text() == "sliced"
    printed = [call.args[0] for call in prompts.print.call_args_list]
    assert len(printed) == 1 and "Sliced file kept at" in printed[0]


@pytest.mark.parametrize("confirm", [True, False])
def test_go_wizard_external_spool_reads_status_only_when_the_print_starts(tmp_path, confirm):
    from bambu_cli.interactive import core
    from bambu_cli.interactive import session

    jobs = []
    reads = []

    def detector(args, on_active_slot=None):
        reads.append(1)
        return None

    steps = core.GoSteps(job=lambda ns: jobs.append(ns), ams_material=detector)
    deps = SimpleNamespace(get_steps=lambda: steps, get_prompts=lambda: MagicMock())
    state = _spool_state()
    state.printable_path = str(make_ready_file(tmp_path, "sliced.3mf"))
    session._run_print(argparse.Namespace(json=False, cmd="go"), deps, state, confirm=confirm)
    assert len(jobs) == 1
    assert len(reads) == (1 if confirm else 0)
