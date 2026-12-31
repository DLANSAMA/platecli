"""Guided setup path coverage with fully mocked I/O (no TTY/network)."""

from __future__ import annotations

import json
import sys
from argparse import Namespace
from unittest.mock import MagicMock, patch

import pytest
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.setup_cmd import common as common_mod  # noqa: E402
from bambu_cli.setup_cmd import wizard as wizard_mod  # noqa: E402

def test_cmd_setup_routes_noninteractive(tmp_path):
    cfg = tmp_path / "config.json"
    code = tmp_path / "ac"
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    args = Namespace(
        printer_ip="10.0.0.8",
        serial="SN1234567890ABC",
        access_code="11223344",
        access_code_file=str(code),
        access_code_env=None,
        config=str(cfg),
        model="P1P",
        nozzle="0.4",
        orca_slicer="/bin/true",
        profiles_dir=str(profiles),
        json=True,
        cert_fingerprint=None,
        insecure_tls=False,
        migrate_access_code=False,
    )
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
    ):
        # Noninteractive fields present → should write config (not enter guided TTY).
        wizard_mod._cmd_setup(args)
    assert cfg.is_file()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "10.0.0.8"
    assert data["serial"] == "SN1234567890ABC"

def test_build_setup_config_helper():
    cfg = common_mod._build_setup_config(
        ip="10.0.0.1",
        serial="SN1",
        model="P1S",
        nozzle="0.4",
        access_code="1234",
        access_code_file=None,
        orca_slicer="/bin/true",
        profiles_dir="/tmp",
        cert_fingerprint=None,
        insecure_tls=False,
    )
    assert cfg["printer_ip"] == "10.0.0.1"
    assert cfg["serial"] == "SN1"

def test_normalize_model_nozzle():
    assert common_mod._normalize_model("p1s", "P1P") == "P1S"
    assert common_mod._normalize_nozzle("0.4") == "0.4"

def test_write_setup_config(tmp_path):
    cfg_path = tmp_path / "config.json"
    code_path = tmp_path / "code"
    config = {
        "printer_ip": "10.0.0.2",
        "serial": "S",
        "access_code_file": str(code_path),
        "model": "P1P",
        "nozzle": "0.4",
    }
    with patch.object(common_mod, "_config_path", return_value=str(cfg_path)):
        common_mod._write_setup_config(config, access_code_file_secret="SECRET")
    assert cfg_path.is_file()
    assert code_path.is_file()
    assert code_path.read_text(encoding="utf-8").strip() == "SECRET"

def test_guided_setup_manual_path(tmp_path, monkeypatch):
    """When zeroconf is unavailable, guided setup falls back to manual prompts."""
    cfg = tmp_path / "config.json"
    answers = iter(
        [
            "192.168.1.40",
            "01P00ATESTSERIAL",
            "87654321",
            "P1S",
            "0.4",
            "",  # orca default
            "",  # profiles default
            "n",  # no pin
        ]
    )

    def fake_prompt(msg, args=None, default=None):
        try:
            return next(answers)
        except StopIteration:
            return default or ""

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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
    import builtins

    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name == "zeroconf" or (isinstance(name, str) and name.startswith("zeroconf.")):
            raise ImportError("no zc")
        return real_import(name, *a, **k)

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(common_mod, "_prompt_text", side_effect=fake_prompt),
        patch("builtins.__import__", side_effect=guarded),
    ):
        raised = None
        try:
            wizard_mod._cmd_setup(args)
        except BambuError as exc:
            raised = exc
    # Either wrote config or raised a structured error — not a silent pass.
    if cfg.is_file():
        data = json.loads(cfg.read_text(encoding="utf-8"))
        assert data.get("printer_ip") == "192.168.1.40"
    else:
        assert raised is not None, "guided setup neither wrote config nor raised"

class MockServiceInfo:
    def __init__(self, ip):
        self.ip = ip

    def parsed_addresses(self):
        return [self.ip]

class MockZeroconf:
    def __init__(self, services):
        self.services = services
        self.closed = False

    def get_service_info(self, type_, name):
        for s_name, s_ip in self.services:
            if s_name == name:
                return MockServiceInfo(s_ip)
        return None

    def close(self):
        self.closed = True

def create_mock_zeroconf(services):
    return lambda: MockZeroconf(services)

def mock_service_browser(services):
    def init(zc, type_, listener):
        for name, _ip in services:
            listener.add_service(zc, type_, name)
        return MagicMock()

    return init

def test_guided_setup_mdns_one_printer(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    answers = iter(
        [
            "",  # use this printer? (default yes)
            "87654321",  # access code
            "",  # confirm model
            "",  # confirm nozzle
            "",  # access code file (empty to use secret prompt)
        ]
    )

    def fake_prompt(msg, args=None, default=None):
        try:
            return next(answers)
        except StopIteration:
            return default or ""

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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

    services = [("BBLP-P1P-01P00A123._bblp._tcp.local.", "10.0.0.50")]

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        import builtins

        real_import = builtins.__import__

        def guarded(name, *a, **k):
            if name == "zeroconf":
                mock_zc_module = MagicMock()
                mock_zc_module.Zeroconf = create_mock_zeroconf(services)
                mock_zc_module.ServiceBrowser = mock_service_browser(services)
                return mock_zc_module
            return real_import(name, *a, **k)

        with patch("builtins.__import__", side_effect=guarded):
            wizard_mod._cmd_setup(args)

    assert cfg.is_file()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "10.0.0.50"
    assert data["serial"] == "01P00A123"
    assert data["model"] == "P1P"


def test_guided_setup_warns_when_orca_missing_and_omits_fake_defaults(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    answers = iter(["", "87654321", "", ""])

    def fake_prompt(msg, args=None, default=None):
        return next(answers, default or "")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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
    services = [("BBLP-P1P-01P00A123._bblp._tcp.local.", "10.0.0.50")]

    import builtins

    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name == "zeroconf":
            mock_zc_module = MagicMock()
            mock_zc_module.Zeroconf = create_mock_zeroconf(services)
            mock_zc_module.ServiceBrowser = mock_service_browser(services)
            return mock_zc_module
        return real_import(name, *a, **k)

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
        patch("bambu_cli.config.detect_orca_slicer", return_value=None),
        patch("bambu_cli.config.detect_profiles_dir", return_value=None),
        patch.object(wizard_mod, "logger") as mock_logger,
        patch("builtins.__import__", side_effect=guarded),
    ):
        wizard_mod._cmd_setup(args)

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert "orca_slicer" not in data
    assert "profiles_dir" not in data
    warnings = [call[0][0] for call in mock_logger.warning.call_args_list]
    assert any("OrcaSlicer" in msg and "plate setup" in msg for msg in warnings)
    assert any("Pre-sliced" in msg for msg in warnings)


def test_guided_setup_saves_detected_orca_paths_without_warning(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    answers = iter(["", "87654321", "", ""])

    def fake_prompt(msg, args=None, default=None):
        return next(answers, default or "")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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
    services = [("BBLP-P1P-01P00A123._bblp._tcp.local.", "10.0.0.50")]

    import builtins

    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name == "zeroconf":
            mock_zc_module = MagicMock()
            mock_zc_module.Zeroconf = create_mock_zeroconf(services)
            mock_zc_module.ServiceBrowser = mock_service_browser(services)
            return mock_zc_module
        return real_import(name, *a, **k)

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
        patch("bambu_cli.config.detect_orca_slicer", return_value="/real/orca"),
        patch("bambu_cli.config.detect_profiles_dir", return_value="/real/profiles"),
        patch.object(wizard_mod, "logger") as mock_logger,
        patch("builtins.__import__", side_effect=guarded),
    ):
        wizard_mod._cmd_setup(args)

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["orca_slicer"] == "/real/orca"
    assert data["profiles_dir"] == "/real/profiles"
    warnings = [call[0][0] for call in mock_logger.warning.call_args_list]
    assert not any("OrcaSlicer" in msg for msg in warnings)

def test_guided_setup_mdns_multiple_printers(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    answers = iter(
        [
            "1",  # choice: index 1 (the second printer)
            "11223344",  # access code
            "",  # confirm model
            "",  # confirm nozzle
            "",  # access code file
        ]
    )

    def fake_prompt(msg, args=None, default=None):
        try:
            return next(answers)
        except StopIteration:
            return default or ""

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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
        ("BBLP-X1C-00M00A000._bblp._tcp.local.", "10.0.0.60"),
        ("BBLP-A1-03000A111._bblp._tcp.local.", "10.0.0.70"),
    ]

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="dd:ee:ff"),
    ):
        import builtins

        real_import = builtins.__import__

        def guarded(name, *a, **k):
            if name == "zeroconf":
                mock_zc_module = MagicMock()
                mock_zc_module.Zeroconf = create_mock_zeroconf(services)
                mock_zc_module.ServiceBrowser = mock_service_browser(services)
                return mock_zc_module
            return real_import(name, *a, **k)

        with patch("builtins.__import__", side_effect=guarded):
            wizard_mod._cmd_setup(args)

    assert cfg.is_file()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "10.0.0.70"
    assert data["serial"] == "03000A111"
    assert data["model"] == "A1"

def test_guided_setup_mdns_no_printers(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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

    services = []

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", return_value="n") as mock_prompt,
    ):
        import builtins

        real_import = builtins.__import__

        def guarded(name, *a, **k):
            if name == "zeroconf":
                mock_zc_module = MagicMock()
                mock_zc_module.Zeroconf = create_mock_zeroconf(services)
                mock_zc_module.ServiceBrowser = mock_service_browser(services)
                return mock_zc_module
            return real_import(name, *a, **k)

        with patch("builtins.__import__", side_effect=guarded):
            raised = None
            try:
                wizard_mod._cmd_setup(args)
            except BambuError as exc:
                raised = exc

    assert raised is not None
    assert raised.exit_code == 2  # EXIT_NETWORK_ERROR
    mock_prompt.assert_called_once_with(
        "Would you like to perform a manual configuration instead? [Y/n]: ", args
    )

def test_guided_setup_mdns_discovery_error(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    answers = iter(
        [
            "192.168.1.100",  # manual IP fallback
            "03000A222",  # manual Serial fallback
            "12341234",  # access code
            "A1 mini",  # printer model: nothing detected on the manual path, so no default
            "",  # confirm nozzle
            "",  # access code file
        ]
    )

    def fake_prompt(msg, args=None, default=None):
        try:
            return next(answers)
        except StopIteration:
            return default or ""

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value=None),
    ):
        import builtins

        real_import = builtins.__import__

        def guarded(name, *a, **k):
            if name == "zeroconf":
                mock_zc_module = MagicMock()

                # raise exception to trigger manual fallback block
                def failing_zc(*args, **kwargs):
                    raise Exception("simulated mDNS failure")

                mock_zc_module.Zeroconf = failing_zc
                return mock_zc_module
            return real_import(name, *a, **k)

        with patch("builtins.__import__", side_effect=guarded):
            wizard_mod._cmd_setup(args)

    assert cfg.is_file()
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "192.168.1.100"
    assert data["serial"] == "03000A222"


def test_guided_setup_mdns_choice_retries_and_recovers(tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    answers = iter(["abc", "9", "1", "11223344", "", ""])

    def fake_prompt(msg, args=None, default=None):
        return next(answers, default or "")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(json=False, migrate_access_code=False, scan_timeout=0.01, config=str(cfg))
    services = [
        ("BBLP-X1C-00M00A000._bblp._tcp.local.", "10.0.0.60"),
        ("BBLP-A1-03000A111._bblp._tcp.local.", "10.0.0.70"),
    ]

    import builtins

    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name == "zeroconf":
            mock_zc_module = MagicMock()
            mock_zc_module.Zeroconf = create_mock_zeroconf(services)
            mock_zc_module.ServiceBrowser = mock_service_browser(services)
            return mock_zc_module
        return real_import(name, *a, **k)

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="dd:ee:ff"),
        patch("builtins.__import__", side_effect=guarded),
    ):
        wizard_mod._cmd_setup(args)

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "10.0.0.70"
    assert data["serial"] == "03000A111"


def test_guided_setup_manual_ip_and_serial_validate_immediately(tmp_path, monkeypatch):
    """Invalid serial fails at the serial prompt before access code, model, nozzle, or TLS probe run."""
    cfg = tmp_path / "config.json"
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(json=False, manual=True, config=str(cfg))

    # Two bad IPs then valid IP, followed by 3 invalid serials (blank, placeholder, bad chars).
    prompts = iter(["not-an-ip", "PRINTER_IP", "192.168.1.42", "", "YOUR_SERIAL", "BAD SERIAL!"])
    mock_secret = MagicMock(return_value="12345678")
    mock_probe = MagicMock(return_value="aa:bb:cc")

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda msg, a=None: next(prompts)),
        patch.object(wizard_mod, "_prompt_secret", mock_secret),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", mock_probe),
    ):
        raised = None
        try:
            wizard_mod._cmd_setup(args)
        except BambuError as exc:
            raised = exc

    assert raised is not None
    assert raised.exit_code == 1
    assert not cfg.exists()
    mock_secret.assert_not_called()
    mock_probe.assert_not_called()


def test_guided_setup_nozzle_and_profile_name_retry_loop(tmp_path, monkeypatch):
    """Invalid nozzle size re-prompts instead of silently falling back to 0.4; invalid profile name retries."""
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "printer_ip": "192.168.1.10",
                "serial": "01P00AOLD",
                "model": "P1P",
                "nozzle": "0.4",
                "access_code": "11112222",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(json=False, manual=True, config=str(cfg))

    # New printer IP + serial, model, 2 invalid nozzles then 0.6, 2 invalid profile names then 'workshop'
    prompts = iter(
        [
            "192.168.1.99",
            "01P00ANEW",
            "P1S",
            "0.5",
            "bad",
            "0.6",
            "bad name!",
            "../oops",
            "workshop",
        ]
    )

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda msg, a=None: next(prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value="87654321"),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="11:22:33"),
    ):
        wizard_mod._cmd_setup(args)

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert "printers" in data
    assert data["printers"]["workshop"]["nozzle"] == "0.6"
    assert data["printers"]["workshop"]["printer_ip"] == "192.168.1.99"


def test_guided_setup_rerun_prefills_defaults_and_keeps_existing_secret(tmp_path, monkeypatch):
    """Re-running setup pre-fills saved values and preserves unchanged fields on Enter without logging the secret."""
    cfg = tmp_path / "config.json"
    secret_file = tmp_path / "access_code"
    secret_file.write_text("KEEPME99\n", encoding="utf-8")
    cfg.write_text(
        json.dumps(
            {
                "printer_ip": "192.168.1.50",
                "serial": "01P00A123",
                "model": "P1S",
                "nozzle": "0.6",
                "access_code_file": str(secret_file),
                "cert_fingerprint": "aa:bb:cc",
                "orca_slicer": "/opt/orca",
                "profiles_dir": "/opt/profiles",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(json=False, manual=True, config=str(cfg))

    asked_text = []
    asked_secret = []
    # Only change IP; press Enter for serial, model, nozzle, profile name, and access code file.
    text_answers = iter(["192.168.1.88", "", "", "", "", ""])

    def fake_text(msg, a=None):
        asked_text.append(msg)
        return next(text_answers)

    def fake_secret(msg, a=None):
        asked_secret.append(msg)
        return ""

    mock_logger = MagicMock()
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "logger", mock_logger),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_text),
        patch.object(wizard_mod, "_prompt_secret", side_effect=fake_secret),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
    ):
        wizard_mod._cmd_setup(args)

    assert "[default: 192.168.1.50]" in asked_text[0]
    assert "[default: 01P00A123]" in asked_text[1]
    assert "[default: P1S]" in asked_text[2]
    assert "[default: 0.6]" in asked_text[3]
    assert "keep existing" in asked_secret[0].lower()
    assert "KEEPME99" not in asked_secret[0]

    logged = " ".join(str(c.args[0]) for c in mock_logger.method_calls if c.args)
    assert "KEEPME99" not in logged
    assert "Trust-on-first-use" not in logged
    assert "Confirm the fingerprint on the printer" not in logged
    assert "unexpected network changes" in logged

    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "192.168.1.88"
    assert data["serial"] == "01P00A123"
    assert data["model"] == "P1S"
    assert data["nozzle"] == "0.6"
    assert data["access_code_file"] == str(secret_file)
    assert secret_file.read_text(encoding="utf-8").strip() == "KEEPME99"
    assert data["cert_fingerprint"] == "aa:bb:cc"


def test_guided_setup_tls_fingerprint_change_requires_confirmation(tmp_path, monkeypatch):
    """When an existing printer's TLS fingerprint changes, warn and require explicit confirmation."""
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "printer_ip": "192.168.1.50",
                "serial": "01P00A123",
                "model": "P1S",
                "nozzle": "0.4",
                "access_code": "12345678",
                "cert_fingerprint": "aa:bb:cc",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(json=False, manual=True, config=str(cfg))

    # Decline replacing changed fingerprint (default NO on Enter) -> aborts without saving
    decline_prompts = iter(["", "", "", "", "", ""])
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda msg, a=None: next(decline_prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value=""),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ff:ee:dd"),
    ):
        raised = None
        try:
            wizard_mod._cmd_setup(args)
        except BambuError as exc:
            raised = exc
    assert raised is not None
    assert raised.exit_code == 1
    assert json.loads(cfg.read_text(encoding="utf-8"))["cert_fingerprint"] == "aa:bb:cc"

    # Confirm replacing changed fingerprint ("y") -> updates fingerprint
    accept_prompts = iter(["", "", "", "", "", "y"])
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=lambda msg, a=None: next(accept_prompts)),
        patch.object(wizard_mod, "_prompt_secret", return_value=""),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="ff:ee:dd"),
    ):
        wizard_mod._cmd_setup(args)
    assert json.loads(cfg.read_text(encoding="utf-8"))["cert_fingerprint"] == "ff:ee:dd"


def test_write_setup_config_prints_plate_doctor_command(tmp_path):
    cfg_path = tmp_path / "config.json"
    config = {
        "printer_ip": "10.0.0.2",
        "serial": "SN123",
        "access_code": "12345678",
        "model": "P1P",
        "nozzle": "0.4",
    }
    mock_logger = MagicMock()
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg_path)),
        patch.object(common_mod, "logger", mock_logger),
    ):
        common_mod._write_setup_config(config)
    info_msgs = [c.args[0] for c in mock_logger.info.call_args_list if c.args]
    assert "Run 'plate doctor' to verify setup." in info_msgs

    mock_logger.reset_mock()
    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg_path)),
        patch.object(common_mod, "logger", mock_logger),
    ):
        common_mod._write_setup_config(config, printer_name="workshop")
    info_msgs = [c.args[0] for c in mock_logger.info.call_args_list if c.args]
    assert "Run 'plate doctor --printer workshop' to verify setup." in info_msgs


@pytest.mark.parametrize(
    "service_name",
    [
        "BBLP-P1S-._bblp._tcp.local.",
        "BBLP-P1S._bblp._tcp.local.",
    ],
)
def test_guided_setup_mdns_missing_serial_prompts_instead_of_saving_placeholder(service_name, tmp_path, monkeypatch):
    cfg = tmp_path / "config.json"
    # Missing-serial mDNS names yield ("YOUR_SERIAL", "P1S"); setup must prompt
    # via _prompt_validated (rejecting placeholder/blank) and never save "YOUR_SERIAL".
    answers = iter(
        [
            "",  # Use this printer? [Y/n]
            "YOUR_SERIAL",  # rejected by _validate_printer_serial
            "01P00A999888",  # valid serial entered by user
            "",  # confirm detected model P1S
            "",  # confirm nozzle 0.4
        ]
    )
    prompts_seen: list[str] = []

    def fake_prompt(msg, args=None, default=None):
        prompts_seen.append(msg)
        return next(answers, default or "")

    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    args = Namespace(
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
    services = [(service_name, "10.0.0.50")]

    import builtins

    real_import = builtins.__import__

    def guarded(name, *a, **k):
        if name == "zeroconf":
            mock_zc_module = MagicMock()
            mock_zc_module.Zeroconf = create_mock_zeroconf(services)
            mock_zc_module.ServiceBrowser = mock_service_browser(services)
            return mock_zc_module
        return real_import(name, *a, **k)

    with (
        patch.object(common_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_config_path", return_value=str(cfg)),
        patch.object(wizard_mod, "_prompt_text", side_effect=fake_prompt),
        patch.object(wizard_mod, "_prompt_secret", return_value="87654321"),
        patch.object(wizard_mod, "_prompt_access_code_file_path", return_value=None),
        patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa:bb:cc"),
        patch("builtins.__import__", side_effect=guarded),
    ):
        wizard_mod._cmd_setup_interactive(args)

    assert any("Enter Printer Serial Number" in msg for msg in prompts_seen)
    data = json.loads(cfg.read_text(encoding="utf-8"))
    assert data["printer_ip"] == "10.0.0.50"
    assert data["serial"] == "01P00A999888"
    assert data["serial"] != "YOUR_SERIAL"
    assert data["model"] == "P1S"
