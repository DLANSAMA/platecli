"""Audit round 4: timeout ceiling, wrongly typed config values, unreadable config files, mDNS names."""

from __future__ import annotations

import argparse
import io
from unittest.mock import patch

import pytest

from bambu_cli import config
from bambu_cli.cliparse import positive_seconds
from bambu_cli.constants import EXIT_CONFIG_ERROR, MAX_TIMEOUT_SECONDS
from bambu_cli.context import Settings
from bambu_cli.errors import BambuError, ConfigError
from bambu_cli.setup_cmd import collect_preflight_checks
from bambu_cli.tlspin import normalize_fingerprint
from tests.bambu_test_base import config_ctx, settings_ctx

GOOD_PIN = "aa" * 32


# --- C1 ----------------------------------------------------------------------------------


def test_max_timeout_constant():
    assert MAX_TIMEOUT_SECONDS == 86400


@pytest.mark.parametrize("value", [1e10, 86401, "86401"])
def test_config_timeout_over_limit_rejected(value):
    problem = config.config_timeout_problem(value)
    assert problem and "86400" in problem


def test_config_timeout_at_limit_ok():
    assert config.config_timeout_problem(86400) is None


@pytest.mark.parametrize("value", ["1e10", "86401"])
def test_positive_seconds_over_limit_rejected(value):
    with pytest.raises(argparse.ArgumentTypeError, match="86400"):
        positive_seconds(value)


def test_positive_seconds_at_limit_ok():
    assert positive_seconds("86400") == 86400.0


# --- C3 ----------------------------------------------------------------------------------


def _preflight(cfg):
    with (
        patch("bambu_cli.setup_cmd.preflight.load_config", return_value=cfg),
        patch("bambu_cli.setup_cmd.preflight._config_path", return_value="/tmp/config.json"),
        patch("bambu_cli.setup_cmd.preflight._display_path", side_effect=lambda p: p),
        patch("bambu_cli.slicer.cmd._slicer_executable_problem", return_value=None),
        patch("os.path.isdir", return_value=True),
        patch("os.path.exists", return_value=True),
        patch("shutil.which", return_value=None),
    ):
        return collect_preflight_checks()


def _check(checks, name):
    return [c for c in checks if c["name"] == name]


BASE = {"printer_ip": "10.1.2.3", "serial": "S1", "access_code": "12345678"}


@pytest.mark.parametrize("value", ["yes", "true", "1", "on"])
def test_preflight_insecure_tls_truthy_string_says_disabled(value):
    assert Settings.from_config({"insecure_tls": value}).insecure_tls is True
    (tls,) = _check(_preflight({**BASE, "insecure_tls": value}), "insecure-tls")
    assert "DISABLED" in tls["message"]
    assert "stays ENABLED" not in tls["message"]


def test_preflight_insecure_tls_unreadable_says_enabled():
    (tls,) = _check(_preflight({**BASE, "insecure_tls": 7}), "insecure-tls")
    assert "stays ENABLED" in tls["message"]


# --- C4 ----------------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, ["x"], 12345678, True])
def test_non_string_inline_access_code_is_a_config_error(value):
    with config_ctx({"access_code": value}), pytest.raises(BambuError) as exc:
        config.load_access_code()
    assert exc.value.exit_code == EXIT_CONFIG_ERROR


@pytest.mark.parametrize("value", [None, 5, ["a"]])
def test_non_string_access_code_file_is_treated_as_unset(value):
    with config_ctx({"access_code_file": value}), pytest.raises(BambuError) as exc:
        config.load_access_code()
    assert exc.value.exit_code == EXIT_CONFIG_ERROR


def test_null_access_code_file_falls_back_to_inline():
    with config_ctx({"access_code_file": None, "access_code": "REALCODE1"}):
        assert config.load_access_code() == "REALCODE1"


@pytest.mark.parametrize("value", [5, True, ["aa"], {"a": 1}])
def test_non_string_pin_is_a_config_error(value):
    with pytest.raises(BambuError) as exc:
        normalize_fingerprint(value)
    assert exc.value.exit_code == EXIT_CONFIG_ERROR


def test_expected_fingerprint_non_string_is_a_config_error():
    with (
        patch("bambu_cli.context.current_config", return_value={"cert_fingerprint": 5}),
        pytest.raises(BambuError) as exc,
    ):
        config._expected_fingerprint()
    assert exc.value.exit_code == EXIT_CONFIG_ERROR


def test_normalize_fingerprint_still_accepts_none_and_strings():
    assert normalize_fingerprint(None) is None
    assert normalize_fingerprint("AA:BB") == "aabb"


@pytest.mark.parametrize("pin", [5, ["a"], "", "   "])
def test_validate_reports_bad_pin(pin):
    checks = _preflight({**BASE, "cert_fingerprint": pin})
    (pin_check,) = _check(checks, "cert-fingerprint")
    assert pin_check["status"] == "error"


def test_validate_good_pin_is_ok():
    (pin_check,) = _check(_preflight({**BASE, "cert_fingerprint": GOOD_PIN}), "cert-fingerprint")
    assert pin_check["status"] == "ok"


def test_int_camera_port_is_accepted():
    settings = Settings.from_config({"camera_port": 1985})
    assert settings.camera_port.split(":")[-2] == "1985"
    assert "1985" in settings.camera_stream_url


@pytest.mark.parametrize("value", [0, 70000, -1, True, ["x"], 1.5])
def test_bad_camera_port_does_not_drop_the_config(value):
    settings = Settings.from_config({"camera_port": value, "printer_ip": "10.0.0.5"})
    assert settings.printer_ip == "10.0.0.5"
    (check,) = _check(_preflight({**BASE, "camera_port": value}), "camera-port")
    assert check["status"] == "error"


def test_preflight_does_not_blame_json_for_int_port():
    checks = _preflight({**BASE, "camera_port": 1985})
    assert [c for c in checks if c["name"] == "camera-port"][0]["status"] == "ok"


@pytest.mark.parametrize("value", [["a"], 5, None, True])
def test_non_string_printer_ip(value):
    settings = Settings.from_config({"printer_ip": value})
    assert isinstance(settings.printer_ip, str)
    (check,) = _check(_preflight({**BASE, "printer_ip": value}), "printer-ip")
    assert check["status"] == "error"


def test_preflight_non_string_access_fields_do_not_crash():
    checks = _preflight({**BASE, "access_code": None, "access_code_file": ["x"]})
    assert _check(checks, "access-code")[0]["status"] == "error"
    checks = _preflight({**BASE, "access_code": ["x"]})
    assert _check(checks, "access-code")[0]["status"] == "error"


# --- C5 ----------------------------------------------------------------------------------


def _cfg_file(tmp_path, data: bytes):
    path = tmp_path / "config.json"
    path.write_bytes(data)
    return str(path)


@pytest.mark.parametrize("data", [b"\xff\xfe", b"[]", b"3", b'"x"'])
def test_read_config_json_rejects_bad_files_as_valueerror(tmp_path, data):
    with pytest.raises(ValueError):
        config.read_config_json(_cfg_file(tmp_path, data))


@pytest.mark.parametrize("data", [b"\xff\xfe", b"[]"])
def test_config_show_reports_config_error(tmp_path, data):
    from bambu_cli.setup_cmd.config_cmd import _cmd_config_show

    path = _cfg_file(tmp_path, data)
    args = argparse.Namespace(cmd="config", action="show", json=False)
    with (
        patch("bambu_cli.setup_cmd.config_cmd._config_path", return_value=path),
        patch("bambu_cli.setup_cmd.config_cmd.logger"),
        patch("sys.stdout", new_callable=io.StringIO) as out,
        pytest.raises(BambuError) as exc,
    ):
        _cmd_config_show(args)
    assert exc.value.exit_code == EXIT_CONFIG_ERROR
    assert '"config"' not in out.getvalue()


@pytest.mark.parametrize("data", [b"\xff\xfe", b"[]"])
def test_migrate_reports_config_error(tmp_path, data):
    from bambu_cli.setup_cmd.migrate import _cmd_migrate_access_code

    path = _cfg_file(tmp_path, data)
    args = argparse.Namespace(json=False, access_code_file=None)
    with (
        patch("bambu_cli.setup_cmd.migrate._config_path", return_value=path),
        patch("bambu_cli.setup_cmd.migrate.logger"),
        pytest.raises(BambuError) as exc,
    ):
        _cmd_migrate_access_code(args)
    assert exc.value.exit_code == EXIT_CONFIG_ERROR


# --- C6 ----------------------------------------------------------------------------------


def test_discovery_log_lines_strip_control_chars(tmp_path, monkeypatch):
    import builtins
    import sys
    from unittest.mock import MagicMock

    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import wizard as wizard_mod
    from tests.test_wizard_guided import create_mock_zeroconf, mock_service_browser

    cfg = tmp_path / "config.json"
    answers = iter(["0", "87654321", "", "", ""])

    def fake_prompt(msg, args=None, default=None):
        return next(answers, default or "")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = argparse.Namespace(
        json=False,
        migrate_access_code=False,
        scan_timeout=0.01,
        printer_ip=None,
        serial=None,
        access_code=None,
        access_code_file=None,
        access_code_env=None,
        model=None,
        nozzle=None,
        orca_slicer=None,
        profiles_dir=None,
        cert_fingerprint=None,
        insecure_tls=False,
        config=str(cfg),
    )
    services = [
        ("BBLP-P1P-01P00A123._bblp\nERROR: spoofed\x1b[2J._tcp.local.", "10.0.0.50"),
        ("BBLP-A1-03000A111._bblp._tcp.local.", "10.0.0.70"),
    ]
    log = MagicMock()
    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name == "zeroconf":
            zc = MagicMock()
            zc.Zeroconf = create_mock_zeroconf(services)
            zc.ServiceBrowser = mock_service_browser(services)
            return zc
        return real_import(name, *a, **k)

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "logger", log),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
        patch("builtins.__import__", side_effect=guarded),
    ):
        wizard_mod._cmd_setup(args)

    logged = [str(c.args[0]) for c in log.method_calls if c.args]
    joined = "\n".join(logged)
    assert "spoofed" in joined  # the name is still shown, just defanged
    assert "\x1b" not in joined
    assert not any("\nERROR: spoofed" in line for line in logged)


@pytest.mark.parametrize("field", ["orca_slicer", "profiles_dir", "cert_fingerprint"])
@pytest.mark.parametrize("bad_value", [5, True, ["x"], {"a": 1}])
def test_settings_from_config_rejects_non_string_slicer_paths(field, bad_value):
    with pytest.raises(BambuError) as exc:
        Settings.from_config({field: bad_value})
    assert exc.value.exit_code == EXIT_CONFIG_ERROR
    assert field in str(exc.value)


def test_preflight_flat_config_non_string_slicer_paths_emit_config_error_without_coercing(tmp_path, monkeypatch):
    import json

    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "printer_ip": "10.1.2.3",
                "serial": "S1",
                "access_code": "12345678",
                "orca_slicer": 5,
                "profiles_dir": 5,
            }
        ),
        encoding="utf-8",
    )
    cfg_path.chmod(0o600)
    monkeypatch.setattr(config, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(config, "detect_orca_slicer", lambda: None)
    monkeypatch.setattr(config, "detect_profiles_dir", lambda: None)

    checks = collect_preflight_checks()
    config_errors = [c for c in checks if c["name"] == "config" and c["status"] == "error"]
    assert len(config_errors) == 1
    assert "must be a string" in config_errors[0]["message"]

    (orca_check,) = _check(checks, "orca-slicer")
    assert orca_check["status"] == "error"
    assert "must be a string" in orca_check["message"]
    assert "not found at 5" not in orca_check["message"]

    (profiles_check,) = _check(checks, "profiles-dir")
    assert profiles_check["status"] == "error"
    assert "must be a string" in profiles_check["message"]
    assert "not found at 5" not in profiles_check["message"]


def test_simulation_slicer_paths_falls_back_on_non_string_values(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text('{"orca_slicer": 5, "profiles_dir": ["bad"]}', encoding="utf-8")
    with (
        patch.object(config, "CONFIG_PATH", str(cfg)),
        patch.object(config, "detect_orca_slicer", return_value="/sim/orca"),
        patch.object(config, "detect_profiles_dir", return_value="/sim/profiles"),
    ):
        paths = config.simulation_slicer_paths()
    assert paths == {"orca_slicer": "/sim/orca", "profiles_dir": "/sim/profiles"}


# --- Preflight edge cases (empty JSON, bad serial, non-UTF8, NUL bytes, path norm, CLI) ---


def test_preflight_valid_empty_json_config_is_not_reported_as_unreadable(tmp_path, monkeypatch):
    from bambu_cli.setup_cmd import common as common_mod
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    cfg_path.chmod(0o600)
    monkeypatch.setattr(config, "CONFIG_PATH", str(cfg_path))
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(config, "detect_orca_slicer", lambda: None)
    monkeypatch.setattr(config, "detect_profiles_dir", lambda: None)

    checks = collect_preflight_checks()
    (cfg_check,) = _check(checks, "config")
    assert cfg_check["status"] == "ok"
    assert "could not be read as JSON" not in cfg_check["message"]
    assert _check(checks, "printer-ip")[0]["status"] == "error"
    assert _check(checks, "serial")[0]["status"] == "error"
    assert _check(checks, "access-code")[0]["status"] == "error"


def test_preflight_existing_file_when_load_config_returns_none_reports_unreadable_json(tmp_path, monkeypatch):
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(preflight_mod, "_config_path", lambda: str(cfg_path))
    monkeypatch.setattr(preflight_mod, "load_config", lambda **_k: None)
    monkeypatch.setattr(config, "detect_orca_slicer", lambda: None)
    monkeypatch.setattr(config, "detect_profiles_dir", lambda: None)

    checks = collect_preflight_checks()
    (cfg_check,) = _check(checks, "config")
    assert cfg_check["status"] == "error"
    assert "could not be read as JSON" in cfg_check["message"]


def test_preflight_non_utf8_access_code_file_reports_access_code_error(tmp_path, monkeypatch):
    from bambu_cli.setup_cmd import preflight as preflight_mod

    code_path = tmp_path / "access_code"
    code_path.write_bytes(b"\xff\xfe\x00\x80")
    cfg = {"printer_ip": "10.1.2.3", "serial": "S1", "access_code_file": str(code_path)}
    with (
        patch.object(preflight_mod, "load_config", return_value=cfg),
        patch.object(preflight_mod, "_config_path", return_value=str(tmp_path / "config.json")),
        patch("bambu_cli.config.detect_orca_slicer", return_value=None),
        patch("bambu_cli.config.detect_profiles_dir", return_value=None),
        patch("shutil.which", return_value=None),
    ):
        checks = collect_preflight_checks()
    (ac_check,) = _check(checks, "access-code")
    assert ac_check["status"] == "error"
    assert "could not be read" in ac_check["message"]


@pytest.mark.parametrize("bad_serial", [123, True, False, ["SN1"], {"serial": "SN1"}])
def test_preflight_non_string_serial_reports_error(bad_serial):
    (serial_check,) = _check(_preflight({**BASE, "serial": bad_serial}), "serial")
    assert serial_check["status"] == "error"
    assert "must be a string" in serial_check["message"]


def test_preflight_inline_placeholder_access_code_and_null_slicer_paths(tmp_path, monkeypatch):
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg = {
        "printer_ip": "10.1.2.3",
        "serial": "S1",
        "access_code": "YOUR_ACCESS_CODE",
        "orca_slicer": None,
        "profiles_dir": None,
    }
    with (
        settings_ctx(orca_slicer="", profiles_dir=""),
        patch.object(preflight_mod, "load_config", return_value=cfg),
        patch.object(preflight_mod, "_config_path", return_value=str(tmp_path / "config.json")),
        patch("bambu_cli.config.detect_orca_slicer", return_value=None),
        patch("bambu_cli.config.detect_profiles_dir", return_value="/detected/BBL"),
        patch("shutil.which", return_value="/usr/bin/gmsh"),
    ):
        checks = collect_preflight_checks()
    assert _check(checks, "access-code")[0]["status"] == "error"
    assert "not configured" in _check(checks, "orca-slicer")[0]["message"]
    profiles_msg = _check(checks, "profiles-dir")[0]["message"]
    assert "not configured" in profiles_msg
    assert "Detected profiles at" in profiles_msg
    assert _check(checks, "gmsh")[0]["status"] == "ok"


def test_preflight_normalized_path_comparison_avoids_self_suggestion(tmp_path, monkeypatch):
    import os

    from bambu_cli.setup_cmd import preflight as preflight_mod

    # Simulate Windows case-insensitive paths via normcase=str.lower while still matching POSIX abspath.
    monkeypatch.setattr(os.path, "normcase", str.lower)
    detected_orca = "/Opt/OrcaSlicer/orca-slicer"
    configured_orca = "/opt/orcaslicer/./orca-slicer"
    detected_profiles = "/Opt/OrcaSlicer/resources/profiles/BBL"
    configured_profiles = "/opt/orcaslicer/resources/profiles/../profiles/BBL/"

    cfg = {
        "printer_ip": "10.1.2.3",
        "serial": "S1",
        "access_code": "12345678",
        "orca_slicer": configured_orca,
        "profiles_dir": configured_profiles,
    }
    with (
        patch.object(preflight_mod, "load_config", return_value=cfg),
        patch.object(preflight_mod, "_config_path", return_value=str(tmp_path / "config.json")),
        patch.object(preflight_mod, "_display_path", side_effect=lambda p: p),
        patch(
            "bambu_cli.slicer.profiles._slicer_executable_problem",
            return_value=f"OrcaSlicer not found at {configured_orca}",
        ),
        patch("bambu_cli.config.detect_orca_slicer", return_value=detected_orca),
        patch("bambu_cli.config.detect_profiles_dir", return_value=detected_profiles),
        patch("os.path.isdir", return_value=False),
        patch("shutil.which", return_value=None),
    ):
        checks = collect_preflight_checks()

    assert "Detected an OrcaSlicer at" not in _check(checks, "orca-slicer")[0]["message"]
    assert "Detected profiles at" not in _check(checks, "profiles-dir")[0]["message"]

    # Also cover _profiles_dir_check's _other_install_hint normalization when machine/ is missing.
    with (
        patch("bambu_cli.slicer.packed_profiles.resolve_profiles_dir", return_value=configured_profiles),
        patch("bambu_cli.slicer.packed_profiles.packed_cache_path", return_value=None),
        patch("bambu_cli.config.detect_profiles_dir", return_value=detected_profiles),
        patch("os.path.isdir", return_value=False),
    ):
        res = preflight_mod._profiles_dir_check(configured_profiles, "P1P", "0.4")
    assert res["status"] == "error"
    assert "Detected profiles at" not in res["message"]


def test_preflight_nul_byte_paths_do_not_crash(tmp_path):
    from bambu_cli.setup_cmd import preflight as preflight_mod

    cfg = {
        "printer_ip": "10.1.2.3",
        "serial": "S1",
        "access_code_file": "/tmp/bad\x00code",
        "orca_slicer": "/tmp/bad\x00orca",
        "profiles_dir": "/tmp/bad\x00profiles",
    }
    with (
        patch.object(preflight_mod, "load_config", return_value=cfg),
        patch.object(preflight_mod, "_config_path", return_value=str(tmp_path / "config.json")),
        patch("bambu_cli.config.detect_orca_slicer", return_value=None),
        patch("bambu_cli.config.detect_profiles_dir", return_value=None),
        patch("shutil.which", return_value=None),
    ):
        checks = collect_preflight_checks()

    assert _check(checks, "access-code")[0]["status"] == "error"
    assert _check(checks, "orca-slicer")[0]["status"] == "error"
    assert _check(checks, "profiles-dir")[0]["status"] == "error"
    assert preflight_mod._file_permission_check("/tmp/bad\x00cfg", "config-permissions") is None
    assert preflight_mod._safe_isfile("/tmp/bad\x00file") is False


def test_preflight_missing_deps_explicit_printer_and_empty_printers(tmp_path, monkeypatch):
    from bambu_cli.protocols import mqtt as mqtt_protocol
    from bambu_cli.setup_cmd import preflight as preflight_mod

    # 1. printer_name != None re-raises BambuError from load_config
    with (
        patch.object(
            preflight_mod, "load_config", side_effect=BambuError("no such printer", exit_code=EXIT_CONFIG_ERROR)
        ),
        pytest.raises(BambuError, match="no such printer"),
    ):
        collect_preflight_checks(printer_name="ghost")

    # 2. Missing paho-mqtt, missing zeroconf, and empty printers dict
    prev_mqtt = mqtt_protocol.mqtt
    mqtt_protocol.mqtt = None
    try:
        with (
            patch.object(preflight_mod, "_module_available", return_value=False),
            patch.object(preflight_mod, "load_config", return_value={"printers": {}}),
            patch.object(preflight_mod, "_config_path", return_value=str(tmp_path / "config.json")),
            patch("bambu_cli.config.detect_orca_slicer", return_value=None),
            patch("bambu_cli.config.detect_profiles_dir", return_value=None),
            patch("shutil.which", return_value=None),
        ):
            checks = collect_preflight_checks()
    finally:
        mqtt_protocol.mqtt = prev_mqtt

    assert _check(checks, "paho-mqtt")[0]["status"] == "error"
    assert _check(checks, "zeroconf")[0]["status"] == "warning"
    assert _check(checks, "config")[1]["status"] == "error"
    assert "non-empty object" in _check(checks, "config")[1]["message"]


def test_cmd_preflight_human_ok_strict_warning_and_printer_flag(capsys):
    from bambu_cli.setup_cmd import preflight as preflight_mod

    logs: list[str] = []
    # 1. --printer flag + all checks ok in human mode
    ok_checks = [{"status": "ok", "name": "python", "message": "Python ok."}]
    args_ok = argparse.Namespace(json=False, strict=False, printer="workshop")
    with (
        patch.object(preflight_mod, "collect_preflight_checks", return_value=ok_checks) as mock_collect,
        patch.object(preflight_mod.logger, "info", side_effect=lambda m, *a, **k: logs.append(str(m))),
    ):
        preflight_mod._cmd_preflight(args_ok)
    mock_collect.assert_called_once_with(printer_name="workshop")
    assert any("Preflight passed." in m for m in logs)

    # 2. --strict with warnings only -> status="warning" & strict failure message
    warn_checks = [{"status": "warning", "name": "gmsh", "message": "gmsh missing"}]
    err_logs: list[str] = []
    args_strict = argparse.Namespace(json=False, strict=True, printer=None)
    with (
        patch.object(preflight_mod, "collect_preflight_checks", return_value=warn_checks),
        patch.object(preflight_mod.logger, "info"),
        patch.object(preflight_mod.logger, "error", side_effect=lambda m, *a, **k: err_logs.append(str(m))),
        pytest.raises(BambuError) as exc,
    ):
        preflight_mod._cmd_preflight(args_strict)
    assert exc.value.exit_code == EXIT_CONFIG_ERROR
    assert any("strict mode: 1 warning" in m for m in err_logs)

    # 3. --strict --json with warnings only -> JSON status == "warning"
    args_strict_json = argparse.Namespace(json=True, strict=True, printer=None)
    with (
        patch.object(preflight_mod, "collect_preflight_checks", return_value=warn_checks),
        pytest.raises(BambuError) as exc_json,
    ):
        preflight_mod._cmd_preflight(args_strict_json)
    assert exc_json.value.exit_code == EXIT_CONFIG_ERROR
    import json

    assert json.loads(capsys.readouterr().out)["status"] == "warning"


# --- Wave 17: config.py fixes and uncovered edge cases ---


def test_apply_config_empty_with_explicit_printer_aborts_and_blank_returns_none():
    from bambu_cli import context as context_mod

    with config_ctx({"printer_ip": "10.0.0.1", "serial": "SN_STALE"}):
        before = context_mod.get_current()
        assert config.apply_config({}) is None
        assert config.apply_config({}, printer_name="   ") is None
        assert context_mod.get_current() is before

        with pytest.raises(BambuError) as exc:
            config.apply_config({}, printer_name="nonexistent")
        assert exc.value.exit_code == EXIT_CONFIG_ERROR
        assert exc.value.failed_step == "config"
        assert "Unknown printer profile" in str(exc.value)
        assert context_mod.get_current() is before


def test_has_unresolved_multi_printer_counts_corrupt_sibling_entries():
    corrupt_multi = {"printers": {"a": {"printer_ip": "10.0.0.1"}, "b": "corrupt"}}
    assert config.has_unresolved_multi_printer(corrupt_multi) is True
    with pytest.raises(BambuError) as exc:
        config.resolve_printer_config(corrupt_multi)
    assert exc.value.exit_code == EXIT_CONFIG_ERROR
    assert "Multiple printer profiles are configured" in str(exc.value)

    with_default = {"default_printer": "a", "printers": {"a": {"printer_ip": "10.0.0.1"}, "b": "corrupt"}}
    assert config.has_unresolved_multi_printer(with_default) is False
    assert config.has_unresolved_multi_printer({"printers": ["not-a-dict"]}) is False
    assert config.has_unresolved_multi_printer({"printers": {"solo": {"printer_ip": "10.0.0.1"}}}) is False


def test_config_edge_cases_non_dict_empty_printers_and_bad_cert_fingerprint():
    assert config.config_has_inline_secret(None) is False
    assert config.config_has_inline_secret(["bad"]) is False
    assert config.resolve_printer_config(None) == ({}, None)
    assert config.resolve_printer_config("not-a-dict") == ({}, None)

    with pytest.raises(BambuError) as non_dict_printers:
        config.resolve_printer_config({"printers": ["bad"]})
    assert non_dict_printers.value.exit_code == EXIT_CONFIG_ERROR
    assert "must be a JSON object" in str(non_dict_printers.value)

    with pytest.raises(BambuError) as empty_explicit:
        config.resolve_printer_config({"printers": {}}, printer_name="ghost")
    assert empty_explicit.value.exit_code == EXIT_CONFIG_ERROR
    assert "Unknown printer profile 'ghost'" in str(empty_explicit.value)

    with pytest.raises(BambuError) as empty_none:
        config.resolve_printer_config({"printers": {}})
    assert empty_none.value.exit_code == EXIT_CONFIG_ERROR
    assert "No printer profiles configured" in str(empty_none.value)

    with pytest.raises(BambuError) as bad_entry:
        config.resolve_printer_config({"printers": {"broken": "not-a-dict"}})
    assert bad_entry.value.exit_code == EXIT_CONFIG_ERROR
    assert "profile entry must be a JSON object" in str(bad_entry.value)

    with config_ctx({}), pytest.raises(ConfigError) as bad_fp:
        config.apply_config({"cert_fingerprint": 12345})
    assert bad_fp.value.exit_code == EXIT_CONFIG_ERROR
    assert "cert_fingerprint" in str(bad_fp.value)
