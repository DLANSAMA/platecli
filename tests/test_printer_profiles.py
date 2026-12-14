"""Tests for named printer profiles in config.json."""

from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import sys
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli import cli as cli_mod
from bambu_cli import config as config_mod
from bambu_cli import context as context_mod
from bambu_cli.commands import doctor as doctor_mod
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR
from bambu_cli.errors import BambuError
from bambu_cli.interactive.core import WizardState
from bambu_cli.interactive.session import GoDeps, _step_printer
from bambu_cli.setup_cmd import common as common_mod
from bambu_cli.setup_cmd import config_cmd as config_cmd_mod
from bambu_cli.setup_cmd import migrate as migrate_mod
from bambu_cli.setup_cmd import wizard as wizard_mod
from tests.json_contract_base import read_json, run_main

_AT = "@"


def _make_fake_orca(tmp_path):
    orca = tmp_path / "orca-slicer"
    orca.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    orca.chmod(0o755)
    profiles = tmp_path / "profiles"
    machine = profiles / "machine"
    machine.mkdir(parents=True, exist_ok=True)
    (profiles / "process").mkdir(parents=True, exist_ok=True)
    (profiles / "filament").mkdir(parents=True, exist_ok=True)
    for model_name in ("Bambu Lab P1S", "Bambu Lab X1 Carbon", "Bambu Lab P1P"):
        (machine / f"{model_name} 0.4 nozzle.json").write_text("{}", encoding="utf-8")
    return str(orca), str(profiles)


def _write_multi_config(tmp_path, *, include_inline=False):
    orca, profiles = _make_fake_orca(tmp_path)
    code_alpha = tmp_path / "access_code_alpha"
    code_beta = tmp_path / "access_code_beta"
    if not include_inline:
        code_alpha.write_text("ALPHA1234\n", encoding="utf-8")
        code_beta.write_text("BETA5678\n", encoding="utf-8")
        if sys.platform != "win32":
            code_alpha.chmod(0o600)
            code_beta.chmod(0o600)

    alpha = {
        "printer_ip": "192.168.1.10",
        "serial": "SNALPHA001",
        "username": "bblp",
        "model": "P1S",
        "nozzle": "0.4",
    }
    beta = {
        "printer_ip": "192.168.1.20",
        "serial": "SNBETA002",
        "username": "bblp",
        "model": "X1C",
        "nozzle": "0.4",
    }
    if include_inline:
        alpha["access_code"] = "ALPHA1234"
        beta["access_code"] = "BETA5678"
    else:
        alpha["access_code_file"] = str(code_alpha)
        beta["access_code_file"] = str(code_beta)

    cfg = {
        "default_printer": "alpha",
        "orca_slicer": orca,
        "profiles_dir": profiles,
        "network_timeout": 12,
        "printers": {
            "alpha": alpha,
            "beta": beta,
        },
    }
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if sys.platform != "win32":
        cfg_path.chmod(0o600)
    return cfg_path, cfg


class TestTargetResolution:
    def test_flat_config_backward_compat(self, tmp_path):
        cfg = {
            "printer_ip": "192.168.1.50",
            "serial": "SNFLAT001",
            "access_code": "FLATCODE1",
            "model": "P1S",
            "nozzle": "0.4",
        }
        effective, name = config_mod.resolve_printer_config(cfg)
        assert name is None
        assert effective["printer_ip"] == "192.168.1.50"
        assert effective["serial"] == "SNFLAT001"

    def test_flat_config_rejects_unknown_explicit_printer(self):
        cfg = {"printer_ip": "192.168.1.50", "serial": "SNFLAT001"}
        with pytest.raises(BambuError) as exc_info:
            config_mod.resolve_printer_config(cfg, printer_name="studio")
        assert exc_info.value.exit_code == EXIT_CONFIG_ERROR
        assert "studio" in str(exc_info.value)

    def test_precedence_flag_env_default_sole(self, tmp_path, monkeypatch):
        cfg_path, cfg = _write_multi_config(tmp_path)

        # 1. default_printer when no flag or env
        monkeypatch.delenv("PLATE_PRINTER", raising=False)
        eff, active = config_mod.resolve_printer_config(cfg)
        assert active == "alpha"
        assert eff["printer_ip"] == "192.168.1.10"
        assert eff["network_timeout"] == 12

        # 2. PLATE_PRINTER env overrides default_printer
        monkeypatch.setenv("PLATE_PRINTER", "beta")
        requested = config_mod.resolve_requested_printer(argparse.Namespace())
        assert requested == "beta"
        eff, active = config_mod.resolve_printer_config(cfg, printer_name=requested)
        assert active == "beta"
        assert eff["printer_ip"] == "192.168.1.20"

        # 3. --printer flag overrides PLATE_PRINTER
        requested = config_mod.resolve_requested_printer(argparse.Namespace(printer="alpha"))
        assert requested == "alpha"

        # 4. Sole-profile fallback when default_printer is absent
        sole_cfg = {
            "orca_slicer": cfg["orca_slicer"],
            "printers": {"onlyone": cfg["printers"]["beta"]},
        }
        eff, active = config_mod.resolve_printer_config(sole_cfg)
        assert active == "onlyone"
        assert eff["serial"] == "SNBETA002"

    def test_top_level_printer_keys_do_not_bleed_into_named_profile(self):
        cfg = {
            "default_printer": "beta",
            "cert_fingerprint": "aa" * 32,
            "insecure_tls": True,
            "access_code": "TOPSECRET",
            "orca_slicer": "/usr/bin/orca",
            "printers": {
                "beta": {
                    "printer_ip": "192.168.1.20",
                    "serial": "SNBETA002",
                    "model": "X1C",
                }
            },
        }
        eff, active = config_mod.resolve_printer_config(cfg, printer_name="beta")
        assert active == "beta"
        assert eff["orca_slicer"] == "/usr/bin/orca"
        assert "cert_fingerprint" not in eff
        assert "insecure_tls" not in eff
        assert "access_code" not in eff

    def test_unknown_printer_fails_fast_with_json_envelope(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path)
        exc = run_main(
            monkeypatch,
            tmp_path,
            ["--printer", "missing", "status", "--json"],
            config_path=str(cfg_path),
        )
        assert exc is not None
        assert exc.code == EXIT_CONFIG_ERROR
        payload = read_json(capsys)
        assert payload["status"] == "error"
        assert payload["exit_code"] == EXIT_CONFIG_ERROR
        assert payload["failed_step"] == "config"
        assert "missing" in payload["error"]
        assert "alpha" in payload["error"]
        assert "beta" in payload["error"]

    def test_printer_flag_accepted_before_or_after_subcommand(self):
        parser = cli_mod.build_parser()
        a1 = parser.parse_args(["--printer", "garage", "status"])
        a2 = parser.parse_args(["status", "--printer", "garage"])
        assert a1.printer == "garage"
        assert a2.printer == "garage"

    def test_cli_targets_beta_via_flag_and_env_without_changing_default(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path)
        captured = {}

        def fake_status(args):
            captured["ip"] = context_mod.current_settings().printer_ip
            captured["serial"] = context_mod.current_settings().serial
            captured["printer_name"] = context_mod.current_printer_name()
            captured["code"] = config_mod.load_access_code()

        monkeypatch.setattr("bambu_cli.commands.cmd_status", fake_status)

        exc = run_main(
            monkeypatch,
            tmp_path,
            ["--printer", "beta", "status", "--json"],
            config_path=str(cfg_path),
        )
        assert exc is None
        assert captured == {
            "ip": "192.168.1.20",
            "serial": "SNBETA002",
            "printer_name": "beta",
            "code": "BETA5678",
        }
        # default_printer on disk stays unchanged
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["default_printer"] == "alpha"

        # Now via PLATE_PRINTER env var
        captured.clear()
        monkeypatch.setenv("PLATE_PRINTER", "beta")
        exc = run_main(
            monkeypatch,
            tmp_path,
            ["status", "--json"],
            config_path=str(cfg_path),
        )
        assert exc is None
        assert captured["printer_name"] == "beta"
        assert captured["ip"] == "192.168.1.20"
        assert captured["code"] == "BETA5678"


class TestSetupNamedProfiles:
    def test_setup_two_named_profiles_distinct_access_code_files(self, monkeypatch, tmp_path, capsys):
        cfg_path = tmp_path / "config.json"
        orca, profiles = _make_fake_orca(tmp_path)

        exc1 = run_main(
            monkeypatch,
            tmp_path,
            [
                "setup",
                "--printer",
                "alpha",
                "--printer-ip",
                "192.168.1.10",
                "--serial",
                "SNALPHA001",
                "--access-code",
                "SECRETALPHA1",
                "--model",
                "P1S",
                "--nozzle",
                "0.4",
                "--orca-slicer",
                orca,
                "--profiles-dir",
                profiles,
                "--json",
            ],
            config_path=str(cfg_path),
        )
        assert exc1 is None
        p1 = read_json(capsys)
        assert p1["status"] == "configured"
        assert p1["printer"] == "alpha"
        assert p1["access_code_storage"] == "file"

        exc2 = run_main(
            monkeypatch,
            tmp_path,
            [
                "setup",
                "--printer",
                "beta",
                "--printer-ip",
                "192.168.1.20",
                "--serial",
                "SNBETA002",
                "--access-code",
                "SECRETBETA2",
                "--model",
                "X1C",
                "--nozzle",
                "0.4",
                "--json",
            ],
            config_path=str(cfg_path),
        )
        assert exc2 is None
        p2 = read_json(capsys)
        assert p2["status"] == "configured"
        assert p2["printer"] == "beta"
        assert p2["access_code_storage"] == "file"

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved["default_printer"] == "alpha"
        assert set(saved["printers"]) == {"alpha", "beta"}
        alpha_file = saved["printers"]["alpha"]["access_code_file"]
        beta_file = saved["printers"]["beta"]["access_code_file"]
        assert alpha_file != beta_file
        with open(alpha_file, encoding="utf-8") as fh:
            assert fh.read().strip() == "SECRETALPHA1"
        with open(beta_file, encoding="utf-8") as fh:
            assert fh.read().strip() == "SECRETBETA2"

        if sys.platform != "win32":
            assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(alpha_file).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(beta_file).st_mode) == 0o600

    def test_setup_named_profile_preserves_existing_flat_printer(self, monkeypatch, tmp_path, capsys):
        cfg_path = tmp_path / "config.json"
        orca, profiles = _make_fake_orca(tmp_path)
        flat_code = tmp_path / "access_code"
        flat_code.write_text("FLATSECRET\n", encoding="utf-8")
        cfg_path.write_text(
            json.dumps(
                {
                    "printer_ip": "192.168.1.10",
                    "serial": "SNFLAT001",
                    "access_code_file": str(flat_code),
                    "model": "P1S",
                    "nozzle": "0.4",
                    "orca_slicer": orca,
                    "profiles_dir": profiles,
                    "network_timeout": 15,
                }
            ),
            encoding="utf-8",
        )

        exc = run_main(
            monkeypatch,
            tmp_path,
            [
                "setup",
                "--printer",
                "studio",
                "--printer-ip",
                "192.168.1.30",
                "--serial",
                "SNSTUDIO003",
                "--access-code",
                "STUDIOSECRET",
                "--model",
                "X1C",
                "--json",
            ],
            config_path=str(cfg_path),
        )
        assert exc is None
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert saved["default_printer"] == "default"
        assert saved["network_timeout"] == 15
        assert saved["printers"]["default"]["serial"] == "SNFLAT001"
        assert saved["printers"]["default"]["access_code_file"] == str(flat_code)
        assert saved["printers"]["studio"]["serial"] == "SNSTUDIO003"
        assert saved["printers"]["studio"]["access_code_file"] != str(flat_code)
        assert flat_code.read_text(encoding="utf-8").strip() == "FLATSECRET"

    def test_setup_rejects_invalid_profile_name(self, monkeypatch, tmp_path, capsys):
        cfg_path = tmp_path / "config.json"
        exc = run_main(
            monkeypatch,
            tmp_path,
            [
                "setup",
                "--printer",
                "../escape",
                "--printer-ip",
                "192.168.1.10",
                "--serial",
                "SN001",
                "--access-code",
                "REALCODE1",
                "--model",
                "P1S",
                "--json",
            ],
            config_path=str(cfg_path),
        )
        assert exc is not None
        assert exc.code == EXIT_CONFIG_ERROR
        payload = read_json(capsys)
        assert payload["status"] == "error"
        assert "Invalid printer profile name" in payload["error"]


class TestConfigSubcommands:
    def test_config_list_use_remove_json_and_human(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path)

        # list --json
        exc = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(cfg_path))
        assert exc is None
        listed = read_json(capsys)
        assert listed["status"] == "ok"
        assert listed["action"] == "list"
        assert listed["default_printer"] == "alpha"
        assert [p["name"] for p in listed["printers"]] == ["alpha", "beta"]
        assert listed["printers"][0]["default"] is True
        assert listed["printers"][1]["default"] is False
        assert "ALPHA1234" not in json.dumps(listed)

        # use beta --json
        exc = run_main(monkeypatch, tmp_path, ["config", "use", "beta", "--json"], config_path=str(cfg_path))
        assert exc is None
        used = read_json(capsys)
        assert used["status"] == "ok"
        assert used["action"] == "use"
        assert used["default_printer"] == "beta"
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["default_printer"] == "beta"

        # remove alpha --confirm --json
        exc = run_main(
            monkeypatch, tmp_path, ["config", "remove", "alpha", "--confirm", "--json"], config_path=str(cfg_path)
        )
        assert exc is None
        removed = read_json(capsys)
        assert removed["status"] == "ok"
        assert removed["action"] == "remove"
        assert removed["removed"] == "alpha"
        assert removed["default_printer"] == "beta"
        assert removed["remaining_printers"] == ["beta"]
        on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert list(on_disk["printers"]) == ["beta"]

        # remove beta (last profile) promotes default_printer to None
        exc = run_main(
            monkeypatch, tmp_path, ["config", "remove", "beta", "--confirm", "--json"], config_path=str(cfg_path)
        )
        assert exc is None
        removed2 = read_json(capsys)
        assert removed2["remaining_printers"] == []
        assert "default_printer" not in json.loads(cfg_path.read_text(encoding="utf-8"))

    def test_config_remove_requires_confirm_json_and_human(self, monkeypatch, tmp_path, capsys, caplog):
        cfg_path, _ = _write_multi_config(tmp_path)
        before = cfg_path.read_text(encoding="utf-8")

        # JSON mode without --confirm
        exc = run_main(monkeypatch, tmp_path, ["config", "remove", "alpha", "--json"], config_path=str(cfg_path))
        assert exc is not None
        assert exc.code == EXIT_COMMAND_ERROR
        payload = read_json(capsys)
        assert payload["status"] == "confirmation_required"
        assert payload["command"] == "config"
        assert payload["action"] == "remove"
        assert payload["printer"] == "alpha"
        assert payload["next_command"] == ["config", "remove", "alpha", "--confirm", "--json"]
        assert cfg_path.read_text(encoding="utf-8") == before

        # Human mode without --confirm
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="bambu"):
            exc_human = run_main(monkeypatch, tmp_path, ["config", "remove", "alpha"], config_path=str(cfg_path))
        assert exc_human is not None
        assert exc_human.code == EXIT_COMMAND_ERROR
        capsys.readouterr()
        assert "plate config remove alpha --confirm" in " ".join(caplog.text.split())
        assert cfg_path.read_text(encoding="utf-8") == before

    def test_config_remove_default_clears_default_when_multiple_remain(self, monkeypatch, tmp_path, capsys, caplog):
        cfg_path, cfg = _write_multi_config(tmp_path)
        code_gamma = tmp_path / "access_code_gamma"
        code_gamma.write_text("GAMMA9999\n", encoding="utf-8")
        if sys.platform != "win32":
            code_gamma.chmod(0o600)
        cfg["printers"]["gamma"] = {
            "printer_ip": "192.168.1.30",
            "serial": "SNGAMMA003",
            "username": "bblp",
            "model": "P1P",
            "nozzle": "0.4",
            "access_code_file": str(code_gamma),
        }
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Remove active default 'alpha' while two profiles ('beta', 'gamma') remain (human mode)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="bambu"):
            exc = run_main(monkeypatch, tmp_path, ["config", "remove", "alpha", "--confirm"], config_path=str(cfg_path))
        assert exc is None
        capsys.readouterr()
        log_text = " ".join(caplog.text.split())
        assert "plate config use <name>" in log_text
        assert "--printer <name>" in log_text
        on_disk = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "alpha" not in on_disk["printers"]
        assert "default_printer" not in on_disk
        assert sorted(on_disk["printers"]) == ["beta", "gamma"]

        # Re-add alpha as default and verify JSON output clears default_printer
        on_disk["printers"]["alpha"] = cfg["printers"]["alpha"]
        on_disk["default_printer"] = "alpha"
        cfg_path.write_text(json.dumps(on_disk, indent=2), encoding="utf-8")

        exc_json = run_main(
            monkeypatch, tmp_path, ["config", "remove", "alpha", "--confirm", "--json"], config_path=str(cfg_path)
        )
        assert exc_json is None
        payload = read_json(capsys)
        assert payload["status"] == "ok"
        assert payload["removed"] == "alpha"
        assert "default_printer" not in payload
        assert sorted(payload["remaining_printers"]) == ["beta", "gamma"]
        assert "default_printer" not in json.loads(cfg_path.read_text(encoding="utf-8"))

    def test_config_remove_default_keeps_sole_remaining_profile(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path)
        # alpha is default; removing alpha leaves only beta
        exc = run_main(
            monkeypatch, tmp_path, ["config", "remove", "alpha", "--confirm", "--json"], config_path=str(cfg_path)
        )
        assert exc is None
        payload = read_json(capsys)
        assert payload["removed"] == "alpha"
        assert payload["default_printer"] == "beta"
        assert payload["remaining_printers"] == ["beta"]
        assert json.loads(cfg_path.read_text(encoding="utf-8"))["default_printer"] == "beta"

    def test_config_show_scoped_to_printer_flag_and_env(self, monkeypatch, tmp_path, capsys, caplog):
        cfg_path, cfg = _write_multi_config(tmp_path, include_inline=True)
        cfg["printers"]["beta"]["camera_stream_url"] = (
            "rtsp://" + "bblp:BETASECRET" + _AT + "192.168.1.20:322/live?token=TOK2"
        )
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        # Via --printer flag (--json)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="bambu"):
            exc = run_main(
                monkeypatch, tmp_path, ["config", "show", "--printer", "beta", "--json"], config_path=str(cfg_path)
            )
        assert exc is None
        raw = capsys.readouterr()
        for secret in ("ALPHA1234", "BETA5678", "BETASECRET", "TOK2"):
            assert secret not in raw.out + raw.err + caplog.text
        payload = json.loads(raw.out)
        assert payload["status"] == "ok"
        assert payload["action"] == "show"
        assert payload["printer"] == "beta"
        assert payload["config"]["printer_ip"] == "192.168.1.20"
        assert payload["config"]["serial"] == "SNBETA002"
        assert payload["config"]["network_timeout"] == 12
        assert payload["config"]["access_code"] == "<redacted>"
        assert payload["config"]["camera_stream_url"] == "rtsp://192.168.1.20:322/live?token=<redacted>"
        assert "printers" not in payload["config"]

        # Via PLATE_PRINTER env var (human mode)
        monkeypatch.setenv("PLATE_PRINTER", "alpha")
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="bambu"):
            exc_env = run_main(monkeypatch, tmp_path, ["config", "show"], config_path=str(cfg_path))
        assert exc_env is None
        raw_env = capsys.readouterr()
        assert "ALPHA1234" not in raw_env.out + raw_env.err + caplog.text
        assert "alpha" in caplog.text
        shown_env = json.loads(raw_env.out)
        assert shown_env["printer_ip"] == "192.168.1.10"
        assert shown_env["access_code"] == "<redacted>"
        assert "printers" not in shown_env
        monkeypatch.delenv("PLATE_PRINTER", raising=False)

        # Unknown profile exits EXIT_CONFIG_ERROR
        exc_missing = run_main(
            monkeypatch, tmp_path, ["config", "show", "--printer", "ghost", "--json"], config_path=str(cfg_path)
        )
        assert exc_missing is not None
        assert exc_missing.code == EXIT_CONFIG_ERROR
        err_payload = read_json(capsys)
        assert err_payload["status"] == "error"
        assert "ghost" in err_payload["error"]

    def test_config_use_and_remove_errors(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path)

        # Missing profile name
        exc = run_main(monkeypatch, tmp_path, ["config", "use", "--json"], config_path=str(cfg_path))
        assert exc is not None
        assert exc.code == EXIT_COMMAND_ERROR
        payload = read_json(capsys)
        assert payload["status"] == "error"

        # Unknown profile name
        exc = run_main(monkeypatch, tmp_path, ["config", "use", "ghost", "--json"], config_path=str(cfg_path))
        assert exc is not None
        assert exc.code == EXIT_CONFIG_ERROR
        payload = read_json(capsys)
        assert "ghost" in payload["error"]
        assert "alpha" in payload["error"]

        exc = run_main(monkeypatch, tmp_path, ["config", "remove", "ghost", "--json"], config_path=str(cfg_path))
        assert exc is not None
        assert exc.code == EXIT_CONFIG_ERROR
        payload = read_json(capsys)
        assert "ghost" in payload["error"]

    def test_config_show_redacts_secrets_inside_every_profile(self, monkeypatch, tmp_path, capsys):
        cfg_path, cfg = _write_multi_config(tmp_path, include_inline=True)
        cfg["printers"]["alpha"]["camera_stream_url"] = (
            "rtsp://" + "bblp:SECRETURL1" + _AT + "192.168.1.10:322/live?token=TOK1"
        )
        cfg["printers"]["beta"]["camera_stream_url"] = (
            "rtsp://" + "bblp:SECRETURL2" + _AT + "192.168.1.20:322/live?token=TOK2"
        )
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        exc = run_main(monkeypatch, tmp_path, ["config", "show", "--json"], config_path=str(cfg_path))
        assert exc is None
        raw_out = capsys.readouterr()
        for secret in ("ALPHA1234", "BETA5678", "SECRETURL1", "SECRETURL2", "TOK1", "TOK2"):
            assert secret not in raw_out.out + raw_out.err
        shown = json.loads(raw_out.out)["config"]
        assert shown["printers"]["alpha"]["access_code"] == "<redacted>"
        assert shown["printers"]["beta"]["access_code"] == "<redacted>"
        assert shown["printers"]["alpha"]["camera_stream_url"] == "rtsp://192.168.1.10:322/live?token=<redacted>"
        assert shown["printers"]["beta"]["camera_stream_url"] == "rtsp://192.168.1.20:322/live?token=<redacted>"

    def test_config_validate_all_profiles_and_single_profile(self, monkeypatch, tmp_path, capsys):
        cfg_path, cfg = _write_multi_config(tmp_path)
        # All profiles valid
        exc = run_main(monkeypatch, tmp_path, ["config", "validate", "--json"], config_path=str(cfg_path))
        assert exc is None
        res = read_json(capsys)
        assert res["ok"] is True
        printers_checked = {c.get("detail", {}).get("printer") for c in res["checks"] if isinstance(c.get("detail"), dict)}
        assert {"alpha", "beta"}.issubset(printers_checked)

        # Break beta only; validating all profiles fails, validating --printer alpha passes
        cfg["printers"]["beta"]["printer_ip"] = "0.0.0.0"
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        exc_all = run_main(monkeypatch, tmp_path, ["config", "validate", "--json"], config_path=str(cfg_path))
        assert exc_all is not None
        assert exc_all.code == EXIT_CONFIG_ERROR
        res_all = read_json(capsys)
        assert res_all["ok"] is False

        exc_alpha = run_main(
            monkeypatch, tmp_path, ["--printer", "alpha", "config", "validate", "--json"], config_path=str(cfg_path)
        )
        assert exc_alpha is None
        res_alpha = read_json(capsys)
        assert res_alpha["ok"] is True
        assert res_alpha["printer"] == "alpha"

    def test_config_use_never_writes_bak_when_inline_secret_present(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path, include_inline=True)
        exc = run_main(monkeypatch, tmp_path, ["config", "use", "beta", "--json"], config_path=str(cfg_path))
        assert exc is None
        assert not (tmp_path / "config.json.bak").exists()


class TestGoDoctorAndMigrate:
    def test_go_step_printer_selects_among_multiple_profiles(self, tmp_path):
        _, cfg = _write_multi_config(tmp_path)
        config_mod.apply_config(cfg)
        assert context_mod.current_printer_name() == "alpha"
        assert context_mod.current_settings().printer_ip == "192.168.1.10"

        printed = []

        class FakePrompts:
            def print(self, msg=""):
                printed.append(msg)

            def choice(self, message, choices, *, default=None):
                assert choices == ["alpha", "beta"]
                assert default == "alpha"
                return "beta"

            def confirm(self, message, *, default=False):
                raise AssertionError("should not ask single-printer confirm when multiple profiles exist")

        args = argparse.Namespace()
        state = WizardState()
        _step_printer(args, GoDeps(prompts=FakePrompts()), state)

        assert context_mod.current_printer_name() == "beta"
        assert context_mod.current_settings().printer_ip == "192.168.1.20"
        assert args.printer == "beta"
        assert any("alpha" in line for line in printed)
        assert any("beta" in line for line in printed)

    def test_doctor_pin_writes_only_to_active_profile(self, tmp_path, monkeypatch):
        cfg_path, _ = _write_multi_config(tmp_path)
        fp = "ab" * 32
        monkeypatch.setattr("builtins.input", lambda _prompt="": "y")

        ok = doctor_mod._offer_pin_fingerprint(
            fp,
            str(cfg_path),
            json_mode=False,
            interactive=True,
            printer_name="beta",
        )
        assert ok is True
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        assert "cert_fingerprint" not in saved
        assert "cert_fingerprint" not in saved["printers"]["alpha"]
        assert saved["printers"]["beta"]["cert_fingerprint"] == fp

    def test_migrate_access_code_updates_only_active_profile(self, monkeypatch, tmp_path, capsys):
        cfg_path, _ = _write_multi_config(tmp_path, include_inline=True)
        exc = run_main(
            monkeypatch,
            tmp_path,
            ["--printer", "beta", "setup", "--migrate-access-code", "--json"],
            config_path=str(cfg_path),
        )
        assert exc is None
        res = read_json(capsys)
        assert res["status"] == "migrated"
        assert res["printer"] == "beta"

        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        # alpha stays untouched with its inline secret
        assert saved["printers"]["alpha"]["access_code"] == "ALPHA1234"
        assert "access_code_file" not in saved["printers"]["alpha"]
        # beta migrated to its own file
        assert "access_code" not in saved["printers"]["beta"]
        beta_file = saved["printers"]["beta"]["access_code_file"]
        assert os.path.basename(beta_file) == "access_code_beta"
        with open(beta_file, encoding="utf-8") as fh:
            assert fh.read().strip() == "BETA5678"
        if sys.platform != "win32":
            assert stat.S_IMODE(os.stat(beta_file).st_mode) == 0o600
        # No plaintext secret copied to .bak
        assert not (tmp_path / "config.json.bak").exists()


class TestBackwardCompatAndEdgeCases:
    def test_config_list_on_flat_single_printer_config(self, monkeypatch, tmp_path, capsys, caplog):
        cfg_path = tmp_path / "config.json"
        orca, profiles = _make_fake_orca(tmp_path)
        cfg_path.write_text(
            json.dumps(
                {
                    "printer_ip": "192.168.1.50",
                    "serial": "SNFLAT001",
                    "access_code": "FLATCODE1",
                    "model": "P1S",
                    "nozzle": "0.4",
                    "orca_slicer": orca,
                    "profiles_dir": profiles,
                }
            ),
            encoding="utf-8",
        )
        exc = run_main(monkeypatch, tmp_path, ["config", "list", "--json"], config_path=str(cfg_path))
        assert exc is None
        res = read_json(capsys)
        assert res["action"] == "list"
        assert res["default_printer"] == "default"
        assert len(res["printers"]) == 1
        assert res["printers"][0]["name"] == "default"
        assert res["printers"][0]["default"] is True
        assert res["printers"][0]["model"] == "P1S"

        # Human mode labels single-printer mode and points to `plate setup --printer <name>`
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="bambu"):
            exc_human = run_main(monkeypatch, tmp_path, ["config", "list"], config_path=str(cfg_path))
        assert exc_human is None
        capsys.readouterr()
        log_text = " ".join(caplog.text.split())
        assert "single-printer" in log_text.lower()
        assert "plate setup --printer <name>" in log_text

    def test_config_use_and_remove_on_flat_config_give_single_printer_guidance(self, monkeypatch, tmp_path, capsys):
        cfg_path = tmp_path / "config.json"
        orca, profiles = _make_fake_orca(tmp_path)
        cfg_path.write_text(
            json.dumps(
                {
                    "printer_ip": "192.168.1.50",
                    "serial": "SNFLAT001",
                    "access_code": "FLATCODE1",
                    "model": "P1S",
                    "nozzle": "0.4",
                    "orca_slicer": orca,
                    "profiles_dir": profiles,
                }
            ),
            encoding="utf-8",
        )

        for action in ("use", "remove"):
            exc = run_main(monkeypatch, tmp_path, ["config", action, "default", "--json"], config_path=str(cfg_path))
            assert exc is not None
            assert exc.code == EXIT_CONFIG_ERROR
            payload = read_json(capsys)
            assert payload["status"] == "error"
            assert "single-printer" in payload["error"].lower()
            assert "plate setup --printer <name>" in payload["error"]
            assert "Available profiles: (none)" not in payload["error"]

    def test_config_validate_reports_failing_profile_when_checking_all(self, monkeypatch, tmp_path, capsys):
        cfg_path, cfg = _write_multi_config(tmp_path)
        # Break beta's access_code_file so beta fails validation while alpha passes
        cfg["printers"]["beta"]["access_code_file"] = str(tmp_path / "missing_secret")
        cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

        exc = run_main(monkeypatch, tmp_path, ["config", "validate", "--json"], config_path=str(cfg_path))
        assert exc is not None and exc.code == EXIT_CONFIG_ERROR
        res = read_json(capsys)
        assert res["ok"] is False
        assert any(
            c["status"] == "error" and (c.get("detail") or {}).get("printer") == "beta" for c in res["checks"]
        )

        # Validating only alpha still succeeds
        exc_ok = run_main(
            monkeypatch,
            tmp_path,
            ["--printer", "alpha", "config", "validate", "--json"],
            config_path=str(cfg_path),
        )
        assert exc_ok is None
        res_ok = read_json(capsys)
        assert res_ok["ok"] is True
        assert res_ok["printer"] == "alpha"
