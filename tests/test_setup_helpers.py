"""Unit tests for setup pure helpers (wizard mDNS parse, common config builders)."""

from __future__ import annotations

import errno
import json
import os
import socket
import stat
from argparse import Namespace
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.constants import EXIT_CONFIG_ERROR
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.setup_cmd import common as common_mod  # noqa: E402
from bambu_cli.setup_cmd import wizard as wizard_mod  # noqa: E402


def test_service_info_parsed_addresses():
    info = MagicMock()
    info.parsed_addresses = lambda: ["10.0.0.9"]
    info.addresses = []
    assert wizard_mod._service_info_address(info) == "10.0.0.9"


def test_service_info_raw_ipv4():
    info = MagicMock()
    info.parsed_addresses = None
    info.addresses = [socket.inet_aton("192.168.1.5")]
    assert wizard_mod._service_info_address(info) == "192.168.1.5"


def test_service_info_no_address():
    info = MagicMock()
    info.parsed_addresses = lambda: []
    info.addresses = []
    with pytest.raises(ValueError):
        wizard_mod._service_info_address(info)


def test_parse_mdns_identity_model_prefix():
    serial, model = wizard_mod._parse_mdns_printer_identity("BBLP-P1S-01P00A123456789._bblp._tcp.local.")
    assert model in ("P1S", "P1P") or serial


def test_parse_mdns_identity_plain():
    serial, model = wizard_mod._parse_mdns_printer_identity("something-else.local")
    # No model in the service name: nothing is guessed, the setup prompt asks.
    assert model is None


def test_normalize_model_nozzle():
    assert common_mod._normalize_model("x1c", "P1P") == "X1C"
    assert common_mod._normalize_nozzle("0.6") == "0.6"


def test_build_and_write_setup_config(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    code_path = tmp_path / "access_code"
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    config = common_mod._build_setup_config(
        ip="10.1.2.3",
        serial="SNABC",
        model="P1S",
        nozzle="0.4",
        access_code="11223344",
        access_code_file=str(code_path),
        orca_slicer="/bin/true",
        profiles_dir=str(tmp_path),
        cert_fingerprint="ab" * 32,
        insecure_tls=False,
    )
    assert config["printer_ip"] == "10.1.2.3"
    common_mod._write_setup_config(config, access_code_file_secret="11223344")
    assert cfg_path.is_file()
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert "access_code" not in data or data.get("access_code_file")
    assert code_path.is_file()
    summary = common_mod._setup_summary(config)
    assert summary.get("printer_ip_configured") is True or "printer_ip" in summary


def _rerun_setup(cfg_path, monkeypatch, **overrides):
    """Build a fresh wizard config and write it over cfg_path, as a setup re-run does."""
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    kwargs = {
        "ip": "10.1.2.3",
        "serial": "SNABC",
        "model": "P1S",
        "nozzle": "0.4",
        "access_code": "11223344",
        "orca_slicer": "/bin/true",
        "profiles_dir": "/tmp",
    }
    kwargs.update(overrides)
    common_mod._write_setup_config(common_mod._build_setup_config(**kwargs))
    return json.loads(cfg_path.read_text(encoding="utf-8"))


def test_setup_rerun_preserves_unmanaged_keys(tmp_path, monkeypatch):
    """Re-running setup must not delete keys the wizard does not manage.

    Regression: the wizard built config.json from scratch, so a setup re-run
    silently dropped camera_direct_only (a security opt-in), camera_port, and the
    timeout tunables. A security control that vanishes without telling anyone is
    worse than one that was never set.
    """
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(
        json.dumps(
            {
                "printer_ip": "192.168.0.9",
                "serial": "SNABC",  # the same printer: its settings carry over
                "access_code": "99998888",
                "camera_direct_only": True,
                "camera_allow_streamer": True,
                "camera_port": "0.0.0.0:1985:1984",
                "network_timeout": 42,
            }
        ),
        encoding="utf-8",
    )
    data = _rerun_setup(cfg_path, monkeypatch)

    # Unmanaged keys survive, values intact.
    assert data["camera_direct_only"] is True
    assert data["camera_allow_streamer"] is True
    assert data["camera_port"] == "0.0.0.0:1985:1984"
    assert data["network_timeout"] == 42
    # Wizard-owned keys are still updated to the new answers.
    assert data["printer_ip"] == "10.1.2.3"
    assert data["serial"] == "SNABC"


def test_setup_rerun_does_not_resurrect_inline_access_code(tmp_path, monkeypatch):
    """Moving an inline access_code into a file must REMOVE the inline copy.

    A blanket merge would leave the plaintext secret behind in config.json while
    the summary reported access_code_storage=file.
    """
    cfg_path = tmp_path / "config.json"
    code_path = tmp_path / "access_code"
    cfg_path.write_text(json.dumps({"access_code": "99998888", "camera_port": "127.0.0.1:1985:1984"}), "utf-8")
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    config = common_mod._build_setup_config(
        ip="10.1.2.3",
        serial="SNABC",
        model="P1S",
        nozzle="0.4",
        access_code_file=str(code_path),
    )
    common_mod._write_setup_config(config, access_code_file_secret="11223344")
    data = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert "access_code" not in data, "inline secret must not survive the switch to a file"
    assert data["access_code_file"] == str(code_path)
    assert data["camera_port"] == "127.0.0.1:1985:1984"  # unmanaged key still preserved


def test_setup_rerun_clears_declined_insecure_tls(tmp_path, monkeypatch):
    """Declining insecure_tls must turn it off, not preserve the old true.

    _build_setup_config only emits insecure_tls when it is True, so absence has to
    mean removal -- otherwise a user who disables it stays exposed.
    """
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text(json.dumps({"insecure_tls": True, "camera_port": "127.0.0.1:1985:1984"}), "utf-8")
    data = _rerun_setup(cfg_path, monkeypatch, insecure_tls=False)

    assert "insecure_tls" not in data
    assert data["camera_port"] == "127.0.0.1:1985:1984"


def test_setup_rerun_survives_unreadable_existing_config(tmp_path, monkeypatch):
    """A corrupt existing config must not abort setup; it warns and writes fresh."""
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("{not json at all", encoding="utf-8")
    with patch.object(common_mod, "logger") as mock_logger:
        data = _rerun_setup(cfg_path, monkeypatch)
    assert data["printer_ip"] == "10.1.2.3"
    assert any("could not be preserved" in str(c) for c in mock_logger.warning.call_args_list)


def test_setup_first_run_with_no_existing_config(tmp_path, monkeypatch):
    """No config on disk is the normal first run, not an error."""
    cfg_path = tmp_path / "nested" / "config.json"
    data = _rerun_setup(cfg_path, monkeypatch)
    assert data["printer_ip"] == "10.1.2.3"
    assert data["serial"] == "SNABC"


def test_setup_summary_and_path_details():
    details = common_mod._setup_path_details(access_code_file="/tmp/x")
    assert "access_code_file" in details


def test_validate_access_code_file_missing(tmp_path):
    args = Namespace(json=False)
    with pytest.raises(BambuError):
        # path that looks invalid with leading dash
        common_mod._validate_setup_access_code_file(args, "-bad")


def test_default_access_code_file_path():
    p = common_mod._default_access_code_file_path()
    assert "access_code" in p or "bambu" in p


def test_noninteractive_access_code_env(monkeypatch, tmp_path):
    cfg = tmp_path / "c.json"
    monkeypatch.setenv("BAMBU_TEST_CODE", "99887766")
    args = Namespace(
        printer_ip="10.0.0.3",
        serial="SNENVTEST01",
        access_code=None,
        access_code_file=None,
        access_code_env="BAMBU_TEST_CODE",
        config=str(cfg),
        model="P1P",
        nozzle="0.4",
        orca_slicer="/bin/true",
        profiles_dir=str(tmp_path),
        json=True,
        cert_fingerprint=None,
        insecure_tls=False,
    )
    with (
        patch("bambu_cli.setup_cmd.wizard._config_path", return_value=str(cfg)),
        patch("bambu_cli.setup_cmd.common._config_path", return_value=str(cfg)),
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    assert cfg.is_file()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "10.0.0.3"


def test_noninteractive_access_code_file(tmp_path, monkeypatch):
    cfg = tmp_path / "c.json"
    code = tmp_path / "code"
    code.write_text("55443322\n", encoding="utf-8")
    args = Namespace(
        printer_ip="10.0.0.4",
        serial="SNFILETEST01",
        access_code=None,
        access_code_file=str(code),
        access_code_env=None,
        config=str(cfg),
        model="A1",
        nozzle="0.4",
        orca_slicer="/bin/true",
        profiles_dir=str(tmp_path),
        json=True,
        cert_fingerprint=None,
        insecure_tls=False,
    )
    with (
        patch("bambu_cli.setup_cmd.wizard._config_path", return_value=str(cfg)),
        patch("bambu_cli.setup_cmd.common._config_path", return_value=str(cfg)),
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    assert cfg.is_file()


def test_service_info_parsed_addresses_raises():
    info = MagicMock()

    def boom():
        raise ValueError("x")

    info.parsed_addresses = boom
    info.addresses = [socket.inet_aton("10.0.0.1")]
    assert wizard_mod._service_info_address(info) == "10.0.0.1"


def test_service_info_raw_ipv6():
    info = MagicMock()
    info.parsed_addresses = None
    info.addresses = [socket.inet_pton(socket.AF_INET6, "2001:db8::1")]
    assert wizard_mod._service_info_address(info) == "2001:db8::1"


def test_noninteractive_both_code_and_env():
    args = Namespace(
        printer_ip="10.0.0.1",
        serial="SN123",
        access_code="code1",
        access_code_env="ENV_VAR",
        access_code_file=None,
        json=False,
    )
    with pytest.raises(BambuError) as cm:
        wizard_mod._cmd_setup_noninteractive(args)
    assert cm.value.exit_code == 1


def test_noninteractive_access_code_env_unset(monkeypatch):
    monkeypatch.delenv("UNSET_ACCESS_CODE_VAR", raising=False)
    args = Namespace(
        printer_ip="10.0.0.1",
        serial="SN123",
        access_code=None,
        access_code_env="UNSET_ACCESS_CODE_VAR",
        access_code_file=None,
        json=False,
    )
    with pytest.raises(BambuError) as cm:
        wizard_mod._cmd_setup_noninteractive(args)
    assert cm.value.exit_code == 1


def test_noninteractive_missing_required_args():
    args = Namespace(
        printer_ip=None,
        serial=None,
        access_code=None,
        access_code_env=None,
        access_code_file=None,
        json=False,
    )
    with pytest.raises(BambuError) as cm:
        wizard_mod._cmd_setup_noninteractive(args)
    assert cm.value.exit_code == 1


def test_noninteractive_access_code_file_not_found(tmp_path):
    args = Namespace(
        printer_ip="10.0.0.1",
        serial="SN123",
        access_code=None,
        access_code_env=None,
        access_code_file=str(tmp_path / "nonexistent_code"),
        json=False,
    )
    with pytest.raises(BambuError) as cm:
        wizard_mod._cmd_setup_noninteractive(args)
    assert cm.value.exit_code == 1


def test_noninteractive_placeholders(tmp_path):
    cfg = tmp_path / "config.json"
    args = Namespace(
        printer_ip="192.168.0.XXX",
        serial="YOUR_SERIAL",
        access_code="ACCESS_CODE",
        access_code_env=None,
        access_code_file=None,
        model="P1P",
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        pytest.raises(BambuError) as cm,
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    assert cm.value.exit_code == EXIT_CONFIG_ERROR
    assert "placeholder" in str(cm.value).lower()
    assert cm.value.extra.get("placeholders") == ["--printer-ip", "--serial", "--access-code/--access-code-env"]


def test_noninteractive_write_oserror():
    args = Namespace(
        printer_ip="10.0.0.1",
        serial="SNVALID001",
        access_code="valid_code_123",
        access_code_env=None,
        access_code_file=None,
        model="P1P",
        nozzle="0.4",
        orca_slicer="/bin/true",
        profiles_dir="/tmp",
        cert_fingerprint=None,
        insecure_tls=False,
        json=False,
    )
    with patch("bambu_cli.setup_cmd.wizard._write_setup_config", side_effect=OSError("Disk full")):
        with pytest.raises(BambuError) as cm:
            wizard_mod._cmd_setup_noninteractive(args)
        assert cm.value.exit_code == 3


def test_cmd_setup_dispatches_migrate():
    args = Namespace(migrate_access_code=True)
    with patch("bambu_cli.setup_cmd.migrate._cmd_migrate_access_code") as mock_mig:
        wizard_mod._cmd_setup(args)
        mock_mig.assert_called_once_with(args)


def test_interactive_zeroconf_missing_refuse_manual():
    args = Namespace(json=False)
    with (
        patch.dict("sys.modules", {"zeroconf": None}),
        patch("bambu_cli.setup_cmd.wizard._prompt_text", return_value="n"),
        pytest.raises(BambuError) as cm,
    ):
        wizard_mod._cmd_setup_interactive(args)
    assert cm.value.exit_code == 1


def test_interactive_manual_setup_missing_ip_or_serial(tmp_path):
    cfg = tmp_path / "config.json"
    args = Namespace(json=False)
    with (
        patch.dict("sys.modules", {"zeroconf": None}),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
    ):
        # Choice 'y', then 3 empty IP attempts -> aborts
        with patch("bambu_cli.setup_cmd.wizard._prompt_text", side_effect=["y", "", "", ""]):
            with pytest.raises(BambuError) as cm:
                wizard_mod._cmd_setup_interactive(args)
            assert cm.value.exit_code == 1

        # Choice 'y', valid IP given, then 3 empty serial attempts -> aborts
        with patch("bambu_cli.setup_cmd.wizard._prompt_text", side_effect=["y", "192.168.1.50", "", "", ""]):
            with pytest.raises(BambuError) as cm:
                wizard_mod._cmd_setup_interactive(args)
            assert cm.value.exit_code == 1


def test_interactive_discovery_no_printers_found():
    args = Namespace(json=False, scan_timeout=0.01)
    with (
        patch("zeroconf.Zeroconf"),
        patch("zeroconf.ServiceBrowser"),
        patch("bambu_cli.setup_cmd.wizard._prompt_text", return_value="n") as mock_prompt,
        pytest.raises(BambuError) as cm,
    ):
        wizard_mod._cmd_setup_interactive(args)
    assert cm.value.exit_code == 2
    mock_prompt.assert_called_once_with("Would you like to perform a manual configuration instead? [Y/n]: ", args)


def test_interactive_discovery_no_printers_found_accept_manual(tmp_path):
    cfg = tmp_path / "config.json"
    args = Namespace(json=False, scan_timeout=0.01)
    # "" accepts default [Y/n], then IP, serial, model, nozzle
    prompts = ["", "192.168.1.50", "01P00A000000123", "P1S", "0.4"]
    with (
        patch("zeroconf.Zeroconf"),
        patch("zeroconf.ServiceBrowser"),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch("bambu_cli.setup_cmd.wizard._prompt_text", side_effect=prompts),
        patch("bambu_cli.setup_cmd.wizard._prompt_secret", return_value="12345678"),
        patch("bambu_cli.setup_cmd.wizard._prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        wizard_mod._cmd_setup_interactive(args)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == "192.168.1.50"
    assert saved["serial"] == "01P00A000000123"
    assert saved["model"] == "P1S"


def test_interactive_manual_flag_skips_zeroconf(tmp_path):
    cfg = tmp_path / "config.json"
    args = Namespace(json=False, manual=True)
    # Goes straight to IP, serial, model, nozzle without asking the fallback prompt
    prompts = ["192.168.1.60", "01P00A000000456", "P1P", "0.4"]
    with (
        patch.dict("sys.modules", {"zeroconf": None}),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch("bambu_cli.setup_cmd.wizard._prompt_text", side_effect=prompts) as mock_prompt,
        patch("bambu_cli.setup_cmd.wizard._prompt_secret", return_value="87654321"),
        patch("bambu_cli.setup_cmd.wizard._prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="dd:ee:ff"),
    ):
        wizard_mod._cmd_setup_interactive(args)
    assert mock_prompt.call_args_list[0].args[0].startswith("Enter Printer IP Address")
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == "192.168.1.60"
    assert saved["serial"] == "01P00A000000456"
    assert saved["model"] == "P1P"


def test_setup_manual_flag_parsing_and_routing():
    from bambu_cli.argutils import setup_args_provided
    from bambu_cli.cliparse import build_parser

    parser = build_parser()
    assert parser.parse_args(["setup"]).manual is False
    parsed_manual = parser.parse_args(["setup", "--manual"])
    assert parsed_manual.manual is True
    assert setup_args_provided(parsed_manual) is False

    parsed_combo = parser.parse_args(["setup", "--manual", "--printer-ip", "192.168.1.50"])
    assert parsed_combo.manual is True
    assert setup_args_provided(parsed_combo) is True


def test_interactive_discovery_multiple_printers_invalid_choices():
    args = Namespace(json=False, scan_timeout=0.01)

    def fake_sb(zc, type_, listener):
        info1 = MagicMock()
        info1.parsed_addresses = lambda: ["10.0.0.1"]
        info2 = MagicMock()
        info2.parsed_addresses = lambda: ["10.0.0.2"]
        zc.get_service_info.side_effect = [info1, info2]
        listener.add_service(zc, type_, "BBLP-P1P-01P00A111._bblp._tcp.local.")
        listener.add_service(zc, type_, "BBLP-X1C-01S00A222._bblp._tcp.local.")

    with patch("zeroconf.Zeroconf"), patch("zeroconf.ServiceBrowser", side_effect=fake_sb):
        # Out of bounds choice
        with patch("bambu_cli.setup_cmd.wizard._prompt_text", return_value="5"):
            with pytest.raises(BambuError) as cm:
                wizard_mod._cmd_setup_interactive(args)
            assert cm.value.exit_code == 5

        # ValueError choice
        with patch("bambu_cli.setup_cmd.wizard._prompt_text", return_value="not_int"):
            with pytest.raises(BambuError) as cm:
                wizard_mod._cmd_setup_interactive(args)
            assert cm.value.exit_code == 5


@pytest.mark.parametrize("path_kind", ["tilde", "env_var"])
def test_merge_with_existing_expands_tilde_and_env_var_paths(path_kind, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "printer_ip": "192.168.1.10",
                "serial": "NEWSERIAL",  # same printer, new address
                "camera_port": "127.0.0.1:1985:1984",
                "camera_direct_only": True,
                "network_timeout": 30,
            }
        ),
        encoding="utf-8",
    )
    if path_kind == "tilde":
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        raw_path = "~/config.json"
    else:
        monkeypatch.setenv("PLATE_TEST_CFG_DIR", str(tmp_path))
        raw_path = "$PLATE_TEST_CFG_DIR/config.json"

    merged = common_mod._merge_with_existing({"printer_ip": "192.168.1.20", "serial": "NEWSERIAL"}, path=raw_path)

    assert merged["printer_ip"] == "192.168.1.20"
    assert merged["serial"] == "NEWSERIAL"
    assert merged["camera_port"] == "127.0.0.1:1985:1984"
    assert merged["camera_direct_only"] is True
    assert merged["network_timeout"] == 30


@pytest.mark.parametrize("path_kind", ["tilde", "env_var"])
def test_merge_profile_with_existing_expands_tilde_and_env_var_paths(path_kind, tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "orca_slicer": "/opt/orca",
                "camera_port": "127.0.0.1:1985:1984",
                "default_printer": "workshop",
                "printers": {
                    "workshop": {
                        "printer_ip": "192.168.1.10",
                        "serial": "SNWORK",
                        "model": "P1S",
                        "nozzle": "0.4",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    if path_kind == "tilde":
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("USERPROFILE", str(tmp_path))
        raw_path = "~/config.json"
    else:
        monkeypatch.setenv("PLATE_TEST_CFG_DIR", str(tmp_path))
        raw_path = "$PLATE_TEST_CFG_DIR/config.json"

    merged = common_mod._merge_profile_with_existing(
        {"printer_ip": "192.168.1.20", "serial": "SNSTUD", "model": "X1C", "nozzle": "0.4"},
        "studio",
        path=raw_path,
    )

    assert merged["camera_port"] == "127.0.0.1:1985:1984"
    assert merged["default_printer"] == "workshop"
    assert merged["printers"]["workshop"]["serial"] == "SNWORK"
    assert merged["printers"]["studio"]["serial"] == "SNSTUD"


def test_normalize_nozzle_strict_and_non_strict():
    with patch.object(common_mod, "logger") as mock_logger:
        assert common_mod._normalize_nozzle("0.5", strict=False) == "0.4"
    assert mock_logger.warning.called
    with pytest.raises(ValueError, match="Invalid nozzle size"):
        common_mod._normalize_nozzle("0.5", strict=True)


def test_atomic_secure_write_relative_path_and_oserror_fallbacks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    # Empty directory part (relative filename) + chmod/copy2 OSError ignored + backup created
    common_mod._atomic_secure_write("cfg.json", '{"a": 1}', backup=True)
    with (
        patch.object(common_mod.os, "chmod", side_effect=OSError("chmod unsupported")),
        patch.object(common_mod.shutil, "copy2", side_effect=OSError("backup failed")),
    ):
        common_mod._atomic_secure_write("cfg.json", '{"a": 2}', backup=True)
    assert (tmp_path / "cfg.json").read_text(encoding="utf-8") == '{"a": 2}'

    # EXDEV fallback writes in place with 0600 even when tmp unlink fails
    exdev = OSError(errno.EXDEV, "cross-device link")
    with (
        patch.object(common_mod.os, "replace", side_effect=exdev),
        patch.object(common_mod.os, "unlink", side_effect=OSError("unlink failed")),
        patch.object(common_mod, "logger") as mock_logger,
    ):
        common_mod._atomic_secure_write("cfg.json", '{"a": 3}', backup=False)
    assert (tmp_path / "cfg.json").read_text(encoding="utf-8") == '{"a": 3}'
    if os.name != "nt":  # Windows has no POSIX modes
        assert stat.S_IMODE(os.stat(tmp_path / "cfg.json").st_mode) == 0o600
    assert any("Atomic replace is unavailable" in str(c) for c in mock_logger.warning.call_args_list)

    # Non-EXDEV OSError re-raises even when cleanup unlink fails
    with (
        patch.object(common_mod.os, "replace", side_effect=PermissionError("denied")),
        patch.object(common_mod.os, "unlink", side_effect=OSError("unlink failed")),
        pytest.raises(PermissionError),
    ):
        common_mod._atomic_secure_write("cfg.json", '{"a": 4}', backup=False)

    # Clean up any leftover .tmp files from the mocked unlink failures
    for p in tmp_path.glob("*.tmp"):
        p.unlink()


def test_default_access_code_file_path_bare_filename_and_prompt_helpers(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(common_mod, "_config_path", lambda: "config.json")
    assert common_mod._default_access_code_file_path("workshop") == os.path.abspath("bambu_access_code_workshop")

    assert common_mod._format_prompt_with_default("Enter IP") == "Enter IP: "
    assert common_mod._format_prompt_with_default("Enter IP", "10.0.0.1") == "Enter IP [default: 10.0.0.1]: "

    mock_log = MagicMock()
    answers = iter(["bad", "42"])

    def validator(val):
        if val != "42":
            raise ValueError("must be 42")
        return val

    result = common_mod._prompt_validated(
        "Number",
        validator,
        max_attempts=2,
        hint="Enter 42",
        prompt_fn=lambda _p, _a: next(answers),
        log=mock_log,
    )
    assert result == "42"
    assert any("Enter 42" in str(c) for c in mock_log.info.call_args_list)


def test_build_setup_config_invalid_serial_raises():
    with pytest.raises(ValueError, match="Invalid serial number"):
        common_mod._build_setup_config("10.0.0.1", "BAD SERIAL!", "P1S", "0.4", access_code="12345678")


def test_merge_with_existing_non_dict_json(tmp_path):
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("[1, 2, 3]", encoding="utf-8")
    merged = common_mod._merge_with_existing({"printer_ip": "10.0.0.1"}, path=str(cfg_path))
    assert merged == {"printer_ip": "10.0.0.1"}


def test_merge_profile_with_existing_edge_cases(tmp_path):
    # 1. Non-dict existing JSON -> treated as empty
    cfg_path = tmp_path / "config.json"
    cfg_path.write_text("[]", encoding="utf-8")
    fresh = common_mod._merge_profile_with_existing(
        {"printer_ip": "10.0.0.1", "serial": "SN1", "model": "P1S"},
        "workshop",
        path=str(cfg_path),
    )
    assert fresh["default_printer"] == "workshop"
    assert fresh["printers"]["workshop"]["serial"] == "SN1"

    # 2. Corrupt JSON -> warns and starts fresh
    cfg_path.write_text("{corrupt", encoding="utf-8")
    with patch.object(common_mod, "logger") as mock_logger:
        corrupt_merged = common_mod._merge_profile_with_existing(
            {"printer_ip": "10.0.0.1", "serial": "SN1"},
            "workshop",
            path=str(cfg_path),
        )
    assert corrupt_merged["printers"]["workshop"]["serial"] == "SN1"
    assert any("could not be preserved" in str(c) for c in mock_logger.warning.call_args_list)

    # 3. Existing multi-printer config: stale default_printer, re-running existing profile preserves unmanaged key
    cfg_path.write_text(
        json.dumps(
            {
                "default_printer": "deleted",
                "printers": {
                    "workshop": {
                        "printer_ip": "10.0.0.1",
                        "serial": "NEW",
                        "insecure_tls": True,
                        "camera_port": "127.0.0.1:1985:1984",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rerun = common_mod._merge_profile_with_existing(
        {"printer_ip": "10.0.0.2", "serial": "NEW", "orca_slicer": None},
        "workshop",
        path=str(cfg_path),
    )
    assert rerun["default_printer"] == "workshop"
    assert rerun["printers"]["workshop"]["serial"] == "NEW"
    assert rerun["printers"]["workshop"]["camera_port"] == "127.0.0.1:1985:1984"
    assert "insecure_tls" not in rerun["printers"]["workshop"]
    assert "orca_slicer" not in rerun

    # 4. Flat config upgrade for printer_name="default" preserves unmanaged profile keys
    cfg_path.write_text(
        json.dumps({"printer_ip": "10.0.0.1", "serial": "NEWDEFAULT", "camera_port": "127.0.0.1:1986:1984"}),
        encoding="utf-8",
    )
    upgraded = common_mod._merge_profile_with_existing(
        {"printer_ip": "10.0.0.3", "serial": "NEWDEFAULT", "orca_slicer": None},
        "default",
        path=str(cfg_path),
    )
    assert upgraded["default_printer"] == "default"
    assert upgraded["printers"]["default"]["serial"] == "NEWDEFAULT"
    assert upgraded["printers"]["default"]["camera_port"] == "127.0.0.1:1986:1984"
    assert "orca_slicer" not in upgraded

    # 5. Flat config upgrade for a new named profile preserves existing printer as "default"
    upgraded_named = common_mod._merge_profile_with_existing(
        {"printer_ip": "10.0.0.4", "serial": "SNSTUDIO"},
        "studio",
        path=str(cfg_path),
    )
    assert upgraded_named["default_printer"] == "default"
    assert upgraded_named["printers"]["default"]["serial"] == "NEWDEFAULT"
    assert upgraded_named["printers"]["studio"]["serial"] == "SNSTUDIO"


def test_write_setup_config_auto_targets_multi_printer_and_win32_warning(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    new_cfg = common_mod._build_setup_config("10.0.0.9", "SN9", "P1S", "0.4", access_code="11223344")

    # Multi-printer with valid default_printer targets that profile when printer_name=None
    cfg_path.write_text(
        json.dumps({"default_printer": "studio", "printers": {"workshop": {}, "studio": {}}}),
        encoding="utf-8",
    )
    res_default = common_mod._write_setup_config(new_cfg)
    assert res_default["printer"] == "studio"

    # Multi-printer with 1 profile and no default_printer targets the sole profile
    cfg_path.write_text(json.dumps({"printers": {"solo": {}}}), encoding="utf-8")
    res_solo = common_mod._write_setup_config(new_cfg)
    assert res_solo["printer"] == "solo"

    # Multi-printer with >=2 profiles and no default_printer falls back to "default"
    cfg_path.write_text(json.dumps({"printers": {"a": {}, "b": {}}}), encoding="utf-8")
    with (
        patch.object(common_mod.sys, "platform", "win32"),
        patch.object(common_mod, "logger") as mock_logger,
    ):
        res_multi = common_mod._write_setup_config(new_cfg)
    assert res_multi["printer"] == "default"
    assert any("On Windows" in str(c) for c in mock_logger.warning.call_args_list)


def test_validate_setup_access_code_file_same_as_config_and_directory(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.json"
    monkeypatch.setattr(common_mod, "_config_path", lambda: str(cfg_path))
    args = Namespace(json=False)

    with pytest.raises(BambuError) as same_err:
        common_mod._validate_setup_access_code_file(args, str(cfg_path))
    assert same_err.value.exit_code == EXIT_CONFIG_ERROR
    assert "separate from config.json" in str(same_err.value)

    subdir = tmp_path / "code_dir"
    subdir.mkdir()
    with pytest.raises(BambuError) as dir_err:
        common_mod._validate_setup_access_code_file(args, str(subdir))
    assert dir_err.value.exit_code == EXIT_CONFIG_ERROR
    assert "directory, not a file" in str(dir_err.value)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("192.168.1.50", "192.168.1.50"),
        ("  10.0.0.2  ", "10.0.0.2"),
        ("fe80::1%eth0", "fe80::1%eth0"),
    ],
)
def test_validate_printer_ip_accepts_valid_addresses(raw, expected):
    assert wizard_mod._validate_printer_ip(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "not-an-ip",
        "999.999.999.999",
        "0.0.0.0",
        "::",
        "224.0.0.1",
        "ff02::1",
        "192.168.0.XXX",
        "192.168.1.5%eth0",
    ],
)
def test_validate_printer_ip_rejects_invalid_unspecified_and_multicast(raw):
    with pytest.raises(ValueError):
        wizard_mod._validate_printer_ip(raw)


@pytest.mark.parametrize(
    "bad_ip",
    [
        "not-an-ip",
        "999.999.999.999",
        "224.0.0.1",
        "::",
        "[::]",
        "[192.168.1.1]",
        "[::1]:8883",
        "fe80::1%",
        "[fe80::1%]",
        "192.168.1.5%eth0",
        ".",
        "printer.local..",
        "http://printer.local",
        "printer.local:8883",
    ],
)
def test_noninteractive_invalid_printer_ip_rejected(tmp_path, bad_ip):
    cfg = tmp_path / "config.json"
    args = Namespace(
        printer_ip=bad_ip,
        serial="SNVALID001",
        access_code="12345678",
        access_code_env=None,
        access_code_file=None,
        model="P1P",
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        pytest.raises(BambuError) as cm,
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    assert cm.value.exit_code == EXIT_CONFIG_ERROR
    assert not cfg.exists()


@pytest.mark.parametrize(
    ("raw_address", "expected_saved"),
    [
        ("printer.local", "printer.local"),
        ("printer.lan", "printer.lan"),
        ("my_printer.lan", "my_printer.lan"),
        ("printer.local.", "printer.local."),
        ("[::1]", "::1"),
        ("[fe80::1%eth0]", "fe80::1%eth0"),
    ],
)
def test_noninteractive_accepts_mdns_and_lan_hostnames(tmp_path, raw_address, expected_saved):
    cfg = tmp_path / "config.json"
    args = Namespace(
        printer_ip=raw_address,
        serial="SNHOST001",
        access_code="12345678",
        access_code_env=None,
        access_code_file=None,
        model="P1P",
        nozzle="0.4",
        orca_slicer="/bin/true",
        profiles_dir=str(tmp_path),
        cert_fingerprint=None,
        insecure_tls=False,
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == expected_saved


def test_noninteractive_update_mode_preserves_inherited_single_label_hostname(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    code = tmp_path / "access_code"
    code.write_text("12345678\n", encoding="utf-8")
    cfg.write_text(
        json.dumps(
            {
                "printer_ip": "bambu-p1s",
                "serial": "SNHOST002",
                "model": "P1S",
                "nozzle": "0.4",
                "access_code_file": str(code),
                "orca_slicer": "/bin/true",
                "profiles_dir": str(tmp_path),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("PLATE_NEW_CODE", "87654321")
    args = Namespace(
        printer_ip=None,
        serial=None,
        access_code=None,
        access_code_env="PLATE_NEW_CODE",
        access_code_file=None,
        model=None,
        nozzle=None,
        orca_slicer=None,
        profiles_dir=None,
        cert_fingerprint=None,
        insecure_tls=False,
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == "bambu-p1s"
    assert code.read_text(encoding="utf-8").strip() == "87654321"


def test_noninteractive_access_code_file_oserror_and_placeholder(tmp_path):
    cfg = tmp_path / "config.json"
    code = tmp_path / "access_code"
    code.write_text("YOUR_ACCESS_CODE\n", encoding="utf-8")
    args = Namespace(
        printer_ip="10.0.0.5",
        serial="SNVALID002",
        access_code=None,
        access_code_env=None,
        access_code_file=str(code),
        model="P1P",
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
    ):
        with pytest.raises(BambuError) as placeholder_err:
            wizard_mod._cmd_setup_noninteractive(args)
        assert placeholder_err.value.exit_code == EXIT_CONFIG_ERROR
        assert "real access_code" in str(placeholder_err.value)

        real_open = open

        def fail_on_code_open(path, *a, **kw):
            if os.path.abspath(str(path)) == os.path.abspath(str(code)):
                raise PermissionError(errno.EACCES, "Permission denied")
            return real_open(path, *a, **kw)

        with patch("builtins.open", side_effect=fail_on_code_open), pytest.raises(BambuError) as os_err:
            wizard_mod._cmd_setup_noninteractive(args)
        assert os_err.value.exit_code == EXIT_CONFIG_ERROR
        assert "could not be read" in str(os_err.value)


@pytest.mark.parametrize("bad_file_field", [123, ["x"], "   ", None])
def test_noninteractive_inline_access_code_inheritance_ignores_invalid_file_field(tmp_path, bad_file_field):
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "printer_ip": "10.0.0.10",
                "serial": "SNINLINE01",
                "model": "P1S",
                "nozzle": "0.4",
                "access_code": "11223344",
                "access_code_file": bad_file_field,
                "orca_slicer": "/bin/true",
                "profiles_dir": str(tmp_path),
            }
        ),
        encoding="utf-8",
    )
    args = Namespace(
        printer_ip="10.0.0.99",
        serial=None,
        access_code=None,
        access_code_env=None,
        access_code_file=None,
        model=None,
        nozzle=None,
        orca_slicer=None,
        profiles_dir=None,
        cert_fingerprint=None,
        insecure_tls=False,
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
    ):
        wizard_mod._cmd_setup_noninteractive(args)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == "10.0.0.99"
    assert saved["access_code"] == "11223344"
    assert "access_code_file" not in saved


@pytest.mark.parametrize(
    ("service_name", "expected_serial", "expected_model"),
    [
        ("BBLP-H2DPRO-SN123._bblp._tcp.local.", "SN123", "H2DPRO"),
        ("BBLP-H2DP-SN123._bblp._tcp.local.", "SN123", "H2DPRO"),
        ("BBLP-H2D-PRO-SN123._bblp._tcp.local.", "SN123", "H2DPRO"),
        ("BBLP-H2DP._bblp._tcp.local.", "YOUR_SERIAL", "H2DPRO"),
        ("BBLP-H2D-PRO._bblp._tcp.local.", "YOUR_SERIAL", "H2DPRO"),
        ("BBLP-H2D-SN123._bblp._tcp.local.", "SN123", "H2D"),
    ],
)
def test_parse_mdns_identity_h2dpro_variants(service_name, expected_serial, expected_model):
    serial, model = wizard_mod._parse_mdns_printer_identity(service_name)
    assert serial == expected_serial
    assert model == expected_model


def test_resolve_existing_profile_and_load_existing_access_code_recovery(tmp_path):
    flat = {"printer_ip": "10.0.0.1", "serial": "SNFLAT"}
    assert wizard_mod._resolve_existing_profile(flat) == (None, flat)
    assert wizard_mod._resolve_existing_profile(flat, "default") == ("default", flat)
    assert wizard_mod._resolve_existing_profile(flat, "other") == ("other", {})

    multi = {
        "default_printer": "beta",
        "printers": {"alpha": {"serial": "SNA"}, "beta": {"serial": "SNB"}},
    }
    assert wizard_mod._resolve_existing_profile(multi) == ("beta", {"serial": "SNB"})
    assert wizard_mod._resolve_existing_profile(multi, "alpha") == ("alpha", {"serial": "SNA"})

    solo = {"printers": {"only": {"serial": "SNONLY"}}}
    assert wizard_mod._resolve_existing_profile(solo) == ("only", {"serial": "SNONLY"})

    no_default = {"printers": {"alpha": {"serial": "SNA"}, "beta": {"serial": "SNB"}}}
    assert wizard_mod._resolve_existing_profile(no_default) == (None, {})

    # _load_existing_access_code error recovery
    assert wizard_mod._load_existing_access_code("not-a-dict") is None
    assert wizard_mod._load_existing_access_code({"access_code_file": str(tmp_path / "missing")}) is None

    placeholder_file = tmp_path / "placeholder"
    placeholder_file.write_text("YOUR_ACCESS_CODE\n", encoding="utf-8")
    assert (
        wizard_mod._load_existing_access_code({"access_code_file": str(placeholder_file), "access_code": "FALLBACK9"})
        == "FALLBACK9"
    )
    assert (
        wizard_mod._load_existing_access_code(
            {"access_code_file": str(tmp_path / "missing"), "access_code": "FALLBACK9"}
        )
        == "FALLBACK9"
    )
    assert wizard_mod._load_existing_access_code({"access_code_file": "   ", "access_code": "ACCESS_CODE"}) is None


def test_interactive_discovery_ignores_get_service_info_exception(tmp_path):
    cfg = tmp_path / "config.json"
    args = Namespace(json=False, scan_timeout=0.01)

    def fake_sb(zc, type_, listener):
        good_info = MagicMock()
        good_info.parsed_addresses = lambda: ["192.168.1.50"]
        zc.get_service_info.side_effect = [RuntimeError("malformed packet"), good_info]
        listener.add_service(zc, type_, "BBLP-P1S-BAD._bblp._tcp.local.")
        listener.add_service(zc, type_, "BBLP-P1S-01P00A123._bblp._tcp.local.")

    # Confirm lone discovered printer, accept detected model default (P1S), then nozzle
    prompts = iter(["", "", "0.4"])
    with (
        patch("zeroconf.Zeroconf"),
        patch("zeroconf.ServiceBrowser", side_effect=fake_sb),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda _msg, _a=None: next(prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value="12345678"),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        wizard_mod._cmd_setup_interactive(args)

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == "192.168.1.50"
    assert saved["serial"] == "01P00A123"


def test_interactive_multi_printer_without_default_requires_profile_name(tmp_path):
    cfg = tmp_path / "config.json"
    multi_cfg = {
        "printers": {
            "alpha": {"printer_ip": "192.168.1.10", "serial": "SNA", "model": "P1S", "nozzle": "0.4"},
            "beta": {"printer_ip": "192.168.1.11", "serial": "SNB", "model": "P1P", "nozzle": "0.4"},
        }
    }
    cfg.write_text(json.dumps(multi_cfg), encoding="utf-8")
    args = Namespace(json=False, manual=True)

    # 3 blank profile name attempts abort instead of creating a brand-new "default" profile
    blank_prompts = iter(["192.168.1.20", "SNC001", "P1S", "0.4", "", "  ", ""])
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda _msg, _a=None: next(blank_prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value="12345678"),
        pytest.raises(BambuError) as cm,
    ):
        wizard_mod._cmd_setup_interactive(args)
    assert cm.value.exit_code == EXIT_CONFIG_ERROR
    assert set(json.loads(cfg.read_text(encoding="utf-8"))["printers"]) == {"alpha", "beta"}

    # Providing an explicit name after a blank attempt saves under that name
    retry_prompts = iter(["192.168.1.20", "SNC001", "P1S", "0.4", "", "gamma"])
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda _msg, _a=None: next(retry_prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value="12345678"),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        wizard_mod._cmd_setup_interactive(args)
    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert "default" not in saved["printers"]
    assert saved["printers"]["gamma"]["serial"] == "SNC001"


def test_wizard_hostname_address_slicer_warn_and_noninteractive_value_error(tmp_path):
    assert wizard_mod._is_valid_printer_hostname("") is False
    assert wizard_mod._is_valid_printer_hostname(None) is False

    with pytest.raises(ValueError, match="required"):
        wizard_mod._validate_printer_address("   ")
    with pytest.raises(ValueError, match="placeholder"):
        wizard_mod._validate_printer_address("192.168.0.XXX")

    with patch.object(wizard_mod, "logger") as mock_logger:
        wizard_mod._warn_if_slicer_missing(None, "/tmp/profiles", printer_model="P1S")
    assert any("OrcaSlicer was not found" in str(c) for c in mock_logger.warning.call_args_list)

    cfg = tmp_path / "config.json"
    bad_model_args = Namespace(
        printer_ip="10.0.0.5",
        serial="SN123456",
        access_code="12345678",
        access_code_env=None,
        access_code_file=None,
        model="UNKNOWN_MODEL",
        nozzle="0.4",
        orca_slicer="/bin/true",
        profiles_dir=str(tmp_path),
        cert_fingerprint=None,
        insecure_tls=False,
        json=False,
    )
    with (
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        pytest.raises(BambuError) as exc,
    ):
        wizard_mod._cmd_setup_noninteractive(bad_model_args)
    assert exc.value.exit_code == EXIT_CONFIG_ERROR


def test_interactive_invalid_printer_name_and_invalid_existing_defaults(tmp_path):
    with (
        patch.object(wizard_mod, "logger") as mock_logger,
        pytest.raises(BambuError) as bad_name_exc,
    ):
        wizard_mod._cmd_setup_interactive(Namespace(printer="../bad", json=False))
    assert bad_name_exc.value.exit_code == EXIT_CONFIG_ERROR
    assert mock_logger.error.called

    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "printers": {
                    "workshop": {
                        "printer_ip": "not-an-ip",
                        "serial": "BAD SERIAL!",
                        "model": "P1S",
                        "nozzle": "0.4",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    prompts = iter(["192.168.1.88", "01P00A999", "P1S", "0.4"])
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda _msg, _a=None: next(prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value="12345678"),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        wizard_mod._cmd_setup_interactive(Namespace(printer="workshop", json=False, manual=True))

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printers"]["workshop"]["printer_ip"] == "192.168.1.88"
    assert saved["printers"]["workshop"]["serial"] == "01P00A999"


def test_interactive_discovery_skips_no_address_duplicates_callbacks_and_cleanup_errors(tmp_path):
    cfg = tmp_path / "config.json"
    args = Namespace(json=False, scan_timeout=0.01)

    zc_inst = MagicMock()
    zc_inst.close.side_effect = RuntimeError("close failed")
    browser_inst = MagicMock()
    browser_inst.cancel.side_effect = RuntimeError("cancel failed")

    def fake_sb(zc, type_, listener):
        no_addr_info = MagicMock()
        no_addr_info.parsed_addresses = lambda: []
        no_addr_info.addresses = []
        good_info = MagicMock()
        good_info.parsed_addresses = lambda: ["192.168.1.50"]
        zc.get_service_info.side_effect = [no_addr_info, good_info, good_info]

        listener.add_service(zc, type_, "BBLP-P1S-NOIP._bblp._tcp.local.")
        listener.add_service(zc, type_, "BBLP-P1S-01P00A123._bblp._tcp.local.")
        listener.add_service(zc, type_, "BBLP-P1S-01P00A123._bblp._tcp.local.")
        listener.update_service(zc, type_, "BBLP-P1S-01P00A123._bblp._tcp.local.")
        listener.remove_service(zc, type_, "BBLP-P1S-01P00A123._bblp._tcp.local.")
        return browser_inst

    prompts = iter(["", "", "0.4"])
    with (
        patch("zeroconf.Zeroconf", return_value=zc_inst),
        patch("zeroconf.ServiceBrowser", side_effect=fake_sb),
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda _msg, _a=None: next(prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value="12345678"),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        wizard_mod._cmd_setup_interactive(args)

    saved = json.loads(cfg.read_text(encoding="utf-8"))
    assert saved["printer_ip"] == "192.168.1.50"
    assert saved["serial"] == "01P00A123"
    browser_inst.cancel.assert_called_once()
    zc_inst.close.assert_called_once()
