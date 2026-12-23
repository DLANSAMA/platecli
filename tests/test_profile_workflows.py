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
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR, EXIT_FILE_ERROR
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.errors import BambuError
from bambu_cli.interactive import core as interactive_core
from bambu_cli.interactive.session import (
    GoDeps,
    WizardState,
    _check_local_source_slicer,
    _step_preflight,
    _step_printer,
)
from bambu_cli.setup_cmd import config_cmd as config_cmd_mod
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


# --- preflight multi-profile default_printer & per-profile profiles_dir -------


@pytest.mark.parametrize("default_value", ["", "   "])
def test_collect_preflight_treats_blank_default_printer_as_unset(default_value, monkeypatch, tmp_path):
    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg_path, cfg = _write_multi_no_default(tmp_path)
    cfg["default_printer"] = default_value
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    monkeypatch.delenv("PLATE_PRINTER", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))

    checks = preflight_mod.collect_preflight_checks(all_profiles=True)
    config_errors = [c for c in checks if c["name"] == "config" and c["status"] == "error"]
    assert config_errors == []
    assert not any("default_printer" in c["message"] for c in checks)


def test_collect_preflight_checks_per_profile_profiles_dir_when_top_level_missing(monkeypatch, tmp_path):
    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg_path, cfg = _write_multi_no_default(tmp_path)
    valid_profiles = cfg["profiles_dir"]
    cfg["profiles_dir"] = str(tmp_path / "missing_top_level_profiles")
    cfg["printers"]["workshop"]["profiles_dir"] = valid_profiles
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    monkeypatch.delenv("PLATE_PRINTER", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(config_mod, "detect_profiles_dir", lambda: None)

    checks = preflight_mod.collect_preflight_checks(all_profiles=True)
    profiles_checks = {c["detail"]["printer"]: c for c in checks if c["name"] == "profiles-dir"}
    assert profiles_checks["workshop"]["status"] == "ok"
    assert profiles_checks["studio"]["status"] == "error"


def test_collect_preflight_all_profiles_catches_per_profile_config_error(monkeypatch, tmp_path):
    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg_path, cfg = _write_multi_no_default(tmp_path)
    cfg["default_printer"] = "workshop"
    cfg["printers"]["studio"]["cert_fingerprint"] = 5
    cfg["printers"]["studio"]["profiles_dir"] = 5
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    monkeypatch.delenv("PLATE_PRINTER", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))

    checks = preflight_mod.collect_preflight_checks(all_profiles=True)
    studio_config_errors = [
        c
        for c in checks
        if c["name"] == "config" and c["status"] == "error" and (c.get("detail") or {}).get("printer") == "studio"
    ]
    assert len(studio_config_errors) == 1
    assert "must be a string" in studio_config_errors[0]["message"]
    profiles_checks = {c["detail"]["printer"]: c for c in checks if c["name"] == "profiles-dir"}
    assert profiles_checks["workshop"]["status"] == "ok"


def test_collect_preflight_all_profiles_top_level_non_string_profiles_dir_no_duplicate(monkeypatch, tmp_path):
    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    # 1. Inherited non-string top-level profiles_dir must emit ONLY the top-level error, not per-profile duplicates.
    cfg_path, cfg = _write_multi_no_default(tmp_path)
    valid_profiles = cfg["profiles_dir"]
    cfg["default_printer"] = "workshop"
    cfg["profiles_dir"] = 5
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    monkeypatch.delenv("PLATE_PRINTER", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(config_mod, "detect_profiles_dir", lambda: None)

    checks = preflight_mod.collect_preflight_checks(all_profiles=True)
    pdir_errors = [c for c in checks if c["name"] == "profiles-dir" and c["status"] == "error"]
    assert len(pdir_errors) == 1
    assert "detail" not in pdir_errors[0]
    assert not any(c["name"] == "config" and c["status"] == "error" and "profiles_dir" in c["message"] for c in checks)

    # 2. With one valid override and one per-profile non-string override, inherited profile still emits no duplicate,
    #    valid override passes, and per-profile non-string override reports its own tagged error.
    cfg["printers"]["studio"]["profiles_dir"] = valid_profiles
    cfg["printers"]["extra"] = {**cfg["printers"]["studio"], "profiles_dir": ["bad"]}
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    checks2 = preflight_mod.collect_preflight_checks(all_profiles=True)
    top_pdir = [c for c in checks2 if c["name"] == "profiles-dir" and "detail" not in c]
    by_printer = {c["detail"]["printer"]: c for c in checks2 if c["name"] == "profiles-dir" and "detail" in c}
    assert len(top_pdir) == 1 and top_pdir[0]["status"] == "error"
    assert "workshop" not in by_printer
    assert by_printer["studio"]["status"] == "ok"
    assert by_printer["extra"]["status"] == "error"
    assert "must be a string, not list" in by_printer["extra"]["message"]


def test_collect_preflight_all_profiles_branches_and_dual_nozzle(monkeypatch, tmp_path):
    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    # 1. default_printer mismatch, non-dict profile entry, mixed dual-nozzle + single-nozzle,
    #    explicit empty profiles_dir (both with and without detected profiles), and missing profiles_dir with hint.
    cfg_path, cfg = _write_multi_no_default(tmp_path)
    valid_profiles = cfg["profiles_dir"]
    cfg["default_printer"] = "ghost"
    cfg["printers"]["broken"] = "not-a-dict"
    cfg["printers"]["dual"] = {
        "printer_ip": "192.168.1.33",
        "serial": "SNDUAL003",
        "model": "H2D",
        "nozzle": "0.4",
        "access_code": "DUAL1234",
    }
    cfg["printers"]["unset_pdir"] = {**cfg["printers"]["studio"], "profiles_dir": ""}
    cfg["printers"]["missing_pdir"] = {**cfg["printers"]["studio"], "profiles_dir": str(tmp_path / "nope")}
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    monkeypatch.delenv("PLATE_PRINTER", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(config_mod, "detect_profiles_dir", lambda: valid_profiles)

    checks = preflight_mod.collect_preflight_checks(all_profiles=True)
    cfg_errors = [c for c in checks if c["name"] == "config" and c["status"] == "error"]
    assert any("does not match any profile" in c["message"] for c in cfg_errors)
    assert any((c.get("detail") or {}).get("printer") == "broken" and "JSON object" in c["message"] for c in cfg_errors)

    by_printer = {c["detail"]["printer"]: c for c in checks if c["name"] == "profiles-dir" and "detail" in c}
    assert by_printer["dual"]["status"] == "ok"
    assert "not required for H2D" in by_printer["dual"]["message"]
    assert by_printer["unset_pdir"]["status"] == "error"
    assert "Detected profiles at" in by_printer["unset_pdir"]["message"]
    assert by_printer["missing_pdir"]["status"] == "error"
    assert "Detected profiles at" in by_printer["missing_pdir"]["message"]

    # Repeat with detect_profiles_dir returning None to cover the install hint branch in per-profile empty pdir.
    monkeypatch.setattr(config_mod, "detect_profiles_dir", lambda: None)
    checks_no_detect = preflight_mod.collect_preflight_checks(all_profiles=True)
    unset_no_detect = [
        c
        for c in checks_no_detect
        if c["name"] == "profiles-dir" and (c.get("detail") or {}).get("printer") == "unset_pdir"
    ][0]
    assert "plate setup" in unset_no_detect["message"]

    # 2. all_profiles=False on unresolved multi-printer config emits profile_error
    cfg_unresolved_path, cfg_unresolved = _write_multi_no_default(tmp_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(cfg_unresolved_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_unresolved_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_unresolved_path))
    checks_single = preflight_mod.collect_preflight_checks(all_profiles=False)
    assert any(
        c["name"] == "config" and c["status"] == "error" and "default_printer" in c["message"] for c in checks_single
    )

    # 3. All profiles dual-nozzle -> orca-slicer and profiles-dir report "the configured dual-nozzle printer profiles"
    cfg_dual = {
        "default_printer": "h2d",
        "printers": {
            "h2d": {"printer_ip": "10.0.0.1", "serial": "SNH1", "model": "H2D", "access_code": "12345678"},
            "x2d": {"printer_ip": "10.0.0.2", "serial": "SNX1", "model": "X2D", "access_code": "12345678"},
        },
    }
    dual_path = tmp_path / "all_dual.json"
    dual_path.write_text(json.dumps(cfg_dual), encoding="utf-8")
    dual_path.chmod(0o600)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", str(dual_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(dual_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(dual_path))
    checks_dual = preflight_mod.collect_preflight_checks(all_profiles=True)
    orca_dual = [c for c in checks_dual if c["name"] == "orca-slicer"][0]
    pdir_dual = [c for c in checks_dual if c["name"] == "profiles-dir"][0]
    assert orca_dual["status"] == "ok" and "the configured dual-nozzle printer profiles" in orca_dual["message"]
    assert pdir_dual["status"] == "ok" and "the configured dual-nozzle printer profiles" in pdir_dual["message"]


# --- config list / use / remove error paths & multi-printer edge cases -------


def test_config_list_single_multi_and_error_edges(monkeypatch, tmp_path, capsys):
    # 1. Missing config -> EXIT_CONFIG_ERROR
    missing_cfg = tmp_path / "missing.json"
    exc_missing = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(missing_cfg))
    assert exc_missing is not None and exc_missing.code == EXIT_CONFIG_ERROR
    err_missing = read_json(capsys)
    assert err_missing["failed_step"] == "config"
    assert err_missing["action"] == "list"

    # 2. Corrupt config -> EXIT_CONFIG_ERROR
    bad_cfg = tmp_path / "bad.json"
    bad_cfg.write_text("{not valid json", encoding="utf-8")
    exc_bad = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(bad_cfg))
    assert exc_bad is not None and exc_bad.code == EXIT_CONFIG_ERROR
    err_bad = read_json(capsys)
    assert err_bad["failed_step"] == "config"
    assert err_bad["action"] == "list"

    # 3. Single-printer config with no access_code/access_code_file -> storage="none" + human mode
    flat_cfg = tmp_path / "flat.json"
    flat_cfg.write_text(json.dumps({"printer_ip": "10.0.0.5", "model": "P1S", "nozzle": "0.4"}), encoding="utf-8")
    exc_flat = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(flat_cfg))
    assert exc_flat is None
    flat_payload = read_json(capsys)
    assert flat_payload["printers"][0]["access_code_storage"] == "none"

    # 4. Multi-printer where printers is not a dict -> EXIT_CONFIG_ERROR
    bad_printers_cfg = tmp_path / "bad_printers.json"
    bad_printers_cfg.write_text(json.dumps({"printers": ["not-a-dict"]}), encoding="utf-8")
    exc_bp = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(bad_printers_cfg))
    assert exc_bp is not None and exc_bp.code == EXIT_CONFIG_ERROR
    assert read_json(capsys)["action"] == "list"

    # 5. Multi-printer with 1 valid profile (no default_printer) + 1 non-dict entry -> sole profile becomes default
    sole_cfg = tmp_path / "sole.json"
    sole_cfg.write_text(
        json.dumps({"printers": {"solo": {"printer_ip": "10.0.0.6", "model": "A1"}}}),
        encoding="utf-8",
    )
    exc_sole = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(sole_cfg))
    assert exc_sole is None
    assert read_json(capsys)["default_printer"] == "solo"

    sole_with_junk = tmp_path / "sole_junk.json"
    sole_with_junk.write_text(
        json.dumps({"printers": {"solo": {"printer_ip": "10.0.0.6"}, "junk": "not-dict"}}),
        encoding="utf-8",
    )
    exc_junk = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(sole_with_junk))
    assert exc_junk is None
    assert [p["name"] for p in read_json(capsys)["printers"]] == ["solo"]

    # 6. Human mode: empty printers -> "(none)"; populated multi-printer -> lists * default and non-default
    empty_cfg = tmp_path / "empty.json"
    empty_cfg.write_text(json.dumps({"printers": {}}), encoding="utf-8")
    info_msgs: list[str] = []
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: info_msgs.append(str(m))):
        assert run_main(monkeypatch, tmp_path, ["config", "list"], config_path=str(empty_cfg)) is None
    assert any("(none)" in m for m in info_msgs)

    cfg_path, cfg = _write_multi_no_default(tmp_path)
    cfg["default_printer"] = "workshop"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    info_msgs.clear()
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: info_msgs.append(str(m))):
        assert run_main(monkeypatch, tmp_path, ["config", "list"], config_path=str(cfg_path)) is None
    assert any("* workshop (default)" in m for m in info_msgs)
    assert any("  studio:" in m for m in info_msgs)


def test_config_use_and_remove_error_paths_and_human_output(monkeypatch, tmp_path, capsys):
    # 1. Missing/blank profile name -> EXIT_COMMAND_ERROR
    with pytest.raises(BambuError) as blank_err:
        config_cmd_mod._cmd_config_use(argparse.Namespace(action="use", name="   ", json=False))
    assert blank_err.value.exit_code == EXIT_COMMAND_ERROR

    # 2. Single-printer config -> use/remove fail with EXIT_CONFIG_ERROR
    flat_cfg = tmp_path / "flat.json"
    flat_cfg.write_text(json.dumps({"printer_ip": "10.0.0.5"}), encoding="utf-8")
    exc_flat_use = run_main(monkeypatch, tmp_path, ["config", "use", "workshop", "--json"], config_path=str(flat_cfg))
    assert exc_flat_use is not None and exc_flat_use.code == EXIT_CONFIG_ERROR
    assert "single-printer mode" in read_json(capsys)["error"]

    # 3. Unknown profile -> EXIT_CONFIG_ERROR
    cfg_path, cfg = _write_multi_no_default(tmp_path)
    exc_unknown = run_main(monkeypatch, tmp_path, ["config", "use", "ghost", "--json"], config_path=str(cfg_path))
    assert exc_unknown is not None and exc_unknown.code == EXIT_CONFIG_ERROR
    assert "Unknown printer profile 'ghost'" in read_json(capsys)["error"]

    # 4. Write OSError on `config use` and `config remove` -> EXIT_FILE_ERROR
    with patch.object(config_cmd_mod, "_secure_write_json", side_effect=OSError("disk full")):
        exc_use_io = run_main(monkeypatch, tmp_path, ["config", "use", "studio", "--json"], config_path=str(cfg_path))
    assert exc_use_io is not None and exc_use_io.code == EXIT_FILE_ERROR
    use_io_payload = read_json(capsys)
    assert use_io_payload["failed_step"] == "write"
    assert use_io_payload["action"] == "use"

    with patch.object(config_cmd_mod, "_secure_write_json", side_effect=OSError("read-only fs")):
        exc_rm_io = run_main(
            monkeypatch,
            tmp_path,
            ["config", "remove", "studio", "--confirm", "--json"],
            config_path=str(cfg_path),
        )
    assert exc_rm_io is not None and exc_rm_io.code == EXIT_FILE_ERROR
    rm_io_payload = read_json(capsys)
    assert rm_io_payload["failed_step"] == "write"
    assert rm_io_payload["action"] == "remove"

    # 5. Human-mode `config use` succeeds
    use_msgs: list[str] = []
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: use_msgs.append(str(m))):
        assert run_main(monkeypatch, tmp_path, ["config", "use", "studio"], config_path=str(cfg_path)) is None
    assert any("Default printer set to 'studio'" in m for m in use_msgs)

    # 6. Human-mode `config remove`:
    #    - 2 profiles with default='studio', remove 'studio' -> 'workshop' becomes default
    rm_msgs: list[str] = []
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: rm_msgs.append(str(m))):
        assert (
            run_main(monkeypatch, tmp_path, ["config", "remove", "studio", "--confirm"], config_path=str(cfg_path))
            is None
        )
    assert any("Default printer: workshop" in m for m in rm_msgs)

    #    - 3 profiles with NO default_printer, remove 1 -> "No default printer is set."
    three_cfg = tmp_path / "three.json"
    three_cfg.write_text(
        json.dumps(
            {
                "printers": {
                    "a": {"printer_ip": "1.1.1.1"},
                    "b": {"printer_ip": "1.1.1.2"},
                    "c": {"printer_ip": "1.1.1.3"},
                }
            }
        ),
        encoding="utf-8",
    )
    rm_msgs.clear()
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: rm_msgs.append(str(m))):
        assert (
            run_main(monkeypatch, tmp_path, ["config", "remove", "a", "--confirm"], config_path=str(three_cfg)) is None
        )
    assert any("No default printer is set." in m for m in rm_msgs)

    #    - 3 profiles where default='a', remove 'a' -> "Default printer cleared"
    three_def_cfg = tmp_path / "three_def.json"
    three_def_cfg.write_text(
        json.dumps(
            {
                "default_printer": "a",
                "printers": {
                    "a": {"printer_ip": "1.1.1.1"},
                    "b": {"printer_ip": "1.1.1.2"},
                    "c": {"printer_ip": "1.1.1.3"},
                },
            }
        ),
        encoding="utf-8",
    )
    rm_msgs.clear()
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: rm_msgs.append(str(m))):
        assert (
            run_main(monkeypatch, tmp_path, ["config", "remove", "a", "--confirm"], config_path=str(three_def_cfg))
            is None
        )
    assert any("Default printer cleared" in m for m in rm_msgs)


def test_config_remove_with_no_default_promotes_sole_remaining_profile(monkeypatch, tmp_path, capsys):
    # JSON mode: 2 profiles with no default_printer; removing one promotes the sole remaining profile
    cfg_path, _ = _write_multi_no_default(tmp_path)
    exc = run_main(
        monkeypatch, tmp_path, ["config", "remove", "studio", "--confirm", "--json"], config_path=str(cfg_path)
    )
    assert exc is None
    payload = read_json(capsys)
    assert payload["removed"] == "studio"
    assert payload["default_printer"] == "workshop"
    assert payload["remaining_printers"] == ["workshop"]
    on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert on_disk["default_printer"] == "workshop"

    # Human mode: 2 profiles with no default_printer; removing one promotes and reports the sole remaining profile
    cfg_path2, cfg2 = _write_multi_no_default(tmp_path)
    cfg2_path = tmp_path / "two_no_default_human.json"
    cfg2_path.write_text(json.dumps(cfg2, indent=2), encoding="utf-8")
    rm_msgs: list[str] = []
    with patch.object(config_cmd_mod.logger, "info", side_effect=lambda m, *a, **k: rm_msgs.append(str(m))):
        assert (
            run_main(monkeypatch, tmp_path, ["config", "remove", "studio", "--confirm"], config_path=str(cfg2_path))
            is None
        )
    assert any("Default printer: workshop" in m for m in rm_msgs)
    assert json.loads(cfg2_path.read_text(encoding="utf-8"))["default_printer"] == "workshop"


def test_config_list_null_model_and_single_non_dict_entry(monkeypatch, tmp_path, capsys):
    # 1. "model": null in multi-printer and flat single-printer configs must produce None (never "None")
    null_model_cfg = tmp_path / "null_model.json"
    null_model_cfg.write_text(
        json.dumps(
            {
                "default_printer": "alpha",
                "printers": {
                    "alpha": {"printer_ip": "10.0.0.1", "model": None, "nozzle": None},
                    "beta": {"printer_ip": "10.0.0.2", "model": "   ", "printer_model": "A1"},
                },
            }
        ),
        encoding="utf-8",
    )
    exc = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(null_model_cfg))
    assert exc is None
    payload = read_json(capsys)
    by_name = {p["name"]: p for p in payload["printers"]}
    assert by_name["alpha"].get("model") is None
    assert by_name["alpha"]["nozzle"] == "0.4"
    assert by_name["beta"]["model"] == "A1"

    flat_null_cfg = tmp_path / "flat_null.json"
    flat_null_cfg.write_text(
        json.dumps({"printer_ip": "10.0.0.3", "model": None, "nozzle": None}),
        encoding="utf-8",
    )
    exc_flat = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(flat_null_cfg))
    assert exc_flat is None
    flat_payload = read_json(capsys)
    assert flat_payload["printers"][0].get("model") is None
    assert flat_payload["printers"][0]["nozzle"] == "0.4"

    # 2. Single non-dict entry in printers must not infer default_printer
    bad_only_cfg = tmp_path / "bad_only.json"
    bad_only_cfg.write_text(json.dumps({"printers": {"only": "bad"}}), encoding="utf-8")
    exc_bad = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(bad_only_cfg))
    assert exc_bad is None
    bad_payload = read_json(capsys)
    assert bad_payload.get("default_printer") is None
    assert bad_payload["printers"] == []

    # 3. default_printer pointing at a non-dict entry must also not be reported as default_printer
    bad_def_cfg = tmp_path / "bad_def.json"
    bad_def_cfg.write_text(
        json.dumps({"default_printer": "only", "printers": {"only": "bad"}}),
        encoding="utf-8",
    )
    exc_bad_def = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(bad_def_cfg))
    assert exc_bad_def is None
    bad_def_payload = read_json(capsys)
    assert bad_def_payload.get("default_printer") is None
    assert bad_def_payload["printers"] == []
