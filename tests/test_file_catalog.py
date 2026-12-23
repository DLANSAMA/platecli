"""Unit tests for the shared file catalog model (bambu_cli.catalog)."""

from __future__ import annotations

import io
import json
import types
import zipfile
from unittest.mock import MagicMock

import pytest

from bambu_cli import utils
from bambu_cli.catalog import (
    CatalogEntry,
    FileCatalog,
    format_byte_size,
    format_catalog_entry,
)
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.download import downloader as D
from bambu_cli.download import extract as E
from bambu_cli.errors import BambuError
from bambu_cli.printables import PrintablesResolution


def _sample_catalog() -> FileCatalog:
    return FileCatalog(
        source="https://www.printables.com/model/123-box",
        source_kind="printables",
        title="Storage Box",
        entries=(
            CatalogEntry(index=1, name="body.stl", format="stl", size_bytes=2048, is_default=True, file_id="1"),
            CatalogEntry(index=2, name="lid.stl", format="stl", size_bytes=512, is_default=False, file_id="2"),
            CatalogEntry(index=3, name="insert.step", format="step", size_bytes=4096, is_default=False, file_id="3"),
        ),
    )


def _zip_catalog() -> FileCatalog:
    return FileCatalog(
        source="/tmp/parts.zip",
        source_kind="zip",
        entries=(
            CatalogEntry(
                index=1,
                name="part.stl",
                format="stl",
                size_bytes=3000,
                is_default=True,
                archive_path="v1/part.stl",
            ),
            CatalogEntry(
                index=2,
                name="part.stl",
                format="stl",
                size_bytes=1500,
                is_default=False,
                archive_path="v2/part.stl",
            ),
            CatalogEntry(
                index=3,
                name="clip.obj",
                format="obj",
                size_bytes=800,
                is_default=False,
                archive_path="clip.obj",
            ),
        ),
    )


def test_format_byte_size():
    assert format_byte_size(0) == "0 B"
    assert format_byte_size(-5) == "0 B"
    assert format_byte_size(512) == "512 B"
    assert format_byte_size(2048) == "2 KB"
    assert format_byte_size(2 * 1024 * 1024 + 512 * 1024) == "2.5 MB"


def test_format_catalog_entry_marks_default_and_nested_path():
    default_entry = CatalogEntry(index=1, name="body.stl", format="stl", size_bytes=2048, is_default=True)
    assert format_catalog_entry(default_entry) == "body.stl (STL, 2 KB) [default]"

    nested_entry = CatalogEntry(
        index=2,
        name="lid.stl",
        format="stl",
        size_bytes=512,
        is_default=False,
        archive_path="parts/lid.stl",
    )
    assert format_catalog_entry(nested_entry) == "parts/lid.stl (STL, 512 B)"
    assert nested_entry.selector_value() == "parts/lid.stl"
    assert default_entry.selector_value() == "body.stl"
    assert nested_entry.to_dict()["archive_path"] == "parts/lid.stl"
    assert "archive_path" not in default_entry.to_dict()


def test_select_default_when_selector_none_or_blank():
    cat = _sample_catalog()
    assert cat.select(None).name == "body.stl"
    assert cat.select("").name == "body.stl"
    assert cat.select("   ").name == "body.stl"


def test_select_by_1_based_index_int_and_str():
    cat = _sample_catalog()
    assert cat.select(2).name == "lid.stl"
    assert cat.select("3").name == "insert.step"


def test_select_by_name_exact_and_case_insensitive():
    cat = _sample_catalog()
    assert cat.select("lid.stl").index == 2
    assert cat.select("INSERT.STEP").index == 3


def test_select_by_archive_path_disambiguates_duplicate_basenames():
    cat = _zip_catalog()
    assert cat.select("v2/part.stl").index == 2
    assert cat.select("V1\\part.stl").index == 1
    assert cat.select("./v2/part.stl").index == 2
    assert cat.select("clip.obj").index == 3

    with pytest.raises(ValueError, match="matches multiple files"):
        cat.select("part.stl")
    with pytest.raises(ValueError, match="matches multiple files"):
        cat.select("PART.STL")


def test_select_errors_list_available_files():
    cat = _sample_catalog()
    with pytest.raises(ValueError) as exc_missing:
        cat.select("missing.stl")
    msg = str(exc_missing.value)
    assert "missing.stl" in msg
    assert "body.stl" in msg
    assert "lid.stl" in msg
    assert "insert.step" in msg

    with pytest.raises(ValueError, match="out of range"):
        cat.select(0)
    with pytest.raises(ValueError, match="out of range"):
        cat.select("99")
    with pytest.raises(ValueError, match="Invalid file selector"):
        cat.select(True)


def test_select_on_empty_catalog_raises():
    empty = FileCatalog(source="x.zip", source_kind="zip", entries=())
    assert empty.default_entry is None
    with pytest.raises(ValueError, match="No supported model"):
        empty.select(None)


# ---------------------------------------------------------------------------
# Catalog inspection, ZIP listing, and --list-files helpers
# ---------------------------------------------------------------------------


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _catalog_resp(
    url: str,
    chunks: list[bytes],
    *,
    content_type: str = "application/octet-stream",
    content_length: str | None = None,
    content_disposition: str | None = None,
):
    resp = MagicMock()
    resp.geturl.return_value = url
    headers = {
        "Content-Type": content_type,
        "Content-Length": content_length,
        "Content-Disposition": content_disposition,
    }
    resp.getheader.side_effect = lambda name, default=None: headers.get(name, default)
    pending = list(chunks)

    def read(n=-1):
        if not pending:
            return b""
        return pending.pop(0)

    resp.read.side_effect = read
    return resp


def _catalog_opener(resp):
    opener = MagicMock()
    opener.open.return_value.__enter__.return_value = resp
    return opener


def test_stream_url_to_temp_for_catalog_redirect_and_invalid_content_length(tmp_path):
    zip_bytes = _make_zip_bytes({"part.stl": b"solid x\nendsolid x\n"})
    resp = _catalog_resp(
        "https://cdn.example.com/final.zip",
        [zip_bytes],
        content_type="application/zip",
        content_length="not-a-number",
    )
    tmp_path_str, filename, size, is_archive = D._stream_url_to_temp_for_catalog(
        "https://example.com/redirect",
        max_download_mb=1,
        opener_factory=lambda: _catalog_opener(resp),
    )
    try:
        assert filename == "final.zip"
        assert size == len(zip_bytes)
        assert is_archive is True
    finally:
        D._remove_partial_file(tmp_path_str)


def test_stream_url_to_temp_for_catalog_oversized_content_length():
    resp = _catalog_resp(
        "https://example.com/huge.zip",
        [b"abc"],
        content_length=str(2 * 1024 * 1024),
    )
    with pytest.raises(ValueError, match="safety limit"):
        D._stream_url_to_temp_for_catalog(
            "https://example.com/huge.zip",
            max_download_mb=1,
            opener_factory=lambda: _catalog_opener(resp),
        )


def test_stream_url_to_temp_for_catalog_oversized_mid_stream():
    big_chunk = b"x" * (1024 * 1024 + 1)
    resp = _catalog_resp("https://example.com/huge.zip", [big_chunk], content_length=None)
    with pytest.raises(ValueError, match="safety limit"):
        D._stream_url_to_temp_for_catalog(
            "https://example.com/huge.zip",
            max_download_mb=1,
            opener_factory=lambda: _catalog_opener(resp),
        )


def test_stream_url_to_temp_for_catalog_truncated_read_raises_network_error():
    resp = _catalog_resp(
        "https://example.com/parts.zip",
        [b"partial"],
        content_length="100",
    )
    with pytest.raises(BambuError, match="Download ended early: received 7 of 100 bytes") as excinfo:
        D._stream_url_to_temp_for_catalog(
            "https://example.com/parts.zip",
            max_download_mb=1,
            opener_factory=lambda: _catalog_opener(resp),
        )
    assert excinfo.value.exit_code == EXIT_NETWORK_ERROR
    assert excinfo.value.failed_step == "download"


def test_stream_url_to_temp_for_catalog_empty_body_raises():
    resp = _catalog_resp("https://example.com/empty.stl", [], content_length="0")
    with pytest.raises(ValueError, match="empty"):
        D._stream_url_to_temp_for_catalog(
            "https://example.com/empty.stl",
            max_download_mb=1,
            opener_factory=lambda: _catalog_opener(resp),
        )


def test_inspect_source_catalog_remote_cases():
    empty_zip = _make_zip_bytes({"readme.txt": b"no models here"})
    resp_empty = _catalog_resp("https://example.com/empty.zip", [empty_zip], content_type="application/zip")
    with pytest.raises(ValueError, match="did not contain a supported"):
        D.inspect_source_catalog(
            "https://example.com/empty.zip",
            opener_factory=lambda: _catalog_opener(resp_empty),
        )

    resp_bad_ext = _catalog_resp("https://example.com/notes.txt", [b"hello"], content_type="text/plain")
    with pytest.raises(ValueError, match="Unsupported source file type"):
        D.inspect_source_catalog(
            "https://example.com/notes.txt",
            opener_factory=lambda: _catalog_opener(resp_bad_ext),
        )

    resp_stl = _catalog_resp("https://example.com/cube.stl", [b"solid c\n"], content_type="model/stl")
    cat = D.inspect_source_catalog(
        "https://example.com/cube.stl",
        opener_factory=lambda: _catalog_opener(resp_stl),
    )
    assert cat.source_kind == "file"
    assert len(cat.entries) == 1
    assert cat.entries[0].name == "cube.stl"
    assert cat.entries[0].format == "stl"


def test_inspect_source_catalog_local_and_printables_errors(tmp_path):
    missing = tmp_path / "missing.stl"
    with pytest.raises(ValueError, match="File not found"):
        D.inspect_source_catalog(str(missing))

    subdir = tmp_path / "folder"
    subdir.mkdir()
    with pytest.raises(ValueError, match="Expected a file, got a directory"):
        D.inspect_source_catalog(str(subdir))

    empty_zip = tmp_path / "empty.zip"
    empty_zip.write_bytes(_make_zip_bytes({"readme.txt": b"hi"}))
    with pytest.raises(ValueError, match="did not contain a supported"):
        D.inspect_source_catalog(str(empty_zip))

    bad_file = tmp_path / "notes.txt"
    bad_file.write_text("hi", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported source file type"):
        D.inspect_source_catalog(str(bad_file))

    local_stl = tmp_path / "box.stl"
    local_stl.write_bytes(b"solid box\n")
    cat = D.inspect_source_catalog(str(local_stl))
    assert cat.source_kind == "file"
    assert cat.entries[0].name == "box.stl"
    assert cat.entries[0].size_bytes == len(b"solid box\n")

    failed_res = PrintablesResolution(
        ok=False,
        error="Model not found",
        reason="printables_not_found",
        remedy="Check URL",
    )
    with pytest.raises(BambuError, match="Model not found") as excinfo:
        D.inspect_source_catalog(
            "https://www.printables.com/model/999-missing",
            list_printables=lambda _url: failed_res,
        )
    assert excinfo.value.exit_code == EXIT_COMMAND_ERROR
    assert excinfo.value.failed_step == "resolve"
    assert excinfo.value.extra["reason"] == "printables_not_found"
    assert excinfo.value.extra["remedy"] == "Check URL"


def test_cmd_download_list_files_json_envelopes(capsys, tmp_path):
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None

    # 1) BambuError (Printables failure with reason/remedy)
    args_printables = types.SimpleNamespace(
        url="https://www.printables.com/model/123-box",
        output=str(tmp_path),
        max_download_mb=1,
        list_files=True,
        json=True,
    )
    failed_res = PrintablesResolution(
        ok=False,
        error="API changed",
        reason="printables_contract_changed",
        remedy="Retry later",
    )
    with pytest.raises(BambuError) as exc_p:
        D._cmd_download(args_printables, list_printables=lambda _url: failed_res)
    assert exc_p.value.exit_code == EXIT_COMMAND_ERROR
    payload_p = exc_p.value.to_error_payload("download")
    assert payload_p["failed_step"] == "resolve"
    assert payload_p["reason"] == "printables_contract_changed"
    assert payload_p["remedy"] == "Retry later"
    assert capsys.readouterr().out == ""

    # 2) Truncated remote stream under --list-files -> EXIT_NETWORK_ERROR
    resp_trunc = _catalog_resp("https://example.com/parts.zip", [b"abc"], content_length="50")
    args_trunc = types.SimpleNamespace(
        url="https://example.com/parts.zip",
        output=str(tmp_path),
        max_download_mb=1,
        list_files=True,
        json=True,
    )
    with pytest.raises(BambuError) as exc_t:
        D._cmd_download(args_trunc, opener_factory=lambda: _catalog_opener(resp_trunc))
    assert exc_t.value.exit_code == EXIT_NETWORK_ERROR
    assert exc_t.value.to_error_payload("download")["failed_step"] == "download"
    assert capsys.readouterr().out == ""

    # 3) ValueError / OSError under --list-files -> EXIT_FILE_ERROR / extract
    resp_empty_zip = _catalog_resp(
        "https://example.com/empty.zip",
        [_make_zip_bytes({"readme.txt": b"hi"})],
        content_type="application/zip",
    )
    args_empty = types.SimpleNamespace(
        url="https://example.com/empty.zip",
        output=str(tmp_path),
        max_download_mb=1,
        list_files=True,
        json=True,
    )
    with pytest.raises(BambuError) as exc_v:
        D._cmd_download(args_empty, opener_factory=lambda: _catalog_opener(resp_empty_zip))
    assert exc_v.value.exit_code == EXIT_FILE_ERROR
    assert exc_v.value.to_error_payload("download")["failed_step"] == "extract"
    assert capsys.readouterr().out == ""

    # 4) Success JSON envelope
    good_zip = _make_zip_bytes({"a.stl": b"solid a\n", "b.3mf": b"3mf-bytes"})
    resp_ok = _catalog_resp("https://example.com/good.zip", [good_zip], content_type="application/zip")
    args_ok = types.SimpleNamespace(
        url="https://example.com/good.zip",
        output=str(tmp_path),
        max_download_mb=1,
        list_files=True,
        json=True,
    )
    assert D._cmd_download(args_ok, opener_factory=lambda: _catalog_opener(resp_ok)) is None
    out_data = json.loads(capsys.readouterr().out)
    assert out_data["status"] == "ok"
    assert out_data["action"] == "list_files"
    assert out_data["source_kind"] == "zip"
    assert out_data["count"] == 2
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None


def test_list_zip_files_open_zipfile_badzipfile_and_skips_junk(tmp_path):
    bad_path = tmp_path / "corrupt.zip"
    bad_path.write_bytes(b"not a zip archive")
    with pytest.raises(ValueError, match="invalid or corrupt"):
        E.list_zip_files(str(bad_path))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        # Directory-like backslash entry, dot/space basenames, 0-byte file, symlink
        zf.writestr("subdir\\", b"junk")
        zf.writestr("foo/..", b"junk")
        zf.writestr("foo/   ", b"junk")
        zf.writestr("foo/.", b"junk")
        zf.writestr("model.stl/", b"junk")
        zf.writestr("model.stl\\", b"junk")
        zf.writestr("empty.stl", b"")
        sym = zipfile.ZipInfo("link.stl")
        sym.external_attr = (0o120777 << 16) | 0o010
        zf.writestr(sym, b"/etc/passwd")
        zf.writestr("nested/valid_part.stl", b"solid ok\n")
    buf.seek(0)
    with zipfile.ZipFile(buf, "r") as open_zf:
        cat = E.list_zip_files(open_zf, source="custom.zip")
    assert cat.source == "custom.zip"
    assert [entry.name for entry in cat.entries] == ["valid_part.stl"]
    assert [entry.archive_path for entry in cat.entries] == ["nested/valid_part.stl"]
