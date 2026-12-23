"""Boundary tests for the download rejection path.

``download/validation.py`` is in the mutation scope (`[tool.mutmut].only_mutate`),
but half its surface — the ``_reject_*`` functions that actually stop a bad
download — had no direct tests. They were only reached incidentally through
whole-command tests, which is why mutants inside them survived: nothing asserted
what they *do*.

These tests drive each rejection through its real inputs and assert only what a
caller can observe:

* whether it aborts at all (some inputs are deliberately ambiguous and must pass)
* the exit code
* the ``failed_step`` and the machine-readable fields in the JSON envelope
* that credentials in the URL are redacted before they reach that envelope

Deliberately **not** asserted: the prose of the error message. Pinning message
text couples tests to copy-editing and is the kind of brittleness that makes a
suite expensive without making it safer — mutants that only change wording are
recorded as equivalent in docs/mutation-baseline.md rather than chased.

Ground rules (CONTRIBUTING.md, Writing tests): no network, no printer.
"""

from __future__ import annotations

import json
from argparse import Namespace

import pytest

from bambu_cli import utils  # noqa: E402
from bambu_cli.constants import EXIT_FILE_ERROR  # noqa: E402
from bambu_cli.download import validation as V  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.logging_utils import reset_logger, set_logger  # noqa: E402

URL = "https://example.com/model.rar"


@pytest.fixture(autouse=True)
def _reset_json_state():
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    yield
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None


def _args(**kw):
    return Namespace(json=True, **kw)


# --- unsupported source extension -------------------------------------------


@pytest.mark.parametrize("value", ["archive.rar", "notes.pdf", "/path/to/render.png", "a.tar", "b.7z"])
def test_clearly_unsupported_extension_is_named(value):
    """The extension is reported so a caller can say *which* type was refused."""
    assert V._known_unsupported_download_extension(value) is not None


@pytest.mark.parametrize(
    "value",
    [
        "model.stl",  # supported
        "model.3mf",  # supported
        "",  # nothing to judge
        None,
        "https://example.com/download?id=123",  # extensionless: ambiguous, must not guess
        "model.unknownext",  # unknown but not on the refuse-list
        # Deliberately absent from the refuse-list: it names archive/document/
        # image types, not a security allowlist. Print-readiness is enforced
        # downstream by _reject_non_print_ready.
        "installer.exe",
    ],
)
def test_ambiguous_or_supported_extensions_are_not_rejected(value):
    """Guessing wrong here would refuse a legitimate download."""
    assert V._known_unsupported_download_extension(value) is None


def test_extension_is_read_after_percent_decoding():
    # A percent-encoded name must not smuggle a refused type past the check.
    assert V._known_unsupported_download_extension("https://example.com/notes%2Epdf") is not None


def test_reject_unsupported_extension_aborts_with_file_error(capsys):
    norm_url = "https://example.com/norm.rar"
    dl_url = "https://cdn.example.com/dl.rar"
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_download_extension(_args(), URL, norm_url, dl_url, "archive.rar")
    assert getattr(excinfo.value, "exit_code", None) == EXIT_FILE_ERROR
    assert capsys.readouterr().out == ""

    payload = excinfo.value.to_error_payload("download")
    assert payload["status"] == "error"
    assert payload["command"] == "download"
    assert payload["failed_step"] == "validate"
    assert payload["extension"] == ".rar"
    assert payload["source"] == URL
    assert payload["normalized_source"] == norm_url
    assert payload["download_url"] == dl_url
    assert payload["error"] and not payload["error"].startswith("Command failed")
    assert ".rar" in payload["error"]
    assert ".stl" in payload["error"]
    assert ".zip" in payload["error"]
    assert "None" not in payload["error"]


def test_reject_unsupported_extension_honours_the_caller_step(capsys):
    # The same refusal happens mid-download after a redirect; the step must say so.
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_download_extension(_args(), URL, None, URL, "archive.rar", failed_step="download")
    assert capsys.readouterr().out == ""
    assert excinfo.value.to_error_payload("download")["failed_step"] == "download"


def test_reject_unsupported_extension_is_a_no_op_for_supported_types(capsys):
    V._reject_unsupported_download_extension(_args(), URL, None, URL, "model.stl")
    assert capsys.readouterr().out == ""


def test_rejection_redacts_credentials_in_the_url(capsys):
    # Username-only + IP host: exercises the userinfo-stripping path without
    # writing a literal `user:pass@host` or email into the repo, which
    # tests/privacy_smoke.py rejects. Same convention as the sibling tests in
    # test_job.py and test_mqtt_print_and_setup.py.
    creds_src = "http://user@127.0.0.1/src.rar"
    creds_norm = "https://user@127.0.0.1/norm.rar"
    creds_dl = "https://user@127.0.0.1/dl.rar"
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_download_extension(_args(), creds_src, creds_norm, creds_dl, "archive.rar")
    assert capsys.readouterr().out == ""
    payload = excinfo.value.to_error_payload("download")
    assert payload["source"] == "http://127.0.0.1/src.rar"
    assert payload["normalized_source"] == "https://127.0.0.1/norm.rar"
    assert payload["download_url"] == "https://127.0.0.1/dl.rar"
    assert "user@" not in json.dumps(payload), "userinfo leaked into the error envelope"


# --- unsupported content type ------------------------------------------------


@pytest.mark.parametrize(
    "content_type",
    ["image/png", "image/jpeg", "IMAGE/PNG", "image/png; charset=binary", "application/pdf", "text/plain"],
)
def test_clearly_unsupported_content_types_are_named(content_type):
    assert V._known_unsupported_content_type(content_type) is not None


@pytest.mark.parametrize(
    "content_type",
    [
        "",
        None,
        "application/octet-stream",
        "model/stl",
        # text/html must pass: it is the HTML-scrape path, where the page is
        # parsed for a direct model-file link rather than refused.
        "text/html",
    ],
)
def test_ambiguous_content_types_are_allowed_through(content_type):
    """Most servers send octet-stream for model files; refusing it breaks downloads."""
    assert V._known_unsupported_content_type(content_type) is None


@pytest.mark.parametrize(
    ("raw_header", "expected"),
    [
        ("image/png; charset=utf-8", "image/png"),
        ("application/pdf; charset=utf-8; boundary=x", "application/pdf"),
    ],
)
def test_content_type_parameters_are_ignored_when_matching(raw_header, expected):
    assert V._known_unsupported_content_type(raw_header) == expected


def test_reject_unsupported_content_type_reports_the_download_step(capsys):
    norm_url = "https://example.com/norm"
    dl_url = "https://cdn.example.com/dl"
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_content_type(_args(), URL, norm_url, dl_url, "image/png")
    assert getattr(excinfo.value, "exit_code", None) == EXIT_FILE_ERROR
    assert capsys.readouterr().out == ""

    payload = excinfo.value.to_error_payload("download")
    # It failed after the request went out, so this is `download`, not `validate`.
    assert payload["failed_step"] == "download"
    assert payload["content_type"] == "image/png"
    assert payload["source"] == URL
    assert payload["normalized_source"] == norm_url
    assert payload["download_url"] == dl_url
    assert payload["error"] and not payload["error"].startswith("Command failed")


def test_reject_unsupported_content_type_is_a_no_op_when_ambiguous(capsys):
    V._reject_unsupported_content_type(_args(), URL, None, URL, "application/octet-stream")
    assert capsys.readouterr().out == ""


# --- the error envelope is recorded even without --json ----------------------


def test_failure_detail_is_recorded_for_non_json_callers(capsys):
    """`job` reads the last error payload to build its own envelope.

    Without --json nothing is printed, but the detail must still be captured or
    a pipeline failure loses the reason it failed.
    """
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_download_extension(Namespace(json=False), URL, None, URL, "archive.rar")
    assert capsys.readouterr().out == ""
    payload = excinfo.value.to_error_payload("download")
    assert payload["failed_step"] == "validate"
    assert payload["extension"] == ".rar"


# --- _names_a_model_file ----------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/cube.stl",
        "https://example.com/cube.step",
        "https://example.com/cube.stp",
        "https://example.com/cube.obj",
        "https://example.com/cube.3mf",
        "https://example.com/cube.gcode",
        "https://example.com/CUBE.STL",
        "https://example.com/Part.3MF",
        "https://example.com/print.GCode",
        "https://example.com/files/cube.stl?download=1&token=abc#section",
        "https://example.com/files/my%20cube.3mf?v=2",
        "https://example.com/nested/path/part.step#top",
    ],
)
def test_names_a_model_file_accepts_supported_extensions(url):
    assert V._names_a_model_file(url) is True


@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        "https://printables.com/model/123",
        "https://example.com/",
        "https://example.com/?id=42",
        "https://example.com/download?file=cube.stl",  # query param, not path
        "https://example.com/archive.zip",  # archive, not a text/direct model file
        "https://example.com/notes.txt",
        "https://example.com/preview.png",
        "http://[::1/cube.stl",  # malformed URL
    ],
)
def test_names_a_model_file_rejects_non_model_urls(url):
    assert V._names_a_model_file(url) is False


# --- _iri_to_uri ------------------------------------------------------------


def test_iri_to_uri_passthrough_for_ascii_and_existing_escapes():
    ascii_url = "https://example.com/files/my%20model.stl?a=1&b=hello%2Bworld#part-1"
    assert V._iri_to_uri(ascii_url) == ascii_url


def test_iri_to_uri_encodes_non_ascii_path_query_and_fragment():
    iri = "https://example.com/files/модель 1.stl?tag=деталь&lang=ru#a=1&секция=2"
    uri = V._iri_to_uri(iri)
    assert uri.isascii()
    assert uri.startswith("https://example.com/files/")
    assert "%D0%BC%D0%BE%D0%B4%D0%B5%D0%BB%D1%8C%201.stl" in uri
    assert "?tag=%D0%B4%D0%B5%D1%82%D0%B0%D0%BB%D1%8C&lang=ru" in uri
    assert uri.endswith("#a=1&%D1%81%D0%B5%D0%BA%D1%86%D0%B8%D1%8F=2")


def test_iri_to_uri_preserves_existing_percent_escapes_with_unicode():
    iri = "https://example.com/my%20files/résumé.3mf"
    uri = V._iri_to_uri(iri)
    assert uri == "https://example.com/my%20files/r%C3%A9sum%C3%A9.3mf"
    assert "%2520" not in uri


# --- _looks_like_url & _normalize_url_input ---------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("https://example.com/a.stl", True),
        ("http://[::1/x.stl", True),
        ("\nhttps://example.com/a.stl", True),
        ("://noscheme.example/a.stl", False),
        ("model.stl", False),
        ("./model.stl", False),
    ],
)
def test_looks_like_url_variants(raw, expected):
    assert V._looks_like_url(raw) is expected


def test_normalize_url_input_respects_local_paths_and_existing_files(tmp_path):
    assert V._normalize_url_input("https://example.com/a.stl") == "https://example.com/a.stl"
    assert V._normalize_url_input("www.example://foo") == "www.example://foo"
    assert V._normalize_url_input("/tmp/model.stl") == "/tmp/model.stl"
    assert V._normalize_url_input("./example.com/model.stl") == "./example.com/model.stl"
    assert V._normalize_url_input(".hidden.com/model.stl") == ".hidden.com/model.stl"
    assert V._normalize_url_input("~/model.stl") == "~/model.stl"
    assert V._normalize_url_input("$HOME/model.stl") == "$HOME/model.stl"
    assert V._normalize_url_input("model.stl") == "model.stl"
    assert V._normalize_url_input("www.example.com") == "https://www.example.com"
    assert V._normalize_url_input("WWW.example.com") == "WWW.example.com"
    assert V._normalize_url_input("www.example.com/model.stl") == "https://www.example.com/model.stl"
    assert V._normalize_url_input("Example.COM/model.stl") == "https://Example.COM/model.stl"
    assert V._normalize_url_input("example.com:8080/model.stl") == "https://example.com:8080/model.stl"

    # An existing local path that happens to match domain/path shape stays local.
    local_dir = tmp_path / "example.com"
    local_dir.mkdir()
    local_file = local_dir / "model.stl"
    local_file.write_text("solid x\nendsolid x\n", encoding="utf-8")
    assert V._normalize_url_input(str(local_file)) == str(local_file)

    # Schemeless credential URL gets https:// prepended.
    schemeless_cred = "user" + "@" + "example.com/model.stl"
    assert V._normalize_url_input(schemeless_cred) == "https://" + schemeless_cred


# --- _validate_http_url_or_exit & _validate_download_url_or_exit ------------


@pytest.mark.parametrize(
    "valid_url",
    [
        "http://example.com/cube.stl",
        "https://example.com/cube.stl",
        "HTTPS://example.com:443/cube.stl",
        "http://example.com:1/cube.stl",
        "https://example.com:65535/cube.stl",
        "http://[::1]:8080/cube.stl",
        "https://[2001:db8::1]/cube.stl",
    ],
)
def test_validate_http_url_or_exit_accepts_valid_urls(valid_url):
    assert V._is_http_url(valid_url) is True
    V._validate_http_url_or_exit(valid_url)


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        None,
        "https://example.com/a\x00b.stl",
        "https://example.com/a\x1fb.stl",
        "https://example.com/a\x7fb.stl",
        "ftp://example.com/cube.stl",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "example.com/cube.stl",
        "https:///cube.stl",
        "http://",
        "http://[::1/cube.stl",
    ],
)
def test_validate_http_url_or_exit_rejects_invalid_urls(bad_url):
    assert V._is_http_url(bad_url) is False
    with pytest.raises(BambuError) as excinfo:
        V._validate_http_url_or_exit(bad_url)
    assert excinfo.value.exit_code == 5
    assert excinfo.value.failed_step == "validate"
    assert str(excinfo.value) and not str(excinfo.value).startswith("Command failed")


@pytest.mark.parametrize(
    "bad_port_url",
    [
        "http://example.com:99999/cube.stl",
        "http://example.com:abc/cube.stl",
    ],
)
def test_validate_http_url_or_exit_rejects_invalid_ports(bad_port_url):
    with pytest.raises(BambuError) as excinfo:
        V._validate_http_url_or_exit(bad_port_url)
    assert excinfo.value.exit_code == 5
    assert excinfo.value.failed_step == "validate"
    assert str(excinfo.value) and not str(excinfo.value).startswith("Command failed")


@pytest.mark.parametrize(
    ("cred_url", "secret"),
    [
        ("http://" + "user" + "@127.0.0.1/cube.stl", "user@"),
        ("http://" + ":s3cr3t" + "@127.0.0.1/cube.stl", "s3cr3t"),
        ("http://" + "user:s3cr3t" + "@127.0.0.1/cube.stl", "s3cr3t"),
        ("http://" + "user:1234/s3cr3t" + "@127.0.0.1/cube.stl", "s3cr3t"),
        ("http://" + "user:pa/s3cr3t" + "@127.0.0.1/cube.stl", "s3cr3t"),
        ("http://" + "user:pa?s3cr3t" + "@127.0.0.1/cube.stl", "s3cr3t"),
    ],
)
def test_validate_http_url_or_exit_rejects_credentials_without_leaking_secret(cred_url, secret):
    with pytest.raises(BambuError) as excinfo:
        V._validate_http_url_or_exit(cred_url)
    assert excinfo.value.exit_code == 5
    assert excinfo.value.failed_step == "validate"
    assert str(excinfo.value) and not str(excinfo.value).startswith("Command failed")
    assert secret not in str(excinfo.value)


@pytest.mark.parametrize(
    ("bad_url", "expected_in_msg"),
    [
        ("https://example.com/a\nb.stl", "control characters"),
        ("http://[::1/cube.stl", "malformed host"),
        ("ftp://example.com/cube.stl", "ftp"),
        ("example.com/cube.stl", "none"),
        ("https:///cube.stl", "missing host"),
        ("http://" + "user:1234/s3cr3t" + "@127.0.0.1/cube.stl", "credentials"),
        ("http://example.com:abc/cube.stl", "port"),
    ],
)
def test_validate_http_url_or_exit_logs_diagnostic_on_every_rejection_branch(bad_url, expected_in_msg):
    errors = []

    class _Recorder:
        def error(self, text):
            errors.append(text)

    set_logger(_Recorder())
    try:
        with pytest.raises(BambuError) as excinfo:
            V._validate_http_url_or_exit(bad_url)
    finally:
        reset_logger()

    assert len(errors) == 1
    assert isinstance(errors[0], str) and errors[0] == str(excinfo.value)
    assert expected_in_msg in errors[0].lower()
    assert "s3cr3t" not in errors[0]


def test_validate_download_url_or_exit_attaches_redacted_fields_and_step():
    # Valid URL passes cleanly.
    V._validate_download_url_or_exit(
        _args(),
        "https://example.com/cube.stl",
        None,
        "https://example.com/cube.stl",
        "validate",
        "Invalid URL",
    )

    cred_source = "http://" + "user:s3cr3t" + "@127.0.0.1/cube.stl"
    cred_norm = "https://" + "user:s3cr3t" + "@127.0.0.1/cube.stl"
    cred_dl = "ftp://" + "user:s3cr3t" + "@127.0.0.1/cube.stl"

    with pytest.raises(BambuError) as excinfo:
        V._validate_download_url_or_exit(_args(), cred_source, cred_norm, cred_dl, "download", "Invalid URL")

    payload = excinfo.value.to_error_payload("download")
    assert payload["status"] == "error"
    assert payload["command"] == "download"
    assert payload["exit_code"] == 5
    assert payload["failed_step"] == "download"
    assert "s3cr3t" not in json.dumps(payload)
    assert payload["source"] == "http://127.0.0.1/cube.stl"
    assert payload["normalized_source"] == "https://127.0.0.1/cube.stl"
    assert payload["download_url"] == "ftp://127.0.0.1/cube.stl"
    assert payload["error"] not in ("", "None") and not payload["error"].startswith("Command failed")


def test_validate_download_url_or_exit_falls_back_to_validate_step_when_none():
    with pytest.raises(BambuError) as excinfo:
        V._validate_download_url_or_exit(
            _args(), "ftp://example.com/a.stl", None, "ftp://example.com/a.stl", None, "Bad"
        )
    payload = excinfo.value.to_error_payload("download")
    assert payload["failed_step"] == "validate"
    assert payload["exit_code"] == 5


# --- _validate_max_download_mb_or_exit --------------------------------------


def test_validate_max_download_mb_or_exit_valid_boundaries():
    from bambu_cli.constants import DEFAULT_MAX_DOWNLOAD_MB

    assert V._validate_max_download_mb_or_exit(Namespace()) == DEFAULT_MAX_DOWNLOAD_MB * 1024 * 1024
    assert V._validate_max_download_mb_or_exit(Namespace(max_download_mb=1)) == 1024 * 1024
    assert V._validate_max_download_mb_or_exit(Namespace(max_download_mb=DEFAULT_MAX_DOWNLOAD_MB)) == (
        DEFAULT_MAX_DOWNLOAD_MB * 1024 * 1024
    )
    assert V._validate_max_download_mb_or_exit(Namespace(max_download_mb="10")) == 10 * 1024 * 1024


@pytest.mark.parametrize("bad_value", [None, 0, -1, -2048, False, "abc", "", float("inf")])
def test_validate_max_download_mb_or_exit_rejects_non_positive_or_invalid(bad_value):
    args = Namespace(max_download_mb=bad_value)
    assert V._max_download_mb_error(args) is not None
    with pytest.raises(BambuError) as excinfo:
        V._validate_max_download_mb_or_exit(args)
    assert excinfo.value.exit_code == 5
    assert excinfo.value.failed_step == "validate"
    assert str(excinfo.value).startswith("--max-download-mb ")


# --- _reject_oversized_download ---------------------------------------------


@pytest.mark.parametrize("content_length", [None, 5 * 1024 * 1024, 1024 * 1024 + 1])
def test_reject_oversized_download_aborts_with_redacted_envelope(content_length):
    cred_src = "https://" + "user:s3cr3t" + "@127.0.0.1/src.stl"
    cred_norm = "https://" + "user:s3cr3t" + "@127.0.0.1/norm.stl"
    cred_dl = "https://" + "user:s3cr3t" + "@127.0.0.1/big.stl"
    max_bytes = 1024 * 1024
    received = 1024 * 1024 + 1

    with pytest.raises(BambuError) as excinfo:
        V._reject_oversized_download(
            _args(),
            cred_src,
            cred_norm,
            cred_dl,
            "/tmp/big.stl",
            received,
            max_bytes,
            content_length=content_length,
        )

    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    payload = excinfo.value.to_error_payload("download")
    assert payload["status"] == "error"
    assert payload["command"] == "download"
    assert payload["exit_code"] == EXIT_FILE_ERROR
    assert payload["failed_step"] == "download"
    assert payload["source"] == "https://127.0.0.1/src.stl"
    assert payload["normalized_source"] == "https://127.0.0.1/norm.stl"
    assert payload["download_url"] == "https://127.0.0.1/big.stl"
    assert payload["path"] == "/tmp/big.stl"
    assert payload["received_bytes"] == received
    assert payload["content_length"] == content_length
    assert payload["max_download_bytes"] == max_bytes
    assert "s3cr3t" not in json.dumps(payload)
    assert "1 MB" in payload["error"]
    assert not payload["error"].startswith("Command failed")
    if content_length is not None:
        assert str(content_length) in payload["error"]
    else:
        assert "None" not in payload["error"]


@pytest.mark.parametrize("content_length", [None, 5 * 1024 * 1024])
def test_reject_oversized_download_logs_limit_error(content_length):
    errors = []

    class _Recorder:
        def error(self, text):
            errors.append(text)

    set_logger(_Recorder())
    try:
        with pytest.raises(BambuError) as excinfo:
            V._reject_oversized_download(
                _args(),
                URL,
                None,
                URL,
                "/tmp/big.stl",
                1024 * 1024 + 1,
                1024 * 1024,
                content_length=content_length,
            )
    finally:
        reset_logger()

    assert len(errors) == 1
    assert isinstance(errors[0], str) and errors[0] == str(excinfo.value)
    assert "1 MB" in errors[0]


# --- _reject_unsupported_content_type (additional invariants) ---------------


@pytest.mark.parametrize(
    ("content_type", "url"),
    [
        ("application/json", "https://example.com/cube.stl"),
        ("application/json; charset=utf-8", "https://example.com/cube.stl"),
        ("text/xml", "https://example.com/cube.stl"),
        ("text/csv", "https://example.com/cube.stl"),
        ("text/plain", "https://example.com/model/123"),
        ("text/plain; charset=utf-8", "https://example.com/archive.zip"),
        ("image/svg+xml", "https://example.com/cube.stl"),
    ],
)
def test_reject_unsupported_content_type_rejects_disallowed_or_ambiguous_text(content_type, url):
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_content_type(_args(), url, None, url, content_type)
    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    payload = excinfo.value.to_error_payload("download")
    assert payload["failed_step"] == "download"
    assert payload["content_type"] == content_type.split(";", 1)[0].strip().lower()


@pytest.mark.parametrize(
    ("content_type", "url"),
    [
        ("text/plain", "https://example.com/cube.stl"),
        ("text/plain; charset=utf-8", "https://example.com/part.obj"),
        ("text/plain", "https://example.com/part.step"),
        ("text/plain", "https://example.com/print.gcode"),
        ("text/html; charset=utf-8", "https://example.com/model/123"),
        ("application/zip", "https://example.com/files.zip"),
        ("", "https://example.com/cube.stl"),
        (None, "https://example.com/cube.stl"),
    ],
)
def test_reject_unsupported_content_type_allows_model_text_and_html(content_type, url):
    V._reject_unsupported_content_type(_args(), url, None, url, content_type)


def test_reject_unsupported_content_type_redacts_credentials():
    cred_src = "https://" + "user:s3cr3t" + "@127.0.0.1/src/123"
    cred_norm = "https://" + "user:s3cr3t" + "@127.0.0.1/norm/123"
    cred_dl = "https://" + "user:s3cr3t" + "@127.0.0.1/dl/123"
    with pytest.raises(BambuError) as excinfo:
        V._reject_unsupported_content_type(_args(), cred_src, cred_norm, cred_dl, "application/json")
    payload = excinfo.value.to_error_payload("download")
    assert payload["source"] == "https://127.0.0.1/src/123"
    assert payload["normalized_source"] == "https://127.0.0.1/norm/123"
    assert payload["download_url"] == "https://127.0.0.1/dl/123"
    assert "s3cr3t" not in json.dumps(payload)
