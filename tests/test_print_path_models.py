"""Print start per printer model: URL and flags, dual-nozzle refusal, Developer Mode.

Newer printers refuse ``file:///sdcard/...`` and decide calibration from
integer flags; dual-nozzle printers need an AMS mapping platecli does not build;
and a printer with authorization control and Developer Mode off drops or
refuses unsigned print starts.
"""

from __future__ import annotations

import argparse
import json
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
from bambu_cli.printer_models import PRINTER_MODELS, get_model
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


def test_p1p_payload_is_pinned_byte_for_byte():
    assert generate_print_payload("Cube Test.gcode.3mf") == P1P_PAYLOAD
    assert generate_print_payload("Cube Test.gcode.3mf", model=get_model("P1P")) == P1P_PAYLOAD


@pytest.mark.parametrize("model", SDCARD_MODELS, ids=lambda m: m.key)
def test_sdcard_models_keep_todays_payload(model):
    assert generate_print_payload("Cube Test.gcode.3mf", model=model) == P1P_PAYLOAD


def test_unknown_model_keeps_todays_payload():
    assert generate_print_payload("Cube Test.gcode.3mf", model=get_model("NOT-A-PRINTER")) == P1P_PAYLOAD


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
        printer=printer or (lambda: object()), settings=argparse.Namespace(printer_model=model_key)
    )


@pytest.mark.parametrize(("key", "url_prefix"), [("P2S", "ftp:///model/"), ("P1S", "file:///sdcard/model/")])
def test_cmd_print_uses_the_configured_model(monkeypatch, key, url_prefix):
    from bambu_cli.commands import print_cmd

    sent = {}
    monkeypatch.setattr(
        "bambu_cli.protocols.mqtt.execute_print_command",
        lambda printer, payload, basename, dry_run=False: sent.update(payload=json.loads(payload)),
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
    assert dual_nozzle_refusal("NOT-A-PRINTER") is None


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
    def refuse(printer, payload, basename, dry_run=False):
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


@pytest.mark.parametrize("order", ["report-first", "ack-first"])
def test_an_accepted_print_is_not_failed_by_a_developer_mode_report(monkeypatch, order):
    ack = {"print": {"command": "project_file", "result": "success"}}
    reports = [_full_report(FUN_DEVELOPER_MODE_OFF), ack] if order == "report-first" else [ack, _full_report("3EC1AFFF9CFF")]
    _start_print(monkeypatch, reports)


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
    # P1/A1 firmware sends neither `fun` nor `flag3`: Developer Mode is unknown, not on.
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
    assert str(caught.value) == DEVELOPER_MODE_OFF_MESSAGE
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
    assert str(caught.value) == DEVELOPER_MODE_OFF_MESSAGE
    assert jobs == []

