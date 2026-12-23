"""Hardening regression tests for the bambu_cli.download package.

Covers redirect revalidation (SSRF + extension), the explicit redirect hop cap,
mid-stream size enforcement, short-read detection, empty-file rejection, and
Content-Disposition filename hardening (RFC 2231 decoding + extension re-check).

Ground rules (CONTRIBUTING.md, Writing tests): patch functions in the module that
injects collaborators into _cmd_download, patch runtime state via settings_ctx,
never touch the network.
"""

import io
import os
import socket
import sys
import types
import urllib.error
import zipfile
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli import download, utils
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.download import extract as download_extract
from bambu_cli.errors import BambuError
from bambu_cli.printables import PrintablesResolution


def _args(tmp_path, url, **overrides):
    base = dict(
        url=url,
        output=str(tmp_path),
        name=None,
        max_download_mb=1,
        json=False,
        progress=False,
    )
    base.update(overrides)
    return types.SimpleNamespace(**base)


def _mock_opener(mock_resp):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value = mock_resp
    return opener


def _base_resp(url, body=b"x" * 100, content_type="model/stl", content_disposition=None):
    resp = MagicMock()
    resp.geturl.return_value = url

    def getheader(name, default=None):
        headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "Content-Disposition": content_disposition,
        }
        return headers.get(name, default)

    resp.getheader.side_effect = getheader
    chunks = [body]

    def read(n=-1):
        if not chunks:
            return b""
        chunk = chunks.pop(0)
        return chunk

    resp.read.side_effect = read
    return resp


# ---------------------------------------------------------------------------
# Redirect hop cap
# ---------------------------------------------------------------------------


def test_redirect_hop_cap_enforced():
    """More than MAX_DOWNLOAD_REDIRECT_HOPS hops must raise a clear URLError."""
    req = types.SimpleNamespace(
        full_url="https://example.com/start", _bambu_redirect_hops=download.MAX_DOWNLOAD_REDIRECT_HOPS
    )
    handler = download.SafeHTTPRedirectHandler()
    with pytest.raises(urllib.error.URLError) as excinfo:
        handler.redirect_request(req, None, 302, "Found", {}, "https://example.com/next")
    assert "Too many redirects" in str(excinfo.value)


def test_safe_opener_uses_capped_redirect_handler():
    import urllib.request

    opener = download.build_safe_opener()
    handler_types = [type(h) for h in opener.handlers]
    assert download.SafeHTTPRedirectHandler in handler_types
    # A plain HTTPRedirectHandler (no hop cap) must not also be registered.
    assert urllib.request.HTTPRedirectHandler not in handler_types


# ---------------------------------------------------------------------------
# Redirect revalidation: SSRF + extension
# ---------------------------------------------------------------------------


def test_redirect_to_private_ip_blocked(tmp_path):
    """A redirected connection resolving to a private IP must be refused,
    same as the initial hop (per-hop SSRF check via _get_safe_connection)."""
    addr_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]
    download._dns_cache.clear()
    with patch("socket.getaddrinfo", return_value=addr_info), pytest.raises(urllib.error.URLError):
        download._get_safe_connection("internal.example.com", 443, 5, None)
    download._dns_cache.clear()


def test_redirected_url_with_unsupported_extension_rejected(tmp_path):
    """If the response's final (post-redirect) URL has a disallowed
    extension, the download must be rejected even though the original URL
    looked fine."""
    original_url = "https://example.com/model.stl"
    final_url = "https://example.com/payload.pdf"
    resp = _base_resp(final_url)
    opener = _mock_opener(resp)
    args = _args(tmp_path, original_url)

    with pytest.raises((SystemExit, BambuError)) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert getattr(excinfo.value, "exit_code", getattr(excinfo.value, "code", None)) == EXIT_FILE_ERROR
    leftovers = [p for p in tmp_path.iterdir() if p.stat().st_size > 0]
    assert not leftovers, f"partial download not cleaned up: {leftovers}"


def test_redirected_url_with_a_non_http_scheme_is_rejected_before_any_write(tmp_path):
    """The final (post-redirect) URL is re-validated like the original one. This
    line went green with the validation replaced by a no-op, so pin it: a
    response whose final URL is not http(s) must abort as a command error."""
    from bambu_cli.constants import EXIT_COMMAND_ERROR

    original_url = "https://example.com/model.stl"
    resp = _base_resp("ftp://example.com/model.stl")
    opener = _mock_opener(resp)
    args = _args(tmp_path, original_url)

    with pytest.raises((SystemExit, BambuError)) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert getattr(excinfo.value, "exit_code", getattr(excinfo.value, "code", None)) == EXIT_COMMAND_ERROR
    leftovers = [p for p in tmp_path.iterdir() if p.stat().st_size > 0]
    assert not leftovers, f"partial download not cleaned up: {leftovers}"


# ---------------------------------------------------------------------------
# Mid-stream size enforcement / short reads / empty files
# ---------------------------------------------------------------------------


def test_mid_stream_oversize_deletes_partial_file(tmp_path):
    """Even without a Content-Length header, exceeding max_download_mb mid
    stream must abort and remove the partial file."""
    url = "https://example.com/model.stl"
    resp = MagicMock()
    resp.geturl.return_value = url
    resp.getheader.return_value = None
    resp.read.side_effect = lambda n: b"x" * n  # endless stream
    opener = _mock_opener(resp)
    args = _args(tmp_path, url, max_download_mb=1)

    with pytest.raises((SystemExit, BambuError)) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert getattr(excinfo.value, "exit_code", getattr(excinfo.value, "code", None)) == EXIT_FILE_ERROR
    leftovers = [p for p in tmp_path.iterdir() if p.stat().st_size > 0]
    assert not leftovers, f"partial download not cleaned up: {leftovers}"


def test_short_read_detected_and_partial_removed(tmp_path):
    """Content-Length promised more bytes than the body actually delivered."""
    url = "https://example.com/model.stl"
    resp = MagicMock()
    resp.geturl.return_value = url

    def getheader(name, default=None):
        if name == "Content-Length":
            return "1000"
        if name == "Content-Type":
            return "model/stl"
        return default

    resp.getheader.side_effect = getheader
    body_chunks = [b"only-part-of-the-data"]

    def read(n=-1):
        if body_chunks:
            return body_chunks.pop(0)
        return b""

    resp.read.side_effect = read
    opener = _mock_opener(resp)
    args = _args(tmp_path, url, max_download_mb=100)

    with pytest.raises((SystemExit, BambuError)) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert getattr(excinfo.value, "exit_code", getattr(excinfo.value, "code", None)) == EXIT_NETWORK_ERROR
    leftovers = [p for p in tmp_path.iterdir() if p.stat().st_size > 0]
    assert not leftovers, f"partial download not cleaned up: {leftovers}"


def test_empty_download_rejected(tmp_path):
    url = "https://example.com/model.stl"
    resp = _base_resp(url, body=b"", content_type="model/stl")
    # Content-Length of 0 with no bytes at all.
    resp.getheader.side_effect = lambda name, default=None: {
        "Content-Type": "model/stl",
        "Content-Length": "0",
    }.get(name, default)
    resp.read.side_effect = lambda n=-1: b""
    opener = _mock_opener(resp)
    args = _args(tmp_path, url, max_download_mb=100)

    with pytest.raises((SystemExit, BambuError)) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert getattr(excinfo.value, "exit_code", getattr(excinfo.value, "code", None)) == EXIT_FILE_ERROR
    leftovers = [p for p in tmp_path.iterdir() if p.stat().st_size > 0]
    assert not leftovers, f"partial download not cleaned up: {leftovers}"


# ---------------------------------------------------------------------------
# Content-Disposition filename hardening
# ---------------------------------------------------------------------------


def test_rfc2231_filename_star_decoded_and_sanitized():
    """filename* (RFC 2231/5987) must be decoded and then sanitized just like
    a plain filename (path separators / traversal stripped)."""
    value = "attachment; filename*=UTF-8''..%2F%2Fetc%2Fpasswd%2Fmodel.stl"
    result = download._filename_from_content_disposition(value)
    assert result is not None
    assert "/" not in result
    assert ".." not in result
    assert result.endswith(".stl")


def test_content_disposition_disallowed_extension_not_smuggled(tmp_path):
    """A Content-Disposition header must not be able to smuggle a disallowed
    extension onto the saved file: the allowlist is re-applied to the final
    effective filename, forcing a supported extension regardless of what the
    header claims."""
    from bambu_cli.constants import DOWNLOADABLE_EXTENSIONS

    url = "https://example.com/download?id=1"  # no extension in URL itself
    resp = _base_resp(
        url,
        content_type="application/octet-stream",
        content_disposition='attachment; filename="payload.exe"',
    )
    opener = _mock_opener(resp)
    args = _args(tmp_path, url, max_download_mb=100)

    outpath = download._cmd_download(args, opener_factory=lambda: opener)

    assert not outpath.endswith(".exe")
    assert os.path.splitext(outpath)[1].lower() in DOWNLOADABLE_EXTENSIONS


def test_html_link_extractor_ignores_malformed_ipv6_url_and_finds_valid_stl():
    """A malformed IPv6 href causing urlparse() ValueError must not abort finding a later valid .stl link."""
    html_bytes = (
        b"<html><body>"
        b'<a href="http://[::1/foo">broken</a>'
        b'<a href="https://example.com/files/bracket.stl">valid</a>'
        b"</body></html>"
    )
    resolved_url, resolved_name = download._resolve_html_model_link(html_bytes, "https://example.com/page")
    assert resolved_url == "https://example.com/files/bracket.stl"
    assert resolved_name == "bracket.stl"


def test_html_link_extractor_returns_none_when_only_malformed_ipv6_url_present():
    html_bytes = b'<html><body><a href="http://[::1/foo">broken</a></body></html>'
    assert download._resolve_html_model_link(html_bytes, "https://example.com/page") == (None, None)


# ---------------------------------------------------------------------------
# Redirect / Printables / HTML / Content-Disposition / Progress hardening
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _reset_json_state_p0():
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    yield
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_zip_url_redirecting_to_direct_stl_saves_directly(tmp_path):
    """A .zip URL that redirects to a direct .stl (non-zip Content-Type) must save directly, not run BadZipFile."""
    stl_body = b"solid redirected\nendsolid redirected\n"
    resp = _base_resp("https://cdn.example.com/cube.stl", body=stl_body, content_type="model/stl")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/bundle.zip", max_download_mb=10)

    outpath = download._cmd_download(args, opener_factory=lambda: opener)

    assert os.path.basename(outpath) == "cube.stl"
    assert os.path.isfile(outpath)
    with open(outpath, "rb") as fh:
        assert fh.read() == stl_body
    leftover_temps = [p.name for p in tmp_path.iterdir() if p.name.startswith(".bambu-download-")]
    assert leftover_temps == []


def test_zip_url_redirecting_to_direct_model_with_unsupported_content_type_rejected(tmp_path):
    """When .zip redirects to .stl but returns image/png, _reject_unsupported_content_type must fire."""
    resp = _base_resp("https://cdn.example.com/cube.stl", body=b"PNG", content_type="image/png")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/bundle.zip", max_download_mb=10)

    with pytest.raises(BambuError) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    assert excinfo.value.failed_step == "download"
    assert list(tmp_path.iterdir()) == []


def test_zip_url_redirecting_to_stl_path_with_zip_content_type_still_extracts(tmp_path):
    """When .zip redirects to .stl path but Content-Type is application/zip, still extract the archive."""
    zip_body = _make_zip_bytes({"inner.3mf": b"3mf-content"})
    resp = _base_resp("https://cdn.example.com/cube.stl", body=zip_body, content_type="application/zip")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/bundle.zip", max_download_mb=10)

    result = download._cmd_download(args, opener_factory=lambda: opener)

    assert os.path.basename(result) == "inner.3mf"
    assert result.archive_entry == "inner.3mf"
    with open(result, "rb") as fh:
        assert fh.read() == b"3mf-content"


def test_printables_resolved_malformed_url_fails_validate_not_network(tmp_path):
    """A malformed Printables-resolved URL must be rejected in validate, not fail in urlparse() as network."""
    args = _args(tmp_path, "https://www.printables.com/model/123-box", json=True)
    bad_res = PrintablesResolution(ok=True, url="https://[::1/model.stl", filename="model.stl")

    with pytest.raises(BambuError) as excinfo:
        download._cmd_download(args, resolve_printables=lambda _u: bad_res)

    assert excinfo.value.exit_code == EXIT_COMMAND_ERROR
    assert excinfo.value.failed_step == "validate"


def test_progress_stop_called_when_add_task_raises(tmp_path):
    """If rich.progress.Progress.start() succeeds and add_task() raises, progress.stop() must still run."""
    fake_progress = MagicMock()
    fake_progress.add_task.side_effect = RuntimeError("rich terminal failure")
    fake_rich_progress = types.SimpleNamespace(
        BarColumn=MagicMock(),
        DownloadColumn=MagicMock(),
        Progress=MagicMock(return_value=fake_progress),
        TextColumn=MagicMock(),
        TimeRemainingColumn=MagicMock(),
        TransferSpeedColumn=MagicMock(),
    )
    resp = _base_resp("https://example.com/model.stl", body=b"solid x\n", content_type="model/stl")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/model.stl", json=False, progress=True)

    with patch.dict(sys.modules, {"rich.progress": fake_rich_progress}), pytest.raises(BambuError) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert excinfo.value.exit_code == EXIT_NETWORK_ERROR
    fake_progress.start.assert_called_once()
    fake_progress.stop.assert_called_once()
    assert list(tmp_path.iterdir()) == []


def test_redirect_renames_direct_model_and_cleans_old_placeholder(tmp_path):
    resp = _base_resp("https://cdn.example.com/final_model.stl", body=b"solid f\n", content_type="model/stl")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/initial_name.stl")

    outpath = download._cmd_download(args, opener_factory=lambda: opener)

    assert os.path.basename(outpath) == "final_model.stl"
    assert [p.name for p in tmp_path.iterdir()] == ["final_model.stl"]


def test_non_zip_url_with_zip_content_type_upgrades_and_extracts(tmp_path):
    zip_body = _make_zip_bytes({"part.stl": b"solid zip\n"})
    resp = _base_resp("https://example.com/download?id=9", body=zip_body, content_type="application/zip")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/download?id=9", max_download_mb=10)

    outpath = download._cmd_download(args, opener_factory=lambda: opener)

    assert os.path.basename(outpath) == "part.stl"
    assert [p.name for p in tmp_path.iterdir()] == ["part.stl"]


def test_zip_url_returning_html_resolves_linked_model(tmp_path):
    html = b'<html><body><a href="https://cdn.example.com/real.stl">Download STL</a></body></html>'
    html_resp = _base_resp("https://example.com/pack.zip", body=html, content_type="text/html; charset=utf-8")
    stl_resp = _base_resp("https://cdn.example.com/real.stl", body=b"solid real\n", content_type="model/stl")
    opener = MagicMock()
    opener.open.return_value.__enter__.side_effect = [html_resp, stl_resp]
    args = _args(tmp_path, "https://example.com/pack.zip", max_download_mb=10)

    outpath = download._cmd_download(args, opener_factory=lambda: opener)

    assert os.path.basename(outpath) == "real.stl"
    assert [p.name for p in tmp_path.iterdir()] == ["real.stl"]


def test_content_disposition_rename_with_and_without_name_flag(tmp_path):
    dir_auto = tmp_path / "auto"
    dir_auto.mkdir()
    resp_auto = _base_resp(
        "https://example.com/download?id=1",
        body=b"solid cd\n",
        content_type="application/octet-stream",
        content_disposition='attachment; filename="bracket.step"',
    )
    out_auto = download._cmd_download(
        _args(dir_auto, "https://example.com/download?id=1"),
        opener_factory=lambda: _mock_opener(resp_auto),
    )
    assert os.path.basename(out_auto) == "bracket.step"
    assert [p.name for p in dir_auto.iterdir()] == ["bracket.step"]

    dir_named = tmp_path / "named"
    dir_named.mkdir()
    resp_named = _base_resp(
        "https://example.com/download?id=2",
        body=b"solid named\n",
        content_type="application/octet-stream",
        content_disposition='attachment; filename="upstream.step"',
    )
    out_named = download._cmd_download(
        _args(dir_named, "https://example.com/download?id=2", name="my_custom"),
        opener_factory=lambda: _mock_opener(resp_named),
    )
    assert os.path.basename(out_named) == "my_custom.step"
    assert [p.name for p in dir_named.iterdir()] == ["my_custom.step"]


def test_html_three_hop_exhaustion_fails_resolve(tmp_path):
    html_pages = [
        _base_resp(
            "https://example.com/p1",
            body=b'<a href="https://example.com/p2.stl">next</a>',
            content_type="text/html",
        ),
        _base_resp(
            "https://example.com/p2.stl",
            body=b'<a href="https://example.com/p3.stl">next</a>',
            content_type="text/html",
        ),
        _base_resp(
            "https://example.com/p3.stl",
            body=b'<a href="https://example.com/p4.stl">next</a>',
            content_type="text/html",
        ),
    ]
    opener = MagicMock()
    opener.open.return_value.__enter__.side_effect = html_pages
    args = _args(tmp_path, "https://example.com/p1", json=True)

    with pytest.raises(BambuError) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    assert excinfo.value.failed_step == "resolve"
    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# ZIP extraction hardening (extract.py)
# ---------------------------------------------------------------------------


def test_extract_zip_model_cleans_placeholder_if_partial_path_fails(tmp_path):
    """If _download_partial_path fails after _noncolliding created outpath, no 0-byte placeholder may leak."""
    zip_path = tmp_path / "model.zip"
    zip_path.write_bytes(_make_zip_bytes({"cube.stl": b"solid cube\n"}))
    outdir = tmp_path / "out"
    outdir.mkdir()

    def _boom(_outpath):
        raise OSError("disk full before .part")

    with (
        patch.object(download_extract, "_download_partial_path", side_effect=_boom),
        pytest.raises(OSError, match="disk full"),
    ):
        download_extract._extract_zip_model(
            str(zip_path),
            str(outdir),
            types.SimpleNamespace(max_download_mb=1, name=None, file=None),
        )

    assert list(outdir.iterdir()) == []


def test_extract_zip_model_none_max_download_mb_falls_back_to_default(tmp_path):
    zip_path = tmp_path / "model.zip"
    zip_path.write_bytes(_make_zip_bytes({"cube.stl": b"solid cube\n"}))
    outdir = tmp_path / "out"
    outdir.mkdir()

    outpath, filename, archive_entry, size = download_extract._extract_zip_model(
        str(zip_path),
        str(outdir),
        types.SimpleNamespace(max_download_mb=None, name="override", file=None),
    )
    assert filename == "override.stl"
    assert archive_entry == "cube.stl"
    assert size == len(b"solid cube\n")
    assert os.path.isfile(outpath)


def test_extract_zip_model_rejects_header_bomb_midstream_bomb_and_empty_extracted(tmp_path):
    outdir = tmp_path / "out"
    outdir.mkdir()

    # 1) Header bomb (declared file_size > max_bytes)
    header_bomb_zip = tmp_path / "header_bomb.zip"
    with zipfile.ZipFile(header_bomb_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("big.stl", b"a" * (1024 * 1024 + 50))
    with pytest.raises(ValueError, match="exceeds the 1 MB safety limit"):
        download_extract._extract_zip_model(
            str(header_bomb_zip),
            str(outdir),
            types.SimpleNamespace(max_download_mb=1, name=None, file=None),
        )
    assert list(outdir.iterdir()) == []

    # 2) Mid-stream bomb (header lies small, actual stream > max_bytes)
    stream_bomb_zip = tmp_path / "stream_bomb.zip"
    stream_bomb_zip.write_bytes(_make_zip_bytes({"spoofed.stl": b"b" * 100}))

    class _SpoofZipFile(zipfile.ZipFile):
        def infolist(self):
            infos = super().infolist()
            for info in infos:
                info.file_size = 10
            return infos

        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            return io.BytesIO(b"b" * (1024 * 1024 + 10))

    with (
        patch.object(download_extract.zipfile, "ZipFile", _SpoofZipFile),
        pytest.raises(ValueError, match="exceeded the 1 MB safety limit"),
    ):
        download_extract._extract_zip_model(
            str(stream_bomb_zip),
            str(outdir),
            types.SimpleNamespace(max_download_mb=1, name=None, file=None),
        )
    assert list(outdir.iterdir()) == []

    # 3) 0-byte extracted stream (header lies > 0, stream returns 0 bytes)
    class _EmptyStreamZipFile(zipfile.ZipFile):
        def infolist(self):
            infos = super().infolist()
            for info in infos:
                info.file_size = 10
            return infos

        def open(self, name, mode="r", pwd=None, *, force_zip64=False):
            return io.BytesIO(b"")

    with (
        patch.object(download_extract.zipfile, "ZipFile", _EmptyStreamZipFile),
        pytest.raises(ValueError, match="ZIP member is empty"),
    ):
        download_extract._extract_zip_model(
            str(stream_bomb_zip),
            str(outdir),
            types.SimpleNamespace(max_download_mb=1, name=None, file=None),
        )
    assert list(outdir.iterdir()) == []


def test_extract_zip_model_ignores_junk_entries_without_promoting_to_model_stl(tmp_path):
    junk_zip = tmp_path / "junk.zip"
    junk_zip.write_bytes(
        _make_zip_bytes(
            {
                "subdir\\": b"not a model",
                "foo/..": b"not a model",
                "foo/   ": b"not a model",
                "foo/.": b"not a model",
                "dir.stl/": b"not a model",
                "dir.stl\\": b"not a model",
            }
        )
    )
    outdir = tmp_path / "out"
    outdir.mkdir()

    with pytest.raises(ValueError, match="did not contain a supported"):
        download_extract._extract_zip_model(
            str(junk_zip),
            str(outdir),
            types.SimpleNamespace(max_download_mb=1, name=None, file=None),
        )
    assert list(outdir.iterdir()) == []


# ---------------------------------------------------------------------------
# Wave 17 downloader hardening & branch regressions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content_type",
    [
        "text/html; charset=utf-8",
        "video/mp4",
        "image/png",
        "application/pdf",
    ],
)
def test_stream_url_to_temp_for_catalog_refuses_unsupported_content_type_before_streaming(tmp_path, content_type):
    from bambu_cli.download import downloader as D

    resp = _base_resp("https://example.com/bundle.zip", body=b"not-streamed", content_type=content_type)
    resp.read.side_effect = AssertionError("response body must not be read when content-type is rejected")
    opener = _mock_opener(resp)

    with (
        patch("bambu_cli.download.downloader.tempfile.gettempdir", return_value=str(tmp_path)),
        pytest.raises(ValueError, match="Unsupported source file type"),
    ):
        D._stream_url_to_temp_for_catalog(
            "https://example.com/bundle.zip",
            max_download_mb=1,
            opener_factory=lambda: opener,
        )

    resp.read.assert_not_called()
    opener.open.return_value.__exit__.assert_called_once()
    assert list(tmp_path.iterdir()) == []


def test_stream_url_to_temp_for_catalog_allows_text_plain_when_url_names_model_file(tmp_path):
    from bambu_cli.download import downloader as D

    resp = _base_resp("https://example.com/cube.stl", body=b"solid cube\nendsolid cube\n", content_type="text/plain")
    opener = _mock_opener(resp)

    with patch("bambu_cli.download.downloader.tempfile.gettempdir", return_value=str(tmp_path)):
        cat = D.inspect_source_catalog("https://example.com/cube.stl", opener_factory=lambda: opener)

    assert len(cat.entries) == 1
    assert cat.entries[0].name == "cube.stl"
    assert list(tmp_path.iterdir()) == []


def test_stream_url_to_temp_for_catalog_allows_text_plain_for_zip_archive_and_still_rejects_html_video(
    tmp_path, capsys
):
    from bambu_cli.download import downloader as D

    zip_body = _make_zip_bytes({"cube.stl": b"solid cube\nendsolid cube\n"})

    # 1) Direct _stream_url_to_temp_for_catalog with .zip URL served as text/plain
    resp_stream = _base_resp("https://example.com/archive.zip", body=zip_body, content_type="text/plain")
    with patch("bambu_cli.download.downloader.tempfile.gettempdir", return_value=str(tmp_path)):
        tmp_file, filename, size, is_archive = D._stream_url_to_temp_for_catalog(
            "https://example.com/archive.zip",
            max_download_mb=1,
            opener_factory=lambda: _mock_opener(resp_stream),
        )
    try:
        assert filename == "archive.zip"
        assert size == len(zip_body)
        assert is_archive is True
    finally:
        os.unlink(tmp_file)
    assert list(tmp_path.iterdir()) == []

    # 2) --list-files via _cmd_download with .zip URL served as text/plain
    resp_list = _base_resp("https://example.com/archive.zip", body=zip_body, content_type="text/plain")
    args = _args(tmp_path, "https://example.com/archive.zip", list_files=True, json=True)
    with patch("bambu_cli.download.downloader.tempfile.gettempdir", return_value=str(tmp_path)):
        result = download._cmd_download(args, opener_factory=lambda: _mock_opener(resp_list))
    assert result is None
    out = capsys.readouterr().out
    assert '"source_kind": "zip"' in out
    assert '"name": "cube.stl"' in out
    assert list(tmp_path.iterdir()) == []

    # 3) .zip URL served as text/html or video/mp4 is still rejected before streaming
    for rejected_ct in ("text/html", "video/mp4"):
        bad_resp = _base_resp("https://example.com/archive.zip", body=b"ignored", content_type=rejected_ct)
        bad_resp.read.side_effect = AssertionError("must not read body")
        with (
            patch("bambu_cli.download.downloader.tempfile.gettempdir", return_value=str(tmp_path)),
            pytest.raises(ValueError, match="Unsupported source file type"),
        ):
            D._stream_url_to_temp_for_catalog(
                "https://example.com/archive.zip",
                max_download_mb=1,
                opener_factory=lambda resp=bad_resp: _mock_opener(resp),
            )
        bad_resp.read.assert_not_called()
        assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("content_type", ["text/html", "video/mp4"])
def test_cmd_download_list_files_rejects_html_and_video_without_streaming(tmp_path, content_type):
    resp = _base_resp("https://example.com/archive.zip", body=b"ignored", content_type=content_type)
    resp.read.side_effect = AssertionError("must not read body")
    opener = _mock_opener(resp)
    args = _args(tmp_path, "https://example.com/archive.zip", list_files=True, json=True)

    with pytest.raises(BambuError) as excinfo:
        download._cmd_download(args, opener_factory=lambda: opener)

    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    assert excinfo.value.failed_step == "extract"
    resp.read.assert_not_called()


def test_preserved_multi_model_archive_prefers_content_disposition_stem_when_url_lacks_zip(tmp_path):
    zip_body = _make_zip_bytes(
        {
            "part1.stl": b"solid p1\nendsolid p1\n",
            "part2.stl": b"solid p2\nendsolid p2\n",
        }
    )
    resp = _base_resp(
        "https://example.com/download?id=42",
        body=zip_body,
        content_type="application/zip",
        content_disposition='attachment; filename="my_benchy_pack.zip"',
    )
    outpath = download._cmd_download(
        _args(tmp_path, "https://example.com/download?id=42", max_download_mb=10),
        opener_factory=lambda: _mock_opener(resp),
    )
    assert os.path.basename(outpath) == "part1.stl"
    assert (tmp_path / "my_benchy_pack.zip").is_file()
    assert not (tmp_path / "download.zip").exists()


def test_preserved_multi_model_archive_appends_zip_to_url_basename_without_cd(tmp_path):
    zip_body = _make_zip_bytes(
        {
            "part1.stl": b"solid p1\nendsolid p1\n",
            "part2.stl": b"solid p2\nendsolid p2\n",
        }
    )
    resp = _base_resp(
        "https://example.com/bundle",
        body=zip_body,
        content_type="application/zip",
    )
    outpath = download._cmd_download(
        _args(tmp_path, "https://example.com/bundle", max_download_mb=10),
        opener_factory=lambda: _mock_opener(resp),
    )
    assert os.path.basename(outpath) == "part1.stl"
    assert (tmp_path / "bundle.zip").is_file()


@patch("bambu_cli.logging_utils._BACKEND")
def test_list_files_http_error_404_and_403_with_close_failure(mock_log, tmp_path):
    class _BrokenCloseHTTPError(urllib.error.HTTPError):
        def close(self):
            raise OSError("close failed")

    opener_404 = MagicMock()
    opener_404.open.side_effect = urllib.error.HTTPError("https://example.com/a.zip", 404, "Not Found", {}, None)
    with pytest.raises(BambuError) as exc_404:
        download._cmd_download(
            _args(tmp_path, "https://example.com/a.zip", list_files=True, json=True),
            opener_factory=lambda: opener_404,
        )
    assert exc_404.value.exit_code == EXIT_NETWORK_ERROR
    assert any("does not exist" in c.args[0] for c in mock_log.info.call_args_list if c.args)

    opener_403 = MagicMock()
    opener_403.open.side_effect = _BrokenCloseHTTPError("https://example.com/a.zip", 403, "Forbidden", {}, None)
    with pytest.raises(BambuError) as exc_403:
        download._cmd_download(
            _args(tmp_path, "https://example.com/a.zip", list_files=True, json=True),
            opener_factory=lambda: opener_403,
        )
    assert exc_403.value.exit_code == EXIT_NETWORK_ERROR
    assert any("Access is forbidden" in c.args[0] for c in mock_log.info.call_args_list if c.args)


def test_download_defaults_to_tempdir_when_output_is_none(tmp_path):
    resp = _base_resp("https://example.com/cube.stl", body=b"solid cube\n", content_type="model/stl")
    args = _args(tmp_path, "https://example.com/cube.stl", output=None)
    with patch("bambu_cli.download.downloader.tempfile.gettempdir", return_value=str(tmp_path)):
        outpath = download._cmd_download(args, opener_factory=lambda: _mock_opener(resp))
    assert os.path.dirname(outpath) == str(tmp_path)
    assert (tmp_path / "cube.stl").is_file()


def test_printables_file_not_found_exits_with_file_error(tmp_path):
    args = _args(tmp_path, "https://www.printables.com/model/123-box", json=True)
    failure = PrintablesResolution(
        ok=False,
        reason="printables_file_not_found",
        error="File 'missing.stl' was not found.",
        remedy="Check --file.",
    )
    with pytest.raises(BambuError) as excinfo:
        download._cmd_download(args, resolve_printables=lambda _u: failure)
    assert excinfo.value.exit_code == EXIT_FILE_ERROR
    assert excinfo.value.failed_step == "resolve"


def test_printables_zip_redirecting_to_direct_stl_clears_stl_name_and_saves_stl(tmp_path):
    args = _args(tmp_path, "https://www.printables.com/model/123-box")
    resolution = PrintablesResolution(ok=True, url="https://example.com/archive.zip", filename="pack.zip")
    resp = _base_resp("https://cdn.example.com/actual.stl", body=b"solid actual\n", content_type="model/stl")

    outpath = download._cmd_download(
        args,
        opener_factory=lambda: _mock_opener(resp),
        resolve_printables=lambda _u: resolution,
    )
    assert os.path.basename(outpath) == "actual.stl"
    assert [p.name for p in tmp_path.iterdir()] == ["actual.stl"]


def test_invalid_content_length_ignored_and_download_succeeds(tmp_path):
    resp = _base_resp("https://example.com/cube.stl", body=b"solid cube\n", content_type="model/stl")
    orig_getheader = resp.getheader.side_effect
    resp.getheader.side_effect = lambda name, default=None: (
        "not-an-int" if name == "Content-Length" else orig_getheader(name, default)
    )
    outpath = download._cmd_download(
        _args(tmp_path, "https://example.com/cube.stl"),
        opener_factory=lambda: _mock_opener(resp),
    )
    assert os.path.basename(outpath) == "cube.stl"


def test_progress_bar_import_error_falls_back_gracefully(tmp_path):
    resp = _base_resp("https://example.com/cube.stl", body=b"solid cube\n", content_type="model/stl")
    args = _args(tmp_path, "https://example.com/cube.stl", json=False, progress=True)
    with patch.dict(sys.modules, {"rich.progress": None}):
        outpath = download._cmd_download(args, opener_factory=lambda: _mock_opener(resp))
    assert os.path.basename(outpath) == "cube.stl"


def test_archive_download_reports_extracting_stage_via_operation_control(tmp_path):
    from bambu_cli.operation import OperationControl

    stages: list[str] = []
    control = OperationControl(on_progress=lambda stage, _pct, _detail: stages.append(stage))
    zip_body = _make_zip_bytes({"part1.stl": b"solid p1\n"})
    resp = _base_resp("https://example.com/parts.zip", body=zip_body, content_type="application/zip")

    outpath = download._cmd_download(
        _args(tmp_path, "https://example.com/parts.zip", max_download_mb=10),
        opener_factory=lambda: _mock_opener(resp),
        control=control,
    )
    assert os.path.basename(outpath) == "part1.stl"
    assert "Extracting" in stages


def test_archive_list_zip_files_error_after_extraction_still_returns_model(tmp_path):
    zip_body = _make_zip_bytes({"part1.stl": b"solid p1\n"})
    resp = _base_resp("https://example.com/parts.zip", body=zip_body, content_type="application/zip")

    with patch("bambu_cli.download.downloader.list_zip_files", side_effect=OSError("reopen failed")):
        outpath = download._cmd_download(
            _args(tmp_path, "https://example.com/parts.zip", max_download_mb=10),
            opener_factory=lambda: _mock_opener(resp),
        )
    assert os.path.basename(outpath) == "part1.stl"
    assert [p.name for p in tmp_path.iterdir()] == ["part1.stl"]


def test_http_error_close_failure_is_ignored_during_download(tmp_path):
    class _BrokenCloseHTTPError(urllib.error.HTTPError):
        def close(self):
            raise OSError("close failed")

    opener = MagicMock()
    opener.open.side_effect = _BrokenCloseHTTPError("https://example.com/a.stl", 502, "Bad Gateway", {}, None)
    with pytest.raises(BambuError) as excinfo:
        download._cmd_download(
            _args(tmp_path, "https://example.com/a.stl", json=True),
            opener_factory=lambda: opener,
        )
    assert excinfo.value.exit_code == EXIT_NETWORK_ERROR
    assert list(tmp_path.iterdir()) == []


def test_system_exit_during_streaming_cleans_partial_and_placeholder(tmp_path):
    resp = _base_resp("https://example.com/model.stl", body=b"solid x\n", content_type="model/stl")
    resp.read.side_effect = SystemExit(42)
    opener = _mock_opener(resp)

    with pytest.raises(SystemExit) as excinfo:
        download._cmd_download(
            _args(tmp_path, "https://example.com/model.stl"),
            opener_factory=lambda: opener,
        )
    assert excinfo.value.code == 42
    assert list(tmp_path.iterdir()) == []
