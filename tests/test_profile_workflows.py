"""Tests for profile-aware CLI, wizard, status, doctor, and snapshot workflows."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import sys
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli import config as config_mod
from bambu_cli import context as context_mod
from bambu_cli.commands import doctor as doctor_mod
from bambu_cli.commands import snapshot as snapshot_mod
from bambu_cli.commands import status as status_mod
from bambu_cli.constants import EXIT_CONFIG_ERROR
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.interactive import core as interactive_core
from bambu_cli.interactive.session import GoDeps, WizardState, _check_local_source_slicer, _step_preflight, _step_printer
from tests.json_contract_base import read_json, run_main


def _write_multi_no_default(tmp_path: Path) -> tuple[Path, dict]:
    orca = tmp_path / "orca-slicer"
    orca.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    orca.chmod(0o755)
    profiles = tmp_path / "profiles"
    machine = profiles / "machine"
    machine.mkdir(parents=True, exist_ok=True)
    (profiles / "process").mkdir(parents=True, exist_ok=True)
    (profiles / "filament").mkdir(parents=True, exist_ok=True)
    for model_name in ("Bambu Lab P1S", "Bambu Lab X1 Carbon"):
        (machine / f"{model_name} 0.4 nozzle.json").write_text("{}", encoding="utf-8")

    code_workshop = tmp_path / "access_code_workshop"
    code_studio = tmp_path / "access_code_studio"
    code_workshop.write_text("WORK1234\n", encoding="utf-8")
    code_studio.write_text("STUD5678\n", encoding="utf-8")
    if sys.platform != "win32":
        code_workshop.chmod(0o600)
        code_studio.chmod(0o600)

    cfg = {
        "orca_slicer": str(orca),
        "profiles_dir": str(profiles),
        "printers": {
            "workshop": {
                "printer_ip": "192.168.1.31",
                "serial": "SNWORK001",
                "username": "bblp",
                "model": "P1S",
                "nozzle": "0.4",
                "access_code_file": str(code_workshop),
            },
            "studio": {
                "printer_ip": "192.168.1.32",
                "serial": "SNSTUD002",
                "username": "bblp",
                "model": "X1C",
                "nozzle": "0.4",
                "access_code_file": str(code_studio),
            },
        },
    }
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if sys.platform != "win32":
        cfg_path.chmod(0o600)
    return cfg_path, cfg


@pytest.fixture(autouse=True)
def _restore_context():
    saved = context_mod.get_current()
    yield
    context_mod.set_current(saved)


# --- preview_rows includes profile name and IP -------------------------------


def test_preview_rows_includes_profile_name_and_ip(tmp_path):
    sliced = tmp_path / "cube.gcode.3mf"
    with zipfile.ZipFile(sliced, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config><metadata key="prediction" value="3600"/>'
            '<metadata key="weight" value="12.5"/></config>',
        )
    context_mod.set_current(
        RuntimeContext(
            settings=Settings(printer_model="P1S", printer_ip="192.168.1.31", nozzle_size="0.4"),
            printer_name="workshop",
        )
    )
    state = interactive_core.WizardState(material="PLA", quality="standard", printable_path=str(sliced), sliced=True)
    rows = dict(interactive_core.preview_rows(state, str(tmp_path / "cube.stl")))
    assert "workshop" in rows["Printer"]
    assert "192.168.1.31" in rows["Printer"]
    assert "0.4mm nozzle" in rows["Printer"]


# --- CLI deferred multi-printer resolution for go and tui --------------------


def test_cli_defers_unresolved_multi_printer_for_go_and_tui(monkeypatch, tmp_path):
    cfg_path, _ = _write_multi_no_default(tmp_path)
    monkeypatch.delenv("PLATE_PRINTER", raising=False)

    for cmd_name in ("go", "tui"):
        captured: dict = {}

        def fake_handler(args, _captured=captured):
            _captured["raw_printers"] = sorted(context_mod.current_raw_config().get("printers", {}).keys())
            _captured["printer_name"] = context_mod.current_printer_name()

        with patch(f"bambu_cli.commands.cmd_{cmd_name}", side_effect=fake_handler):
            exc = run_main(monkeypatch, tmp_path, [cmd_name], config_path=str(cfg_path))
        assert exc is None
        assert captured["raw_printers"] == ["studio", "workshop"]
        assert captured["printer_name"] is None


def test_cli_still_aborts_unresolved_multi_printer_for_non_interactive_and_invalid_flag(monkeypatch, tmp_path, capsys):
    cfg_path, _ = _write_multi_no_default(tmp_path)
    monkeypatch.delenv("PLATE_PRINTER", raising=False)

    # Non-interactive command must still abort
    exc = run_main(monkeypatch, tmp_path, ["status", "--json"], config_path=str(cfg_path))
    assert exc is not None
    assert exc.code == EXIT_CONFIG_ERROR
    payload = read_json(capsys)
    assert payload["failed_step"] == "config"
    assert "default_printer" in payload["error"]

    # Invalid explicit --printer must still abort even for tui/go
    exc2 = run_main(monkeypatch, tmp_path, ["--printer", "nonexistent", "tui"], config_path=str(cfg_path))
    assert exc2 is not None
    assert exc2.code == EXIT_CONFIG_ERROR


def test_go_preflight_and_printer_step_handle_unresolved_multi_printer(tmp_path):
    _, cfg = _write_multi_no_default(tmp_path)
    context_mod.set_current(RuntimeContext(raw_config=cfg, printer_name=None))

    printed: list[str] = []

    class _FakePrompts:
        def print(self, msg: str) -> None:
            printed.append(msg)

        def confirm(self, msg: str, default: bool = False) -> bool:
            raise AssertionError(f"Unexpected confirm prompt: {msg}")

        def choice(self, label: str, choices: list[str], default: str | None = None) -> str:
            # Accepting the default when no profile was active must still apply_config!
            assert default == choices[0]
            return default

    deps = GoDeps(prompts=_FakePrompts())
    args = argparse.Namespace(cmd="go", sim=False, printer=None)
    state = WizardState(source=str(tmp_path / "cube.stl"))

    # Preflight hands off without prompting for setup
    _step_preflight(args, deps)
    # Local slicer check defers until _step_printer resolves the profile
    _check_local_source_slicer(state)
    # _step_printer prompts and applies the chosen profile
    _step_printer(args, deps, state)

    assert context_mod.current_printer_name() == "workshop"
    assert context_mod.current_settings().printer_ip == "192.168.1.31"
    assert args.printer == "workshop"
    assert not any("(active)" in line for line in printed)


# --- plate status header & plate doctor hint ---------------------------------


def test_cmd_status_header_includes_active_profile_name():
    printer = MagicMock()
    printer.status.return_value = {
        "gcode_state": "IDLE",
        "mc_percent": 0,
        "bed_temper": 25,
        "bed_target_temper": 0,
        "nozzle_temper": 26,
        "nozzle_target_temper": 0,
        "cooling_fan_speed": 0,
        "wifi_signal": "-50dBm",
    }
    ctx = RuntimeContext(
        settings=Settings(printer_ip="192.168.1.31", printer_model="P1S"),
        printer_name="workshop",
        _printer=printer,
    )
    messages: list[str] = []
    with patch.object(status_mod.logger, "info", side_effect=lambda m, *a, **k: messages.append(str(m))):
        status_mod.cmd_status(argparse.Namespace(json=False, monitor=False), ctx=ctx)
    assert any("Bambu Printer Status (workshop)" in m for m in messages)


def test_cmd_doctor_model_mismatch_hint_includes_printer_flag(tmp_path):
    printer = MagicMock()
    printer.test_connection.return_value = None
    printer.get_cert_fingerprint.return_value = "a" * 64
    printer.status.return_value = {"gcode_state": "IDLE", "sw_ver": "01.07.00.00", "hw_ver": "P1S"}
    printer.get_version.return_value = [{"name": "ota", "sw_ver": "01.07.00.00", "product_name": "Bambu Lab P1S"}]
    ftp_cm = MagicMock()
    ftp_cm.__enter__.return_value = MagicMock()
    printer.ftps_session.return_value = ftp_cm
    printer.storage_layout.return_value = "/model"

    ctx = RuntimeContext(
        settings=Settings(printer_ip="192.168.1.31", printer_model="A1", cert_fingerprint="a" * 64),
        printer_name="workshop",
        _printer=printer,
    )
    warnings: list[str] = []
    cap_out = tmp_path / "caps.json"
    args = argparse.Namespace(json=False, verbose=False, output=str(cap_out), printer="workshop")
    with (
        patch.object(doctor_mod, "load_config", return_value={}),
        patch.object(doctor_mod.logger, "warning", side_effect=lambda m, *a, **k: warnings.append(str(m))),
        patch.object(doctor_mod.logger, "info"),
        patch("bambu_cli.interactive.core.slicer_preflight_problem", return_value=None),
    ):
        doctor_mod.cmd_doctor(args, ctx=ctx)

    assert any("run plate setup --printer workshop --model P1S" in w for w in warnings)


# --- Profile-scoped Docker camera container name -----------------------------


def test_profile_scoped_camera_container_name_in_settings_and_snapshot(tmp_path, capsys):
    _, cfg = _write_multi_no_default(tmp_path)

    # Named profiles get distinct profile-scoped default container names
    config_mod.apply_config(cfg, printer_name="workshop")
    assert context_mod.current_settings().camera_container_name == "bambu_camera_workshop"

    config_mod.apply_config(cfg, printer_name="studio")
    assert context_mod.current_settings().camera_container_name == "bambu_camera_studio"

    # Explicit camera_container_name is preserved
    cfg_explicit = json.loads(json.dumps(cfg))
    cfg_explicit["printers"]["workshop"]["camera_container_name"] = "custom_workshop_cam"
    config_mod.apply_config(cfg_explicit, printer_name="workshop")
    assert context_mod.current_settings().camera_container_name == "custom_workshop_cam"

    # Flat single-printer config keeps default "bambu_camera"
    config_mod.apply_config({"printer_ip": "192.168.1.50", "serial": "SNFLAT1"})
    assert context_mod.current_settings().camera_container_name == "bambu_camera"

    # cmd_snapshot uses the profile-scoped container name in docker calls and JSON
    jpeg = b"\xff\xd8" + b"\x00" * 64 + b"\xff\xd9"
    docker_calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        docker_calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")

    class _Resp(io.BytesIO):
        status = 200

    config_mod.apply_config(cfg, printer_name="workshop")
    args = argparse.Namespace(
        output=str(tmp_path / "snap.jpg"),
        json=True,
        unique=False,
        allow_camera_streamer=True,
    )
    snapshot_mod.cmd_snapshot(
        args,
        grab_frame=lambda printer: None,
        which=lambda name: "/usr/bin/docker",
        subprocess_run=fake_run,
        access_code_loader=lambda: "12345678",
        urlopen=lambda req, timeout=None: _Resp(jpeg),
        sleep=lambda s: None,
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["docker_container"] == "bambu_camera_workshop"
    assert any("bambu_camera_workshop" in cmd for cmd in docker_calls)
