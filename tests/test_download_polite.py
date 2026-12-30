"""Honest, polite downloads: deadline, refusals, HTML pages, redirects, User-Agent. All offline."""

from __future__ import annotations

import email.message
import http.client
import io
import types
import urllib.error
from unittest.mock import MagicMock

import pytest

from bambu_cli import netsafety
from bambu_cli.constants import (
    DOWNLOAD_MIN_RATE_BYTES_PER_S,
    DOWNLOAD_TIMEOUT,
    EXIT_FILE_ERROR,
    EXIT_NETWORK_ERROR,
)
from bambu_cli.download import downloader as D
from bambu_cli.download import failures
from bambu_cli.download.validation import check_download_deadline, download_deadline_seconds
from bambu_cli.errors import BambuError


class _Clock:
    """A clock that moves forward by *step* seconds on every reading."""

    def __init__(self, step):
        self.now = 0.0
        self.step = step

    def __call__(self):
        value = self.now
        self.now += self.step
        return value


def _resp(url, chunks, *, content_type="model/stl", content_length=None):
    resp = MagicMock()
    resp.geturl.return_value = url
    headers = {"Content-Type": content_type, "Content-Length": content_length}
    resp.getheader.side_effect = lambda name, default=None: headers.get(name, default)
    pending = list(chunks)
    resp.read.side_effect = lambda n=-1: pending.pop(0) if pending else b""
    return resp


def _opener(resp):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value = resp
    return opener


def _args(tmp_path, url, **overrides):
    base = dict(url=url, output=str(tmp_path), name=None, max_download_mb=1, json=True, progress=False)
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _http_error(code, retry_after=None, reason="x"):
    hdrs = email.message.Message()
    if retry_after is not None:
        hdrs["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://example.com/a.stl", code, reason, hdrs, io.BytesIO(b""))


# --- deadline ---------------------------------------------------------------


def test_deadline_is_timeout_plus_size_limit_at_the_minimum_speed():
    mb = 1024 * 1024
    assert download_deadline_seconds(0) == float(DOWNLOAD_TIMEOUT)
    assert download_deadline_seconds(100 * mb) == DOWNLOAD_TIMEOUT + 100 * mb / DOWNLOAD_MIN_RATE_BYTES_PER_S
    assert download_deadline_seconds(10 * mb, timeout=5) == 5 + 10 * mb / DOWNLOAD_MIN_RATE_BYTES_PER_S


def test_check_download_deadline_uses_the_injected_clock():
    check_download_deadline(0.0, 60.0, lambda: 60.0)  # exactly at the limit is still fine
    with pytest.raises(BambuError) as excinfo:
        check_download_deadline(0.0, 60.0, lambda: 60.5, received_bytes=7)
    assert excinfo.value.exit_code == EXIT_NETWORK_ERROR
    assert excinfo.value.detail["cause"] == "download_deadline"
    assert "too slow" in str(excinfo.value)


def test_cmd_download_stops_a_slow_trickle_at_the_deadline_and_leaves_no_file(tmp_path):
    chunks = [b"a"] * 50
    resp = _resp("https://example.com/slow.stl", chunks)
    args = _args(tmp_path, "https://example.com/slow.stl")

    with pytest.raises(BambuError) as excinfo:
        D._cmd_download(args, opener_factory=lambda: _opener(resp), clock=_Clock(step=30.0))

    assert excinfo.value.exit_code == EXIT_NETWORK_ERROR
    assert excinfo.value.detail["cause"] == "download_deadline"
    assert list(tmp_path.iterdir()) == []


def test_cmd_download_with_a_fast_clock_completes(tmp_path):
    resp = _resp("https://example.com/ok.stl", [b"solid x\nendsolid x\n"])
    out = D._cmd_download(
        _args(tmp_path, "https://example.com/ok.stl"), opener_factory=lambda: _opener(resp), clock=_Clock(step=0.001)
    )
    assert out.endswith("ok.stl")


def test_catalog_inspection_stops_at_the_deadline(tmp_path):
    resp = _resp("https://example.com/slow.zip", [b"a"] * 50, content_type="application/zip")
    with pytest.raises(BambuError) as excinfo:
        D._stream_url_to_temp_for_catalog(
            "https://example.com/slow.zip",
            max_download_mb=1,
            opener_factory=lambda: _opener(resp),
            clock=_Clock(step=30.0),
        )
    assert excinfo.value.detail["cause"] == "download_deadline"


def test_read_chunk_uses_read1_for_a_real_http_response_so_a_drip_cannot_hide():
    class _Real(http.client.HTTPResponse):
        def __init__(self):  # no socket needed
            self.fp = None

        def read1(self, n=-1):
            return b"r1"

        def read(self, amt=None):
            raise AssertionError("read() waits for the whole size; read1() must be used")

    assert D._read_chunk(_Real(), 8192) == b"r1"
    plain = MagicMock()
    plain.read.return_value = b"plain"
    assert D._read_chunk(plain, 8192) == b"plain"


# --- refusals (401, 403, 429) -------------------------------------------------


@pytest.mark.parametrize("code", [401, 403, 429])
def test_refusal_is_one_request_with_a_clear_message(tmp_path, code):
    opener = MagicMock()
    opener.open.side_effect = _http_error(code, retry_after="120" if code == 429 else None)
    args = _args(tmp_path, "https://example.com/a.stl")

    with pytest.raises(BambuError) as excinfo:
        D._cmd_download(args, opener_factory=lambda: opener)

    assert opener.open.call_count == 1
    assert "The site refused the download" in str(excinfo.value)
    assert f"HTTP {code}" in str(excinfo.value)
    assert "does not retry" in str(excinfo.value) or code != 429
    detail = excinfo.value.extra["detail"]
    assert detail["cause"] == "site_refused"
    assert detail["http_status"] == code
    if code == 429:
        assert "Retry-After 120" in str(excinfo.value)
        assert detail["retry_after"] == "120"
    assert list(tmp_path.iterdir()) == []


def test_429_without_retry_after_has_no_retry_after_text():
    failure = failures.http_failure(_http_error(429))
    assert "Retry-After" not in failure.message


def test_other_http_errors_are_not_called_refusals():
    failure = failures.http_failure(_http_error(500, reason="oops"))
    assert "refused" not in failure.message
    assert "HTTP Error 500" in failure.message


# --- HTML pages ---------------------------------------------------------------


def test_html_response_is_refused_with_a_plain_message(tmp_path):
    resp = _resp("https://example.com/files/1", [b"<html>hi</html>"], content_type="text/html; charset=utf-8")
    with pytest.raises(BambuError) as excinfo:
        D._cmd_download(_args(tmp_path, "https://example.com/files/1.stl"), opener_factory=lambda: _opener(resp))
    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    assert "web page, not a file" in str(excinfo.value)
    assert list(tmp_path.iterdir()) == []


# --- redirects ---------------------------------------------------------------


def test_final_url_on_a_model_site_is_refused(tmp_path):
    resp = _resp("https://www.printables.com/files/cube.stl", [b"solid x\n"])
    opener = _opener(resp)
    with pytest.raises(BambuError) as excinfo:
        D._cmd_download(_args(tmp_path, "https://example.com/go.stl"), opener_factory=lambda: opener)
    assert excinfo.value.detail["cause"] == "manual_download_required"
    assert list(tmp_path.iterdir()) == []


def test_final_url_downgraded_to_http_is_refused(tmp_path):
    resp = _resp("http://example.com/cube.stl", [b"solid x\n"])
    with pytest.raises(BambuError) as excinfo:
        D._cmd_download(_args(tmp_path, "https://example.com/go.stl"), opener_factory=lambda: _opener(resp))
    assert excinfo.value.detail["cause"] == "insecure_redirect"
    assert list(tmp_path.iterdir()) == []


# --- User-Agent ---------------------------------------------------------------


def test_downloader_requests_identify_platecli_not_a_browser(tmp_path):
    resp = _resp("https://example.com/ok.stl", [b"solid x\nendsolid x\n"])
    opener = _opener(resp)
    D._cmd_download(_args(tmp_path, "https://example.com/ok.stl"), opener_factory=lambda: opener)
    request = opener.open.call_args[0][0]
    agent = request.get_header("User-agent")
    assert agent == netsafety.platecli_user_agent()
    assert agent.startswith("platecli/")
    assert "Mozilla" not in agent and "Chrome" not in agent
    for browser_header in ("Sec-fetch-mode", "Sec-ch-ua", "Upgrade-insecure-requests"):
        assert not request.has_header(browser_header)


def test_catalog_requests_identify_platecli(tmp_path):
    resp = _resp("https://example.com/p.zip", [b"PK\x05\x06" + b"\0" * 18], content_type="application/zip")
    opener = _opener(resp)
    try:
        D._stream_url_to_temp_for_catalog("https://example.com/p.zip", max_download_mb=1, opener_factory=lambda: opener)
    except (BambuError, ValueError):
        pass
    request = opener.open.call_args[0][0]
    assert request.get_header("User-agent") == netsafety.platecli_user_agent()


# --- the real redirect refusal travels out of opener.open as one clean error ---------


@pytest.mark.parametrize(
    ("target", "cause"),
    [
        ("http://example.com/cube.stl", "insecure_redirect"),
        ("https://www.printables.com/model/1", "manual_download_required"),
    ],
)
def test_refusal_raised_inside_the_opener_reaches_the_caller_cleanly(tmp_path, target, cause):
    refusal = netsafety.redirect_refusal("https://example.com/go.stl", target)
    assert refusal is not None
    opener = MagicMock()
    opener.open.side_effect = refusal
    with pytest.raises(BambuError) as excinfo:
        D._cmd_download(_args(tmp_path, "https://example.com/go.stl"), opener_factory=lambda: opener)
    assert excinfo.value.exit_code == 5
    assert excinfo.value.detail["cause"] == cause
    assert opener.open.call_count == 1
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("target", "cause"),
    [
        ("http://example.com/cube.stl", "insecure_redirect"),
        ("https://makerworld.com/en/models/1", "manual_download_required"),
    ],
)
def test_job_reports_a_refused_redirect_as_one_json_envelope(monkeypatch, tmp_path, capsys, target, cause):
    import json

    from tests.json_contract_base import run_main

    refusal = netsafety.redirect_refusal("https://example.com/go.stl", target)
    opener = MagicMock()
    opener.open.side_effect = refusal
    monkeypatch.setattr(D, "build_safe_opener", lambda: opener)
    out = tmp_path / "out"
    out.mkdir()
    exc = run_main(monkeypatch, tmp_path, ["job", "https://example.com/go.stl", "--output", str(out), "--json"])
    assert exc is not None and exc.code == 5
    payload = json.loads(capsys.readouterr().out)  # exactly one JSON document
    assert payload["status"] == "error"
    assert payload["failed_step"] in ("download", "validate")
    found = payload.get("detail") or payload.get("download_error", {}).get("detail")
    assert found["cause"] == cause
    assert list(out.iterdir()) == []


# --- server-controlled text is neutralised ---------------------------------------


def test_retry_after_text_is_neutralised_and_bounded():
    canary = "\x1b[31mCANARY_ESC\x1b[0m‮CANARY_BIDI" + "x" * 500
    failure = failures.http_failure(_http_error(429, retry_after=canary))
    assert "\x1b" not in failure.message and "‮" not in failure.message
    detail_value = failure.extra["detail"]["retry_after"]
    assert "\x1b" not in detail_value and "‮" not in detail_value
    assert len(detail_value) <= 64


def test_content_disposition_filename_is_neutralised(tmp_path):
    from bambu_cli.download.naming import _filename_from_content_disposition

    name = _filename_from_content_disposition('attachment; filename="\x1b[31mCANARY_ESC_‮CANARY_BIDI.stl"')
    assert name is None or ("\x1b" not in name and "‮" not in name)
