"""Tests for fail-fast structured ConfigError on malformed config.json and single-pass error logging."""

from __future__ import annotations

import io
import json
import sys
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli import cli as cli_mod
from bambu_cli import config as config_mod
from bambu_cli import context as context_mod
from bambu_cli import setup_cmd
from bambu_cli.constants import EXIT_CONFIG_ERROR
from bambu_cli.errors import ConfigError


def _run_cli(argv: list[str], config_path: str) -> tuple[int, str, str]:
    """Invoke ``cli.main()`` in-process with isolated stdout/stderr and CONFIG_PATH."""
    stdout = io.StringIO()
    stderr = io.StringIO()
    context_mod.set_current(context_mod.RuntimeContext())
    with (
        patch.object(config_mod, "CONFIG_PATH", config_path),
        patch.object(sys, "argv", ["plate", *argv]),
        patch.object(sys, "stdout", stdout),
        patch.object(sys, "stderr", stderr),
    ):
        try:
            cli_mod.main()
            code = 0
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
    return code, stdout.getvalue(), stderr.getvalue()


class TestMalformedConfigFailFast:
    def test_status_json_fails_fast_with_syntax_detail(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text('{"printer_ip": "192.168.1.10",}', encoding="utf-8")

        code, out, err = _run_cli(["status", "--json"], str(bad_cfg))

        assert code == EXIT_CONFIG_ERROR
        payload = json.loads(out)
        assert payload["status"] == "error"
        assert payload["command"] == "status"
        assert payload["exit_code"] == EXIT_CONFIG_ERROR
        assert payload["failed_step"] == "config"
        assert "not valid JSON" in payload["error"]
        assert "plate setup" in payload["error"]
        assert "Printer IP is not configured" not in payload["error"]
        error_lines = [line for line in err.splitlines() if "ERROR:" in line]
        assert len(error_lines) == 1

    def test_doctor_json_fails_fast_with_syntax_detail(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text("{ broken json", encoding="utf-8")

        code, out, err = _run_cli(["doctor", "--json"], str(bad_cfg))

        assert code == EXIT_CONFIG_ERROR
        payload = json.loads(out)
        assert payload["status"] == "error"
        assert payload["command"] == "doctor"
        assert payload["exit_code"] == EXIT_CONFIG_ERROR
        assert payload["failed_step"] == "config"
        assert "not valid JSON" in payload["error"]
        assert "Printer IP is not configured" not in payload["error"]
        assert payload["error"] != "Config check failed."
        error_lines = [line for line in err.splitlines() if "ERROR:" in line]
        assert len(error_lines) == 1

    def test_slice_list_settings_json_fails_fast_instead_of_default_fallback(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text("{ not valid", encoding="utf-8")

        code, out, err = _run_cli(["slice", "--list-settings", "--json"], str(bad_cfg))

        assert code == EXIT_CONFIG_ERROR
        payload = json.loads(out)
        assert payload["status"] == "error"
        assert payload["command"] == "slice"
        assert payload["exit_code"] == EXIT_CONFIG_ERROR
        assert payload["failed_step"] == "config"
        assert "not valid JSON" in payload["error"]
        error_lines = [line for line in err.splitlines() if "ERROR:" in line]
        assert len(error_lines) == 1

    def test_non_object_json_raises_config_error(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text('["not", "an", "object"]', encoding="utf-8")

        with patch.object(config_mod, "CONFIG_PATH", str(bad_cfg)):
            with pytest.raises(ConfigError) as exc_info:
                config_mod.load_config(exit_on_fail=False)

        assert exc_info.value.exit_code == EXIT_CONFIG_ERROR
        assert exc_info.value.failed_step == "config"
        assert "must contain a JSON object" in str(exc_info.value)
        assert "plate setup" in str(exc_info.value)

    def test_preflight_json_reports_exact_syntax_error_without_double_logging(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text('{"printer_ip": }', encoding="utf-8")

        code, out, err = _run_cli(["preflight", "--json"], str(bad_cfg))

        assert code == EXIT_CONFIG_ERROR
        payload = json.loads(out)
        assert payload["command"] == "preflight"
        config_checks = [c for c in payload["checks"] if c["name"] == "config"]
        assert len(config_checks) == 1
        assert config_checks[0]["status"] == "error"
        assert "not valid JSON" in config_checks[0]["message"]
        assert "plate setup" in config_checks[0]["message"]
        error_lines = [line for line in err.splitlines() if "ERROR:" in line]
        assert len(error_lines) <= 1

    def test_missing_config_returns_none_when_exit_on_fail_false(self, tmp_path):
        missing_cfg = tmp_path / "does_not_exist.json"
        with patch.object(config_mod, "CONFIG_PATH", str(missing_cfg)):
            assert config_mod.load_config(exit_on_fail=False) is None

    def test_sim_mode_and_config_show_remain_operational_with_malformed_config(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text("{ broken", encoding="utf-8")

        code_sim, out_sim, _ = _run_cli(["--sim", "status", "--json"], str(bad_cfg))
        assert code_sim == 0
        assert json.loads(out_sim)["status"] == "ok"

        code_cfg, out_cfg, _ = _run_cli(["config", "show", "--json"], str(bad_cfg))
        assert code_cfg == EXIT_CONFIG_ERROR
        cfg_payload = json.loads(out_cfg)
        assert cfg_payload["command"] == "config"
        assert cfg_payload["failed_step"] == "config"

    def test_sim_mode_keeps_configured_slicer_but_no_printer_details(self, tmp_path):
        cfg = tmp_path / "config.json"
        orca, profiles = str(tmp_path / "orca"), str(tmp_path / "BBL")
        cfg.write_text(
            json.dumps(
                {"printer_ip": "192.168.1.10", "serial": "REAL", "orca_slicer": orca, "profiles_dir": profiles}
            ),
            encoding="utf-8",
        )

        code, _, _ = _run_cli(["--sim", "status", "--json"], str(cfg))

        settings = context_mod.current_settings()
        assert code == 0
        assert (settings.orca_slicer, settings.profiles_dir) == (orca, profiles)
        assert (settings.printer_ip, settings.serial) == ("0.0.0.0", "UNKNOWN")

    @pytest.mark.parametrize("content", [None, "{ broken", "[]", '{"orca_slicer": 5}'])
    def test_sim_mode_detects_the_slicer_without_a_usable_config(self, tmp_path, content):
        cfg = tmp_path / "config.json"
        if content is not None:
            cfg.write_text(content, encoding="utf-8")

        with (
            patch.object(config_mod, "detect_orca_slicer", return_value="/found/orca"),
            patch.object(config_mod, "detect_profiles_dir", return_value=None),
        ):
            code, _, _ = _run_cli(["--sim", "status", "--json"], str(cfg))

        settings = context_mod.current_settings()
        assert code == 0
        assert (settings.orca_slicer, settings.profiles_dir) == ("/found/orca", "")

    def test_cmd_doctor_preserves_specific_config_error_message(self):
        from argparse import Namespace
        from bambu_cli.commands import doctor

        args = Namespace(output=None, json=True, verbose=False, network_timeout=1)
        stdout = io.StringIO()
        stderr_errors: list[str] = []
        with (
            patch.object(
                doctor,
                "load_config",
                side_effect=ConfigError("Error loading config: ~/config.json exists but is not valid JSON: bad"),
            ),
            patch.object(doctor.logger, "error", side_effect=lambda msg, *a, **k: stderr_errors.append(str(msg))),
            patch.object(sys, "stdout", stdout),
            pytest.raises(ConfigError),
        ):
            doctor.cmd_doctor(args)

        payload = json.loads(stdout.getvalue())
        assert "not valid JSON: bad" in payload["error"]
        assert any("not valid JSON: bad" in line for line in stderr_errors)

    def test_collect_preflight_checks_catches_config_error(self, tmp_path):
        bad_cfg = tmp_path / "config.json"
        bad_cfg.write_text("{ invalid", encoding="utf-8")

        with patch.object(config_mod, "CONFIG_PATH", str(bad_cfg)):
            checks = setup_cmd.collect_preflight_checks()

        config_checks = [c for c in checks if c["name"] == "config"]
        assert len(config_checks) == 1
        assert config_checks[0]["status"] == "error"
        assert "not valid JSON" in config_checks[0]["message"]


class TestSinglePassErrorLogging:
    @pytest.mark.parametrize(
        "argv,expected_msg",
        [
            (["light", "on", "--json"], "Failed to send light command."),
            (["pause", "--confirm", "--json"], "Failed to send pause command."),
            (["resume", "--confirm", "--json"], "Failed to send resume command."),
            (["stop", "--confirm", "--json"], "Failed to send stop command."),
        ],
    )
    def test_device_commands_log_once_on_stderr(self, tmp_path, argv, expected_msg):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps({"printer_ip": "127.0.0.1", "serial": "SN123", "access_code": "12345678"}),
            encoding="utf-8",
        )
        fake_printer = MagicMock()
        fake_printer.send_command.return_value = False

        stdout = io.StringIO()
        stderr = io.StringIO()
        context_mod.set_current(context_mod.RuntimeContext())
        prev_factory = context_mod.get_printer_factory()
        context_mod.set_printer_factory(lambda _ctx: fake_printer)
        try:
            with (
                patch.object(config_mod, "CONFIG_PATH", str(cfg_file)),
                patch.object(sys, "argv", ["plate", *argv]),
                patch.object(sys, "stdout", stdout),
                patch.object(sys, "stderr", stderr),
            ):
                with pytest.raises(SystemExit) as exc_info:
                    cli_mod.main()
        finally:
            context_mod.set_printer_factory(prev_factory)

        assert exc_info.value.code == 2
        assert stderr.getvalue().count(expected_msg) == 1
        payload = json.loads(stdout.getvalue())
        assert payload["error"] == expected_msg

    def test_snapshot_non_localhost_streamer_logs_once_on_stderr(self, tmp_path):
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(
            json.dumps(
                {
                    "printer_ip": "127.0.0.1",
                    "serial": "SN123",
                    "access_code": "12345678",
                    "camera_allow_streamer": True,
                    "camera_stream_url": "http://example.com/frame.jpg",
                }
            ),
            encoding="utf-8",
        )
        out_jpg = tmp_path / "snap.jpg"
        stdout = io.StringIO()
        stderr = io.StringIO()
        context_mod.set_current(context_mod.RuntimeContext())
        with (
            patch.object(config_mod, "CONFIG_PATH", str(cfg_file)),
            patch("bambu_cli.commands.snapshot._grab_camera_frame_direct", return_value=None),
            patch.object(sys, "argv", ["plate", "snapshot", "--output", str(out_jpg), "--json"]),
            patch.object(sys, "stdout", stdout),
            patch.object(sys, "stderr", stderr),
        ):
            with pytest.raises(SystemExit) as exc_info:
                cli_mod.main()

        expected = "Security Error: camera_stream_url must point to localhost."
        assert exc_info.value.code == EXIT_CONFIG_ERROR
        assert stderr.getvalue().count(expected) == 1
        assert json.loads(stdout.getvalue())["error"] == expected
