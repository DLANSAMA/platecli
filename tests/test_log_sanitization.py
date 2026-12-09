"""Tests for central log sanitization and call-site terminal injection hardening."""

from __future__ import annotations

import http.server
import io
import json
import logging
import subprocess
import sys
import threading
import types
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.cli import setup_logging
from bambu_cli.errors import BambuError
from bambu_cli.logging_utils import (
    TerminalSafeLogFilter,
    logger,
    reset_logger,
    safe_log_error,
    sanitize_log_text,
    set_logger,
)
from bambu_cli.printables import PrintablesAdapter
from bambu_cli.protocols import mqtt_print
from tests.bambu_test_base import _test_printer

pytestmark = pytest.mark.security

_ESC_CANARY = "\x1b[31mCANARY_ESC\x1b[0m"
_C1_CANARY = "\x9b31mCANARY_C1"
_BIDI_CANARY = "\u202eCANARY_BIDI"
_COMBINED_PAYLOAD = f"{_ESC_CANARY}_{_C1_CANARY}_{_BIDI_CANARY}"


class _RecordingLogger:
    """Custom logger backend without TerminalSafeLogFilter (simulates set_logger embedders)."""

    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def _record(self, level: str, msg, *args, **_kwargs) -> None:
        text = str(msg) % args if args else str(msg)
        self.messages.append((level, text))

    def debug(self, msg, *args, **kwargs) -> None:
        self._record("DEBUG", msg, *args, **kwargs)

    def info(self, msg, *args, **kwargs) -> None:
        self._record("INFO", msg, *args, **kwargs)

    def warning(self, msg, *args, **kwargs) -> None:
        self._record("WARNING", msg, *args, **kwargs)

    def error(self, msg, *args, **kwargs) -> None:
        self._record("ERROR", msg, *args, **kwargs)


def _assert_no_unsafe_sequences(text: str) -> None:
    assert "\x1b" not in text
    assert "\x9b" not in text
    assert "\u202e" not in text
    assert "\u2028" not in text
    assert "\r" not in text
    assert "\x7f" not in text


# ---------------------------------------------------------------------------
# Central sanitization helper, filter, setup_logging, and safe_log_error
# ---------------------------------------------------------------------------


def test_sanitize_log_text_preserves_newlines_and_neutralizes_controls():
    raw = f"\nLine1 {_ESC_CANARY}\r\nLine2 {_C1_CANARY}\t{_BIDI_CANARY}\x7f\u2028end"
    cleaned = sanitize_log_text(raw)
    assert cleaned.startswith("\nLine1 ?[31mCANARY_ESC?[0m?\n")
    assert "Line2 ?31mCANARY_C1??CANARY_BIDI??end" in cleaned
    _assert_no_unsafe_sequences(cleaned)
    assert sanitize_log_text("plain ASCII + 日本語.stl") == "plain ASCII + 日本語.stl"
    assert sanitize_log_text(None) == ""


def test_terminal_safe_log_filter_sanitizes_formatted_record_and_args():
    log_filter = TerminalSafeLogFilter()

    record = logging.LogRecord(
        name="bambu",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Found %s on %s",
        args=(_COMBINED_PAYLOAD, "\nsecond line"),
        exc_info=None,
    )
    assert log_filter.filter(record) is True
    rendered = record.getMessage()
    _assert_no_unsafe_sequences(rendered)
    assert "\nsecond line" in rendered
    assert "CANARY_ESC" in rendered
    assert "CANARY_C1" in rendered
    assert "CANARY_BIDI" in rendered


def test_terminal_safe_log_filter_leaves_clean_message_unchanged():
    log_filter = TerminalSafeLogFilter()
    record = logging.LogRecord(
        name="bambu",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Saved %s (%d bytes)",
        args=("cube.stl", 1024),
        exc_info=None,
    )
    assert log_filter.filter(record) is True
    assert record.getMessage() == "Saved cube.stl (1024 bytes)"


def test_terminal_safe_log_filter_handles_unformattable_record():
    log_filter = TerminalSafeLogFilter()
    record = logging.LogRecord(
        name="bambu",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg=f"Broken %d {_ESC_CANARY}",
        args=("not-an-int",),
        exc_info=None,
    )
    assert log_filter.filter(record) is True
    assert record.args is None
    _assert_no_unsafe_sequences(record.getMessage())


def test_setup_logging_sanitizes_rich_handler_stderr(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    try:
        setup_logging(verbose=False)
        assert any(isinstance(f, TerminalSafeLogFilter) for h in logger.handlers for f in h.filters)
        logger.info(f"\nHeader\nPayload: {_COMBINED_PAYLOAD}")
    finally:
        for h in list(logger.handlers):
            logger.removeHandler(h)

    output = buf.getvalue()
    assert "Header" in output
    assert "CANARY_ESC" in output
    assert "CANARY_C1" in output
    assert "CANARY_BIDI" in output
    _assert_no_unsafe_sequences(output)


def test_setup_logging_sanitizes_fallback_stream_handler_stderr(monkeypatch):
    buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buf)
    with patch.dict(
        "sys.modules",
        {"rich": None, "rich.logging": None, "rich.console": None, "rich.traceback": None},
    ):
        try:
            setup_logging(verbose=False)
            assert any(isinstance(f, TerminalSafeLogFilter) for h in logger.handlers for f in h.filters)
            logger.info(f"\nLineA\nLineB {_COMBINED_PAYLOAD}")
        finally:
            for h in list(logger.handlers):
                logger.removeHandler(h)

    output = buf.getvalue()
    assert "INFO: \nLineA\nLineB " in output
    assert "CANARY_ESC" in output
    assert "CANARY_C1" in output
    assert "CANARY_BIDI" in output
    _assert_no_unsafe_sequences(output)


def test_safe_log_error_fallback_sanitizes_control_and_bidi_chars(capsys):
    broken = MagicMock()
    broken.error.side_effect = RuntimeError("handler broke")
    with patch("bambu_cli.logging_utils._BACKEND", broken):
        safe_log_error(f"line1\n{_COMBINED_PAYLOAD}\rbad")

    err = capsys.readouterr().err
    assert "ERROR: line1\n" in err
    assert "CANARY_ESC" in err
    assert "CANARY_C1" in err
    assert "CANARY_BIDI" in err
    _assert_no_unsafe_sequences(err)


# ---------------------------------------------------------------------------
# End-to-end acceptance test: plate download against hostile HTML page
# ---------------------------------------------------------------------------


def test_cli_download_neutralizes_html_link_control_and_bidi_bytes(tmp_path):
    html_body = (
        b"<!doctype html><html><body>"
        b'<a href="/download" download="%1b[31mCANARY_ESC%1b[0m_%c2%9b31mCANARY_C1_%e2%80%aeCANARY_BIDI.stl">'
        b"Download</a>"
        b"</body></html>"
    )
    stl_body = Path("tests/fixtures/cube.stl").read_bytes()

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/download":
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(len(stl_body)))
                self.end_headers()
                self.wfile.write(stl_body)
            else:
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(html_body)))
                self.end_headers()
                self.wfile.write(html_body)

        def log_message(self, _format, *_args):
            return

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "scripts/bambu.py",
                "--allow-private-ips",
                "download",
                f"http://127.0.0.1:{port}/",
                "--output",
                str(tmp_path),
            ],
            capture_output=True,
            timeout=30,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert b"Found model file link on page:" in proc.stderr
    assert b"\x1b[31mCANARY_ESC\x1b[0m" not in proc.stderr
    assert "\x9b31mCANARY_C1".encode() not in proc.stderr
    assert "\u202eCANARY_BIDI".encode() not in proc.stderr


# ---------------------------------------------------------------------------
# Hardened call sites with a custom logger backend (via set_logger)
# ---------------------------------------------------------------------------


def test_downloader_html_link_sanitized_for_custom_logger(tmp_path):
    from bambu_cli.download.downloader import _cmd_download

    html_body = (
        b"<!doctype html><html><body>"
        b'<a href="/download" download="%1b[31mCANARY_ESC%1b[0m_%c2%9b31mCANARY_C1_%e2%80%aeCANARY_BIDI.stl">'
        b"Download</a>"
        b"</body></html>"
    )
    stl_body = Path("tests/fixtures/cube.stl").read_bytes()

    class _FakeResp:
        def __init__(self, body: bytes, content_type: str, final_url: str):
            self._buf = io.BytesIO(body)
            self.headers = {"Content-Type": content_type, "Content-Length": str(len(body))}
            self._url = final_url

        def read(self, n=-1):
            return self._buf.read(n)

        def getheader(self, name, default=None):
            return self.headers.get(name, default)

        def geturl(self):
            return self._url

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    responses = [
        _FakeResp(html_body, "text/html; charset=utf-8", "https://example.com/"),
        _FakeResp(stl_body, "application/octet-stream", "https://example.com/download"),
    ]
    opener = MagicMock()
    opener.open.side_effect = lambda _req, timeout=None: responses.pop(0)

    rec = _RecordingLogger()
    set_logger(rec)
    try:
        args = SimpleNamespace(
            url="https://example.com/",
            output=str(tmp_path),
            json=False,
            allow_private_ips=False,
            max_download_mb=10,
        )
        with patch("bambu_cli.download.downloader.build_safe_opener", return_value=opener):
            _cmd_download(args)
    finally:
        reset_logger()

    joined = "\n".join(msg for _, msg in rec.messages)
    assert "Found model file link on page:" in joined
    assert "CANARY_ESC" in joined
    assert "CANARY_C1" in joined
    assert "CANARY_BIDI" in joined
    _assert_no_unsafe_sequences(joined)


def test_downloader_http_error_reason_sanitized_for_custom_logger(tmp_path):
    from bambu_cli.download.downloader import _cmd_download

    rec = _RecordingLogger()
    set_logger(rec)
    try:
        err = urllib.error.HTTPError(
            url="https://example.com/model.stl",
            code=500,
            msg=_COMBINED_PAYLOAD,
            hdrs={},  # type: ignore[arg-type]
            fp=io.BytesIO(b""),
        )
        opener = MagicMock()
        opener.open.side_effect = err
        args = SimpleNamespace(
            url="https://example.com/model.stl",
            output=str(tmp_path),
            json=False,
            allow_private_ips=False,
            max_download_mb=10,
        )
        with (
            patch("bambu_cli.download.downloader.build_safe_opener", return_value=opener),
            pytest.raises(BambuError),
        ):
            _cmd_download(args)
    finally:
        reset_logger()

    joined = "\n".join(msg for _, msg in rec.messages)
    assert "HTTP Error 500" in joined
    assert "CANARY_ESC" in joined
    _assert_no_unsafe_sequences(joined)


def test_printables_client_sanitizes_names_and_errors_for_custom_logger():
    class _FakeResp:
        def __init__(self, body):
            self._body = json.dumps(body).encode()

        def read(self, *_args):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    class _FakeOpener:
        def __init__(self, *responses):
            self._queue = list(responses)

        def open(self, _req, timeout=None):
            return _FakeResp(self._queue.pop(0))

    rec = _RecordingLogger()
    set_logger(rec)
    try:
        # 1) Multi-STL selection + refused download link error message
        opener1 = _FakeOpener(
            {
                "data": {
                    "print": {
                        "name": f"Model {_COMBINED_PAYLOAD}",
                        "stls": [
                            {"id": "1", "name": f"small_{_ESC_CANARY}.stl", "fileSize": 1024},
                            {"id": "2", "name": f"big_{_C1_CANARY}_{_BIDI_CANARY}.stl", "fileSize": 4096},
                        ],
                        "gcodes": [],
                    }
                }
            },
            {
                "data": {
                    "getDownloadLink": {
                        "ok": False,
                        "errors": [{"field": "id", "messages": [f"denied {_COMBINED_PAYLOAD}"]}],
                    }
                }
            },
        )
        res1 = PrintablesAdapter(opener_factory=lambda: opener1).resolve("https://www.printables.com/model/123-demo")
        assert not res1.ok

        # 2) 3MF fallback logging + GraphQL top-level error
        opener2 = _FakeOpener(
            {
                "data": {
                    "print": {
                        "name": f"Fallback {_ESC_CANARY}",
                        "stls": [],
                        "gcodes": [{"id": "3", "name": f"plate_{_BIDI_CANARY}.3mf", "fileSize": 2048}],
                    }
                }
            },
            {"errors": [{"message": f"gql_err {_COMBINED_PAYLOAD}"}], "data": None},
        )
        res2 = PrintablesAdapter(opener_factory=lambda: opener2).resolve("https://www.printables.com/model/456-demo")
        assert not res2.ok
    finally:
        reset_logger()

    joined = "\n".join(msg for _, msg in rec.messages)
    assert "Model:" in joined
    assert "Using STL:" in joined
    assert "Using 3MF:" in joined
    assert "Printables refused the download link:" in joined
    assert "Printables API returned an error" in joined
    _assert_no_unsafe_sequences(joined)


def test_doctor_sanitizes_logged_model_and_firmware_but_preserves_json_fields(tmp_path):
    from bambu_cli.commands.doctor import cmd_doctor
    from bambu_cli.context import RuntimeContext, Settings

    raw_model = f"P1S_{_ESC_CANARY}"
    raw_fw = f"01.07.00_{_C1_CANARY}_{_BIDI_CANARY}"

    fake_printer = MagicMock()
    fake_printer.status.return_value = {"hw_ver": raw_model, "gcode_state": "IDLE"}
    fake_printer.get_version.return_value = [{"name": "ota", "sw_ver": raw_fw}]

    settings = Settings(
        printer_ip="192.0.2.10",
        serial="01S00A000000000",
        printer_model="P1S",
        cert_fingerprint="aa" * 32,
        insecure_tls=False,
    )
    ctx = RuntimeContext(settings=settings, _printer=fake_printer)
    cap_file = tmp_path / "caps.json"
    emitted: list[dict] = []

    rec = _RecordingLogger()
    set_logger(rec)
    try:
        args = SimpleNamespace(json=True, output=str(cap_file), verbose=False)
        with (
            patch("bambu_cli.commands.doctor.load_config"),
            patch("bambu_cli.protocols.mqtt.probe_cert_fingerprint", return_value="aa" * 32),
            patch("bambu_cli.utils.emit_json", side_effect=lambda payload: emitted.append(payload)),
        ):
            cmd_doctor(args, ctx=ctx)
    finally:
        reset_logger()

    joined = "\n".join(msg for _, msg in rec.messages)
    assert "Printer Details:" in joined
    assert "CANARY_ESC" in joined
    assert "CANARY_C1" in joined
    assert "CANARY_BIDI" in joined
    _assert_no_unsafe_sequences(joined)

    # Raw JSON payload fields must remain unaltered.
    saved = json.loads(cap_file.read_text(encoding="utf-8"))
    assert saved["model"] == raw_model
    assert saved["firmware"] == raw_fw
    assert emitted and emitted[0]["capabilities"]["model"] == raw_model
    assert emitted[0]["capabilities"]["firmware"] == raw_fw


def test_mqtt_print_reject_reason_sanitized_for_custom_logger(monkeypatch):
    class _RejectingPrintClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None

        def connect(self, *_args, **_kwargs):
            pass

        def subscribe(self, _topic):
            pass

        def publish(self, _topic, _payload, qos=0):
            pass

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            payload = json.dumps(
                {"print": {"command": "project_file", "result": "FAIL", "reason": _COMBINED_PAYLOAD}}
            ).encode()
            self.on_message(self, None, types.SimpleNamespace(payload=payload))

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    monkeypatch.setattr(mqtt_print, "_connect", lambda client, printer: None)
    printer = _test_printer(simulation_mode=False)

    rec = _RecordingLogger()
    set_logger(rec)
    try:
        with pytest.raises(BambuError):
            mqtt_print.execute_print_command(
                printer,
                '{"print": {"command": "project_file"}}',
                "cube.3mf",
                client_factory=lambda _p, client_id="": _RejectingPrintClient(),
            )
    finally:
        reset_logger()

    joined = "\n".join(msg for _, msg in rec.messages)
    assert "Printer rejected print of cube.3mf:" in joined
    assert "CANARY_ESC" in joined
    assert "CANARY_C1" in joined
    assert "CANARY_BIDI" in joined
    _assert_no_unsafe_sequences(joined)
