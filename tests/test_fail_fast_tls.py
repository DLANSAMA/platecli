"""Structured fail-fast TLS and transport exception tests.

Covers:
- TLSError contract & tlspin.classify_tls_error classification
- FTPS upload/delete/list/storage_layout fail-fast on pin mismatch and 530 auth errors
- FTPS mid-transfer EOF-without-close-notify remote-size recovery preservation
- One-shot MQTT and MqttSession fail-fast on deterministic TLS errors
- CLI commands (upload, files, delete, status, light, pause, resume, stop, gcode)
  in both text and --json modes
- TUI StatusService.fetch inline capture and the active-print guard letting TLS errors through
"""

from __future__ import annotations

import argparse
import ftplib
import hashlib
import json
import ssl
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.constants import EXIT_NETWORK_ERROR
from bambu_cli.errors import AuthError, PrinterConnectionError, TLSError
from bambu_cli.printer import BambuPrinter
from bambu_cli.protocols import ftps as ftps_mod
from bambu_cli.protocols import mqtt_cmd, mqtt_tls
from bambu_cli.protocols.mqtt_session import MqttSession
from bambu_cli.tlspin import PinVerificationError, classify_tls_error, verify_cert_fingerprint
from tests.bambu_test_base import _test_printer

_DER = b"\x30\x82fake-der-for-fail-fast-tls"
_FP = hashlib.sha256(_DER).hexdigest()
_WRONG_FP = "ab" * 32


# ---------------------------------------------------------------------------
# 1. TLSError & tlspin classification
# ---------------------------------------------------------------------------


def test_tls_error_defaults_and_payload():
    exc = TLSError("pin mismatch", transport="ftps", reason="pin_mismatch")
    assert isinstance(exc, PrinterConnectionError)
    assert exc.exit_code == EXIT_NETWORK_ERROR
    assert exc.failed_step == "tls"
    assert exc.detail == {"transport": "ftps", "reason": "pin_mismatch"}
    assert exc.next_command == ["doctor"]

    payload = exc.to_error_payload("upload")
    assert payload["status"] == "error"
    assert payload["command"] == "upload"
    assert payload["exit_code"] == EXIT_NETWORK_ERROR
    assert payload["failed_step"] == "tls"
    assert payload["detail"] == {"transport": "ftps", "reason": "pin_mismatch"}
    assert payload["next_command"] == ["doctor"]


def test_classify_tls_error_deterministic_cases():
    # PinVerificationError from verify_cert_fingerprint
    with pytest.raises(PinVerificationError) as mismatch_exc:
        verify_cert_fingerprint(_DER, _WRONG_FP)
    assert isinstance(mismatch_exc.value, ssl.SSLError)
    err = classify_tls_error(mismatch_exc.value, transport="ftps")
    assert isinstance(err, TLSError)
    assert err.detail["transport"] == "ftps"
    assert err.detail["reason"] == "pin_mismatch"
    assert err.next_command == ["doctor"]
    assert "doctor" in str(err)

    # Missing pin
    with pytest.raises(PinVerificationError) as missing_exc:
        verify_cert_fingerprint(_DER, None)
    err = classify_tls_error(missing_exc.value, transport="mqtt")
    assert isinstance(err, TLSError)
    assert err.detail["reason"] == "missing_pin"

    # Malformed pin
    with pytest.raises(PinVerificationError) as malformed_exc:
        verify_cert_fingerprint(_DER, "not-a-sha256")
    err = classify_tls_error(malformed_exc.value, transport="mqtt")
    assert isinstance(err, TLSError)
    assert err.detail["reason"] == "malformed_pin"

    # Missing peer cert
    with pytest.raises(PinVerificationError) as peer_exc:
        verify_cert_fingerprint(None, _FP)
    err = classify_tls_error(peer_exc.value, transport="ftps")
    assert isinstance(err, TLSError)
    assert err.detail["reason"] == "missing_peer_cert"

    # SSLCertVerificationError is deterministic even when during_connect=False
    cert_err = ssl.SSLCertVerificationError(1, "self signed certificate")
    err = classify_tls_error(cert_err, transport="mqtt", during_connect=False)
    assert isinstance(err, TLSError)
    assert err.detail["reason"] == "cert_verify_failed"
    assert err.next_command == ["doctor"]

    # Handshake failure during connect is deterministic; mid-transfer is not
    hs_err = ssl.SSLError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
    err_connect = classify_tls_error(hs_err, transport="ftps", during_connect=True)
    assert isinstance(err_connect, TLSError)
    assert err_connect.detail["reason"] == "handshake_failed"
    assert classify_tls_error(hs_err, transport="ftps", during_connect=False) is None


def test_classify_tls_error_transient_cases_return_none():
    assert classify_tls_error(ssl.SSLEOFError("EOF occurred in violation of protocol"), transport="ftps") is None
    assert classify_tls_error(ssl.SSLError("EOF without close-notify"), transport="ftps", during_connect=False) is None
    assert classify_tls_error(ssl.SSLError("EOF without close-notify"), transport="ftps", during_connect=True) is None
    assert classify_tls_error(OSError("Connection reset by peer"), transport="ftps") is None


def test_create_raw_ftp_converts_pin_mismatch_to_tls_error():
    printer = _test_printer(cert_fingerprint=_WRONG_FP)
    fake_ftp = MagicMock()
    fake_ftp.connect.side_effect = PinVerificationError(
        f"Certificate fingerprint mismatch: expected {_WRONG_FP}, got {_FP}",
        reason="pin_mismatch",
    )
    with (
        patch.object(ftps_mod, "_resolve_ip", return_value="192.0.2.1"),
        patch.object(ftps_mod, "ImplicitFTPS", return_value=fake_ftp),
        pytest.raises(TLSError) as exc_info,
    ):
        ftps_mod._create_raw_ftp(printer, timeout=5)
    assert exc_info.value.detail["transport"] == "ftps"
    assert exc_info.value.detail["reason"] == "pin_mismatch"
    assert exc_info.value.next_command == ["doctor"]
    fake_ftp.close.assert_called_once()


def test_mqtt_connect_converts_cert_verify_error_to_tls_error():
    printer = _test_printer()
    fake_client = MagicMock()
    fake_client.connect.side_effect = ssl.SSLCertVerificationError(1, "self signed certificate")
    with (
        patch.object(mqtt_tls, "_resolve_ip", return_value="192.0.2.1"),
        pytest.raises(TLSError) as exc_info,
    ):
        mqtt_tls._mqtt_connect(printer, fake_client)
    assert exc_info.value.detail["transport"] == "mqtt"
    assert exc_info.value.detail["reason"] == "cert_verify_failed"
    assert exc_info.value.next_command == ["doctor"]


# ---------------------------------------------------------------------------
# 2. FTPS BambuPrinter fail-fast & mid-transfer recovery
# ---------------------------------------------------------------------------


def test_upload_file_pin_mismatch_fails_on_attempt_one_zero_sleeps_zero_size_probes(tmp_path):
    local_file = tmp_path / "model.3mf"
    local_file.write_bytes(b"hello world")

    printer = BambuPrinter("192.0.2.1", "SN1", "CODE", cert_fingerprint=_WRONG_FP)
    sleeps: list[float] = []
    connect_calls = 0

    def fail_connect(timeout=None):
        nonlocal connect_calls
        connect_calls += 1
        raise TLSError(
            "FTPS TLS certificate fingerprint mismatch",
            transport="ftps",
            reason="pin_mismatch",
        )

    with (
        patch.object(printer, "get_ftp_client", side_effect=fail_connect),
        patch.object(printer, "_probe_remote_size") as size_probe,
        pytest.raises(TLSError) as exc_info,
    ):
        printer.upload_file(str(local_file), "/model/model.3mf", sleep=sleeps.append)

    assert connect_calls == 1
    assert sleeps == []
    size_probe.assert_not_called()
    assert exc_info.value.detail["reason"] == "pin_mismatch"
    assert exc_info.value.next_command == ["doctor"]


def test_upload_file_raw_pin_error_on_data_channel_fails_fast(tmp_path):
    local_file = tmp_path / "model.3mf"
    local_file.write_bytes(b"hello world")

    printer = BambuPrinter("192.0.2.1", "SN1", "CODE", cert_fingerprint=_WRONG_FP)
    sleeps: list[float] = []
    ftp = MagicMock()
    ftp.storbinary.side_effect = PinVerificationError("Certificate fingerprint mismatch", reason="pin_mismatch")
    cm = MagicMock()
    cm.__enter__.return_value = ftp

    with (
        patch.object(printer, "get_ftp_client", return_value=cm) as get_ftp,
        patch.object(printer, "_probe_remote_size") as size_probe,
        pytest.raises(TLSError) as exc_info,
    ):
        printer.upload_file(str(local_file), "/model/model.3mf", sleep=sleeps.append)

    assert get_ftp.call_count == 1
    assert sleeps == []
    size_probe.assert_not_called()
    assert exc_info.value.detail["reason"] == "pin_mismatch"


def test_upload_file_eof_without_close_notify_keeps_remote_size_recovery(tmp_path):
    local_file = tmp_path / "model.3mf"
    payload = b"0123456789abcdef"
    local_file.write_bytes(payload)

    printer = BambuPrinter("192.0.2.1", "SN1", "CODE")
    ftp_transfer = MagicMock()
    ftp_transfer.storbinary.side_effect = ssl.SSLError("EOF without close-notify")
    ftp_probe = MagicMock()
    ftp_probe.size.return_value = len(payload)
    ftp_final = MagicMock()
    ftp_final.size.return_value = len(payload)

    cm_transfer = MagicMock()
    cm_transfer.__enter__.return_value = ftp_transfer
    cm_probe = MagicMock()
    cm_probe.__enter__.return_value = ftp_probe
    cm_final = MagicMock()
    cm_final.__enter__.return_value = ftp_final

    with patch.object(printer, "get_ftp_client", side_effect=[cm_transfer, cm_probe, cm_final]):
        ok = printer.upload_file(str(local_file), "/model/model.3mf", sleep=lambda _s: None)

    assert ok is True
    assert printer.last_size_verified is True
    ftp_final.rename.assert_called_once()


def test_upload_file_recovery_probe_cert_verify_error_raises_tls_error(tmp_path):
    local_file = tmp_path / "model.3mf"
    local_file.write_bytes(b"hello world")

    printer = BambuPrinter("192.0.2.1", "SN1", "CODE")
    ftp_transfer = MagicMock()
    ftp_transfer.storbinary.side_effect = OSError("connection reset")
    cm_transfer = MagicMock()
    cm_transfer.__enter__.return_value = ftp_transfer
    cm_transfer.__exit__.return_value = False

    sleeps: list[float] = []
    with (
        patch.object(
            printer,
            "get_ftp_client",
            side_effect=[cm_transfer, ssl.SSLCertVerificationError(1, "self signed certificate")],
        ),
        pytest.raises(TLSError) as exc_info,
    ):
        printer.upload_file(str(local_file), "/model/model.3mf", sleep=sleeps.append)

    assert exc_info.value.detail["transport"] == "ftps"
    assert exc_info.value.detail["reason"] == "cert_verify_failed"
    assert sleeps == []


def test_storage_layout_delete_and_list_fail_fast_on_tls_and_530():
    printer = BambuPrinter("192.0.2.1", "SN1", "CODE")
    pin_err = PinVerificationError("Certificate fingerprint mismatch", reason="pin_mismatch")

    with patch.object(printer, "get_ftp_client", side_effect=pin_err):
        with pytest.raises(TLSError) as exc_info:
            printer.storage_layout()
        assert exc_info.value.detail["reason"] == "pin_mismatch"

        with pytest.raises(TLSError):
            printer.list_files("/model/")

        with pytest.raises(TLSError):
            printer.delete_file("/model/a.3mf")

    with patch.object(printer, "get_ftp_client", side_effect=ftplib.error_perm("530 Login incorrect")):
        with pytest.raises(AuthError):
            printer.storage_layout()
        with pytest.raises(AuthError):
            printer.list_files("/model/")
        with pytest.raises(AuthError):
            printer.delete_file("/model/a.3mf")


# ---------------------------------------------------------------------------
# 3. MQTT one-shot & held session fail-fast
# ---------------------------------------------------------------------------


def test_mqtt_cmd_send_status_version_fail_fast_on_tls_error():
    printer = _test_printer(cert_fingerprint=_WRONG_FP)
    sleeps: list[float] = []
    connect_calls = 0

    def fail_connect(_printer, _client):
        nonlocal connect_calls
        connect_calls += 1
        raise TLSError(
            "MQTT TLS certificate fingerprint mismatch",
            transport="mqtt",
            reason="pin_mismatch",
        )

    fake_client = MagicMock()
    with (
        patch.object(mqtt_cmd, "_connect", side_effect=fail_connect),
        patch.object(mqtt_cmd, "_client_factory", return_value=lambda _p: fake_client),
        patch.object(mqtt_cmd, "_sleep", return_value=sleeps.append),
    ):
        with pytest.raises(TLSError) as send_exc:
            mqtt_cmd.send_command(printer, '{"print":{}}', timeout=0.1, retries=3, sleep=sleeps.append)
        assert connect_calls == 1
        assert sleeps == []
        assert send_exc.value.detail["transport"] == "mqtt"

        connect_calls = 0
        with pytest.raises(TLSError):
            mqtt_cmd.get_status(printer, timeout=0.1, retries=3)
        assert connect_calls == 1
        assert sleeps == []

        connect_calls = 0
        with pytest.raises(TLSError):
            mqtt_cmd.get_version(printer, timeout=0.1, retries=3)
        assert connect_calls == 1
        assert sleeps == []


def test_mqtt_session_fails_fast_on_tls_error_and_resets_client():
    printer = _test_printer(cert_fingerprint=_WRONG_FP)
    sleeps: list[float] = []
    clients: list[MagicMock] = []

    def make_client(_p):
        c = MagicMock()
        clients.append(c)
        return c

    session = MqttSession(printer, client_factory=make_client, sleep=sleeps.append)
    connect_calls = 0

    def fail_connect(_client):
        nonlocal connect_calls
        connect_calls += 1
        raise PinVerificationError("Certificate fingerprint mismatch", reason="pin_mismatch")

    session._connect = fail_connect  # type: ignore[method-assign]

    with pytest.raises(TLSError) as status_exc:
        session.get_status(timeout=0.1, retries=3)
    assert connect_calls == 1
    assert sleeps == []
    assert session._client is None
    assert status_exc.value.detail["reason"] == "pin_mismatch"

    connect_calls = 0
    with pytest.raises(TLSError):
        session.send_command('{"print":{}}', timeout=0.1, retries=3)
    assert connect_calls == 1
    assert sleeps == []
    assert session._client is None

    connect_calls = 0
    with pytest.raises(TLSError):
        session.get_version(timeout=0.1, retries=3)
    assert connect_calls == 1
    assert sleeps == []
    assert session._client is None
    session.close()


# ---------------------------------------------------------------------------
# 4. CLI commands end-to-end (text + --json) via cli.main()
# ---------------------------------------------------------------------------


def _run_cli_expect_network_error(argv: list[str], printer: BambuPrinter, capsys):
    from bambu_cli.cli import main
    from bambu_cli.context import RuntimeContext, Settings, set_current

    ctx = RuntimeContext(settings=Settings(printer_ip="192.0.2.1", serial="SN1"))
    set_current(ctx)
    with (
        patch("sys.argv", ["plate", *argv]),
        patch("bambu_cli.config.load_config"),
        patch("bambu_cli.printer.get_printer", return_value=printer),
        pytest.raises(SystemExit) as exc_info,
    ):
        main()
    assert exc_info.value.code == EXIT_NETWORK_ERROR
    return capsys.readouterr()


def test_cli_upload_pin_mismatch_json_and_text(tmp_path, capsys):
    model = tmp_path / "part.gcode"
    model.write_text("G28\nM104 S200\n", encoding="utf-8")

    tls_err = TLSError(
        "FTPS TLS certificate fingerprint mismatch: expected aaa, got bbb. "
        "The printer's certificate may have rotated; run `plate doctor` to inspect and update cert_fingerprint.",
        transport="ftps",
        reason="pin_mismatch",
    )

    for json_mode in (True, False):
        printer = BambuPrinter("192.0.2.1", "SN1", "CODE", cert_fingerprint=_WRONG_FP)
        printer.status = MagicMock(return_value={"gcode_state": "IDLE"})  # type: ignore[method-assign]
        connect_calls = 0

        def fail_ftp(timeout=None):
            nonlocal connect_calls
            connect_calls += 1
            raise tls_err

        printer.get_ftp_client = MagicMock(side_effect=fail_ftp)  # type: ignore[method-assign]
        argv = ["upload", str(model)] + (["--json"] if json_mode else [])
        with patch("time.sleep") as mock_sleep:
            captured = _run_cli_expect_network_error(argv, printer, capsys)

        assert connect_calls == 1
        mock_sleep.assert_not_called()
        if json_mode:
            payload = json.loads(captured.out.strip())
            assert payload["status"] == "error"
            assert payload["command"] == "upload"
            assert payload["exit_code"] == EXIT_NETWORK_ERROR
            assert payload["detail"]["transport"] == "ftps"
            assert payload["detail"]["reason"] == "pin_mismatch"
            assert payload["next_command"] == ["doctor"]
            assert payload["remote_name"] == "part.gcode"
            assert "fingerprint mismatch" in payload["error"].lower()
        else:
            assert "fingerprint mismatch" in captured.err.lower()
            assert "doctor" in captured.err.lower()


def test_cli_upload_530_reports_auth_error_not_four_attempts(tmp_path, capsys):
    model = tmp_path / "part.gcode"
    model.write_text("G28\nM104 S200\n", encoding="utf-8")

    printer = BambuPrinter("192.0.2.1", "SN1", "CODE")
    printer.status = MagicMock(return_value={"gcode_state": "IDLE"})  # type: ignore[method-assign]
    printer._storage_layout = "/model/"
    printer.get_ftp_client = MagicMock(side_effect=ftplib.error_perm("530 Login incorrect"))  # type: ignore[method-assign]

    captured = _run_cli_expect_network_error(["upload", str(model), "--json"], printer, capsys)
    payload = json.loads(captured.out.strip())
    assert payload["exit_code"] == EXIT_NETWORK_ERROR
    assert "access code" in payload["error"].lower()
    assert "4 attempts" not in payload["error"].lower()
    assert payload["remote_name"] == "part.gcode"


@pytest.mark.parametrize(
    "argv,expected_extra_key",
    [
        (["status"], None),
        (["files"], "files"),
        (["delete", "part.3mf", "--confirm"], "deleted"),
        (["light", "on"], "changed"),
        (["pause", "--confirm"], "paused"),
        (["resume", "--confirm"], "resumed"),
        (["stop", "--confirm"], "stopped"),
        (["gcode", "G28", "--confirm"], "sent"),
    ],
)
def test_cli_commands_pin_mismatch_fail_fast_json_and_text(argv, expected_extra_key, capsys):
    is_ftps = argv[0] in ("files", "delete")
    transport = "ftps" if is_ftps else "mqtt"
    tls_err = TLSError(
        f"{transport.upper()} TLS certificate fingerprint mismatch. Run `plate doctor` to inspect and update cert_fingerprint.",
        transport=transport,
        reason="pin_mismatch",
    )

    for json_mode in (True, False):
        printer = BambuPrinter("192.0.2.1", "SN1", "CODE", cert_fingerprint=_WRONG_FP)
        if is_ftps:
            printer.get_ftp_client = MagicMock(side_effect=tls_err)  # type: ignore[method-assign]
            # delete asks the printer what it is printing before it touches FTPS.
            printer.status = MagicMock(return_value={"gcode_state": "IDLE"})  # type: ignore[method-assign]
        else:
            printer.status = MagicMock(side_effect=tls_err)  # type: ignore[method-assign]
            printer.send_command = MagicMock(side_effect=tls_err)  # type: ignore[method-assign]

        full_argv = [*argv, "--json"] if json_mode else list(argv)
        captured = _run_cli_expect_network_error(full_argv, printer, capsys)

        if is_ftps:
            assert printer.get_ftp_client.call_count == 1
        elif argv[0] == "status":
            assert printer.status.call_count == 1
        else:
            assert printer.send_command.call_count == 1

        if json_mode:
            payload = json.loads(captured.out.strip())
            assert payload["status"] == "error"
            assert payload["exit_code"] == EXIT_NETWORK_ERROR
            assert payload["detail"]["transport"] == transport
            assert payload["detail"]["reason"] == "pin_mismatch"
            assert payload["next_command"] == ["doctor"]
            assert "fingerprint mismatch" in payload["error"].lower()
            if expected_extra_key is not None:
                assert expected_extra_key in payload
        else:
            assert "fingerprint mismatch" in captured.err.lower()
            assert "doctor" in captured.err.lower()


# ---------------------------------------------------------------------------
# 5. TUI StatusService & the active-print guard
# ---------------------------------------------------------------------------


def test_tui_status_service_captures_tls_error_inline():
    from bambu_cli.tui.services import StatusService

    tls_err = TLSError(
        "MQTT TLS certificate fingerprint mismatch. Run `plate doctor` to inspect and update cert_fingerprint.",
        transport="mqtt",
        reason="pin_mismatch",
    )
    fake_printer = MagicMock()
    fake_printer.status.side_effect = tls_err
    fake_ctx = MagicMock()
    fake_ctx.printer.return_value = fake_printer

    svc = StatusService(ctx=fake_ctx)
    try:
        snap = svc.fetch(argparse.Namespace())
    finally:
        svc.close()

    assert snap.ok is False
    assert snap.error is not None
    assert "fingerprint mismatch" in snap.error.lower()
    assert "doctor" in snap.error.lower()


def test_printing_state_does_not_hide_a_tls_error_as_unknown_status():
    from bambu_cli.commands.files import _printing_state

    fake_printer = MagicMock()
    fake_printer.status.side_effect = TLSError("MQTT TLS pin mismatch", transport="mqtt", reason="pin_mismatch")
    with pytest.raises(TLSError):
        _printing_state(fake_printer, "part.3mf")


def test_download_file_raises_tls_error_on_pin_mismatch(tmp_path):
    printer = _test_printer(cert_fingerprint=_WRONG_FP)
    local_file = tmp_path / "model.3mf"
    pin_err = PinVerificationError(
        f"Certificate fingerprint mismatch: expected {_WRONG_FP}, got {_FP}",
        reason="pin_mismatch",
    )
    printer.get_ftp_client = MagicMock(side_effect=pin_err)  # type: ignore[method-assign]

    with pytest.raises(TLSError) as exc_info:
        printer.download_file("/model/model.3mf", str(local_file))

    assert exc_info.value.detail["transport"] == "ftps"
    assert exc_info.value.detail["reason"] == "pin_mismatch"
    assert not local_file.exists()
    assert [p.name for p in tmp_path.iterdir()] == []


def test_download_file_raises_tls_error_on_mid_transfer_cert_verify_error(tmp_path):
    printer = _test_printer(cert_fingerprint=_FP)
    local_file = tmp_path / "model.3mf"
    fake_ftp = MagicMock()
    fake_ftp.retrbinary.side_effect = ssl.SSLCertVerificationError(1, "self signed certificate")
    cm = MagicMock()
    cm.__enter__.return_value = fake_ftp
    cm.__exit__.return_value = False
    printer.get_ftp_client = MagicMock(return_value=cm)  # type: ignore[method-assign]

    with pytest.raises(TLSError) as exc_info:
        printer.download_file("/model/model.3mf", str(local_file))

    assert exc_info.value.detail["transport"] == "ftps"
    assert exc_info.value.detail["reason"] == "cert_verify_failed"
    assert not local_file.exists()
    assert [p.name for p in tmp_path.iterdir()] == []


def test_download_file_tls_error_propagates_without_leaked_fd_or_part(tmp_path):
    import os

    printer = _test_printer(cert_fingerprint=_WRONG_FP)
    local_file = tmp_path / "model.3mf"
    created: list[tuple[int, str]] = []
    real_mkstemp = __import__("tempfile").mkstemp

    def _spy_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created.append((fd, path))
        return fd, path

    tls_err = TLSError("FTPS pin mismatch", transport="ftps", reason="pin_mismatch")
    printer.get_ftp_client = MagicMock(side_effect=tls_err)  # type: ignore[method-assign]

    with patch("tempfile.mkstemp", side_effect=_spy_mkstemp), pytest.raises(TLSError) as exc_info:
        printer.download_file("/model/model.3mf", str(local_file))

    assert exc_info.value is tls_err
    assert len(created) == 1
    fd, partial_path = created[0]
    with pytest.raises(OSError):
        os.fstat(fd)
    assert not os.path.exists(partial_path)
    assert not local_file.exists()
    assert [p.name for p in tmp_path.iterdir()] == []
