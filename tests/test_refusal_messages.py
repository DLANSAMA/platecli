"""What a refused download or a spilled slice tells the user, word for word."""

from __future__ import annotations

import argparse
import types

import pytest

from bambu_cli import netsafety
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.download import validation as V
from bambu_cli.errors import BambuError
from bambu_cli.slicer import output as O


@pytest.fixture
def logged(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(V, "safe_log_error", lines.append)
    return lines


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://example.com/a b.stl", "Invalid URL: contains whitespace or control characters"),
        ("https://example.com/a\x1f.stl", "Invalid URL: contains whitespace or control characters"),
        ("https://example.com/a\x7f.stl", "Invalid URL: contains whitespace or control characters"),
        ("https://[::1/a.stl", "Invalid URL: malformed host"),
        ("ftp://example.com/a.stl", "Invalid URL scheme: ftp"),
        ("example.com/a.stl", "Invalid URL scheme: none"),
        ("https:///a.stl", "Invalid URL: missing host"),
        ("https://user" + "@example.com/a.stl", "Invalid URL: embedded credentials are not supported"),
        (
            "https://" + "user:" + "pw" + "@" + "example.com/a.stl",
            "Invalid URL: embedded credentials are not supported",
        ),
        (
            "https://example.com:port/a.stl",
            "Invalid URL: the port is not a number (a password in the URL is not supported)",
        ),
    ],
)
def test_a_bad_url_is_refused_with_its_reason(logged, url, message):
    with pytest.raises(BambuError) as ei:
        V._validate_http_url_or_exit(url)
    assert str(ei.value) == message
    assert ei.value.exit_code == EXIT_COMMAND_ERROR
    assert ei.value.failed_step == "validate"
    assert logged == [message]


def test_good_urls_pass(logged):
    for url in ("http://example.com/a.stl", "HTTPS://example.com:8443/~a.stl"):
        V._validate_http_url_or_exit(url)
    assert logged == []


@pytest.mark.parametrize(("seconds", "minutes"), [(5, 1), (119, 1), (120, 2), (860.5, 14)])
def test_the_deadline_error_names_the_limit_and_what_arrived(logged, seconds, minutes):
    with pytest.raises(BambuError) as ei:
        V.fail_download_deadline(seconds, 7)
    message = (
        f"Download stopped: it took longer than {minutes} minute(s) overall and the server was too slow. "
        "Try again later or download the file in a browser."
    )
    assert str(ei.value) == message
    assert logged == [message]
    assert (ei.value.exit_code, ei.value.failed_step) == (EXIT_NETWORK_ERROR, "download")
    assert ei.value.extra == {"received_bytes": 7}
    assert ei.value.detail == {"cause": "download_deadline", "deadline_seconds": int(seconds)}
    assert ei.value.logged is True


def test_the_deadline_check_passes_on_what_arrived(logged):
    with pytest.raises(BambuError) as ei:
        V.check_download_deadline(1.0, 5.0, lambda: 6.5, received_bytes=9)
    assert ei.value.extra == {"received_bytes": 9}
    with pytest.raises(BambuError) as ei:
        V.check_download_deadline(1.0, 5.0, lambda: 6.5)
    assert ei.value.extra == {"received_bytes": 0}


def test_a_web_page_is_refused_with_the_redacted_addresses():
    with pytest.raises(BambuError) as ei:
        V._reject_html_page(
            "https://" + "user:s1" + "@a.example/x",
            "https://" + "user:s2" + "@b.example/x",
            "https://" + "user:s3" + "@c.example/x",
            " Text/HTML ; a;b",
        )
    assert str(ei.value) == (
        "This address is a web page, not a file. platecli only downloads a link that serves the file itself "
        "(for example https://example.com/model.stl or a .zip). Open the page in your browser, "
        "download the file there, and give platecli the downloaded file."
    )
    assert (ei.value.exit_code, ei.value.failed_step) == (EXIT_FILE_ERROR, "download")
    assert ei.value.detail == {"cause": "not_a_file"}
    extra = ei.value.extra
    assert set(extra) == {"source", "normalized_source", "download_url", "content_type"}
    assert extra["content_type"] == "text/html"
    for key, host in (("source", "a"), ("normalized_source", "b"), ("download_url", "c")):
        assert extra[key].startswith(f"https://{host}.example/x")
    assert not any(secret in str(extra) for secret in ("s1", "s2", "s3"))


def test_a_web_page_without_a_content_type_reports_an_empty_one():
    with pytest.raises(BambuError) as ei:
        V._reject_html_page("https://a.example/", "https://a.example/", "https://a.example/", None)
    assert ei.value.extra["content_type"] == ""


def test_a_downgrade_to_http_names_both_addresses():
    error = netsafety.redirect_refusal("https://" + "user:s1" + "@a.example/x", "http://" + "user:s2" + "@b.example/y")
    assert str(error) == (
        "The server tried to redirect this download from https to plain http, so platecli stopped. "
        "Use an https address that serves the file directly."
    )
    assert (error.exit_code, error.failed_step) == (EXIT_COMMAND_ERROR, "download")
    assert set(error.detail) == {"cause", "from_url", "to_url"}
    assert error.detail["cause"] == "insecure_redirect"
    assert error.detail["from_url"].startswith("https://a.example/x")
    assert error.detail["to_url"].startswith("http://b.example/y")
    assert "s1" not in str(error.detail) and "s2" not in str(error.detail)


def test_a_redirect_to_a_model_site_is_refused_and_others_are_followed():
    error = netsafety.redirect_refusal("https://a.example/x", "https://www.printables.com/model/1")
    assert error.detail["cause"] == "manual_download_required"
    for source, target in (("https", "https"), ("http", "http"), ("http", "https")):
        assert netsafety.redirect_refusal(f"{source}://a.example/x", f"{target}://b.example/y") is None


@pytest.fixture
def warnings(monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(O.logger, "warning", lines.append)
    return lines


def _plates(count):
    return types.SimpleNamespace(plates=tuple(range(1, count + 1)))


@pytest.mark.parametrize(("copies", "plates"), [(2, 2), ("9", 3)])
def test_copies_that_spill_are_reported_with_both_counts(warnings, copies, plates):
    O._warn_copies_spilled(argparse.Namespace(copies=copies), _plates(plates))
    assert warnings == [
        f"⚠️  {copies} copies do not fit on one plate: the file has {plates} plates, and a print runs "
        "one plate at a time (--plate N). Use fewer copies, or a smaller model, to keep them on one plate."
    ]


@pytest.mark.parametrize(
    ("args", "validation"),
    [
        ({"copies": 1}, _plates(2)),
        ({"copies": None}, _plates(2)),
        ({}, _plates(2)),
        ({"copies": "many"}, _plates(2)),
        ({"copies": 2}, _plates(1)),
        ({"copies": 2}, None),
    ],
)
def test_nothing_is_said_when_the_copies_fit(warnings, args, validation):
    O._warn_copies_spilled(argparse.Namespace(**args), validation)
    assert warnings == []
