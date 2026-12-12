"""Tests for preserving multi-part model ZIP archives during download."""

import argparse
import io
import zipfile
from unittest.mock import patch

from bambu_cli.commands import cmd_download


class FakeResp:
    def __init__(self, data):
        self._bio = io.BytesIO(data)

    def read(self, n=None):
        return self._bio.read(n)

    def getheader(self, name):
        return None

    def geturl(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_download_preserves_archive_with_multiple_models(tmp_path):
    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("part1.stl", b"solid part1\nendsolid part1\n")
        zf.writestr("part2.stl", b"solid part2\nendsolid part2\n")
    zip_data = zip_bytes.getvalue()

    fake_response = FakeResp(zip_data)

    outdir = tmp_path / "models"
    outdir.mkdir()

    args = argparse.Namespace(
        url="https://example.com/multi_part.zip",
        output=str(outdir),
        name=None,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )

    with patch("bambu_cli.download.downloader.polite_open", return_value=fake_response):
        cmd_download(args)

    # Primary extracted model
    assert (outdir / "part1.stl").exists()
    # Archive itself MUST be preserved because it contained multiple model files
    assert (outdir / "multi_part.zip").exists()


def _run_download(tmp_path, url):
    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("part1.stl", b"solid part1\nendsolid part1\n")
        zf.writestr("part2.stl", b"solid part2\nendsolid part2\n")

    outdir = tmp_path / "models"
    outdir.mkdir()
    args = argparse.Namespace(
        url=url,
        output=str(outdir),
        name=None,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )
    with patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())):
        cmd_download(args)
    return outdir


def test_preserved_archive_name_is_length_capped(tmp_path):
    """An over-long URL-derived name used to make os.replace fail with
    ENAMETOOLONG, which was swallowed -- stranding the archive under its hidden
    .bambu-download-* temp name while the log claimed it was preserved."""
    outdir = _run_download(tmp_path, "https://example.com/" + "a" * 300 + ".zip")
    archives = [p for p in outdir.iterdir() if p.suffix == ".zip"]
    assert len(archives) == 1
    assert len(archives[0].name) <= 160
    assert not archives[0].name.startswith(".bambu-download-")


def test_preserved_archive_name_escapes_windows_reserved_stems(tmp_path):
    outdir = _run_download(tmp_path, "https://example.com/con.zip")
    assert (outdir / "_con.zip").exists()
    assert not (outdir / "con.zip").exists()


def test_preserved_archive_name_strips_control_characters(tmp_path):
    outdir = _run_download(tmp_path, "https://example.com/we%00ird%0aname.zip")
    archives = [p for p in outdir.iterdir() if p.suffix == ".zip"]
    assert len(archives) == 1
    assert not any(ord(ch) < 0x20 or ch == "\x00" for ch in archives[0].name)


class ZipCtypeResp(FakeResp):
    """Archive detected by Content-Type rather than by URL extension."""

    def getheader(self, name):
        return "application/zip" if name.lower() == "content-type" else None


def test_preserved_archive_name_falls_back_when_url_path_has_no_basename(tmp_path):
    """Archive recognised by Content-Type on a URL with no filename in the path:
    the name has nothing to derive from, so it must fall back, not end up empty."""
    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("part1.stl", b"solid part1\nendsolid part1\n")
        zf.writestr("part2.stl", b"solid part2\nendsolid part2\n")

    outdir = tmp_path / "models"
    outdir.mkdir()
    args = argparse.Namespace(
        url="https://example.com/",
        output=str(outdir),
        name=None,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )
    with patch(
        "bambu_cli.download.downloader.polite_open",
        return_value=ZipCtypeResp(zip_bytes.getvalue()),
    ):
        cmd_download(args)

    assert (outdir / "archive.zip").exists()


def test_zip_symlink_entry_is_not_counted_as_second_model(tmp_path):
    """A symlink entry ending in .stl must not count toward multi-model archive preservation."""
    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("part1.stl", b"solid part1\nendsolid part1\n")
        sym = zipfile.ZipInfo("evil_link.stl")
        sym.external_attr = 0o120777 << 16
        zf.writestr(sym, b"part1.stl")

    outdir = tmp_path / "models"
    outdir.mkdir()
    args = argparse.Namespace(
        url="https://example.com/single_plus_symlink.zip",
        output=str(outdir),
        name=None,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )
    with patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())):
        cmd_download(args)

    assert (outdir / "part1.stl").exists()
    assert not (outdir / "evil_link.stl").exists()
    assert not (outdir / "single_plus_symlink.zip").exists()


def test_printables_resolution_failure_surfaces_reason_and_remedy(tmp_path):
    """PrintablesResolution failure reason, error, and remedy must surface in the download error envelope."""
    import pytest

    from bambu_cli import utils
    from bambu_cli.errors import BambuError
    from bambu_cli.printables import PrintablesResolution

    outdir = tmp_path / "models"
    outdir.mkdir()
    args = argparse.Namespace(
        url="https://www.printables.com/model/12345-benchy",
        output=str(outdir),
        name=None,
        max_download_mb=100,
        allow_private_ips=False,
        json=True,
    )
    failure = PrintablesResolution(
        ok=False,
        reason="printables_contract_changed",
        error="Printables API response schema changed.",
        remedy="Download the file from Printables manually.",
    )
    utils._LAST_ERROR_PAYLOAD = None
    try:
        with pytest.raises(BambuError) as exc_info:
            cmd_download(args, resolve_printables=lambda _url: failure)
        payload = utils._LAST_ERROR_PAYLOAD
        assert payload is not None
        assert payload["status"] == "error"
        assert payload["command"] == "download"
        assert payload["failed_step"] == "resolve"
        assert payload["error"] == "Printables API response schema changed."
        assert payload["reason"] == "printables_contract_changed"
        assert payload["remedy"] == "Download the file from Printables manually."
        assert exc_info.value.extra["reason"] == "printables_contract_changed"
        assert exc_info.value.extra["remedy"] == "Download the file from Printables manually."
    finally:
        utils._LAST_ERROR_PAYLOAD = None


def test_printables_default_resolver_failure_surfaces_reason_and_remedy(tmp_path):
    """Default resolve_printables=None path surfaces PrintablesResolution details from PrintablesAdapter."""
    import pytest

    from bambu_cli import utils
    from bambu_cli.errors import BambuError
    from bambu_cli.printables import PrintablesResolution

    outdir = tmp_path / "models"
    outdir.mkdir()
    args = argparse.Namespace(
        url="https://www.printables.com/model/12345-benchy",
        output=str(outdir),
        name=None,
        max_download_mb=100,
        allow_private_ips=False,
        json=True,
    )
    failure = PrintablesResolution(
        ok=False,
        reason="printables_contract_changed",
        error="Unexpected failure talking to Printables.",
        remedy="Pass the local file instead.",
    )
    utils._LAST_ERROR_PAYLOAD = None
    try:
        with (
            patch("bambu_cli.printables.PrintablesAdapter.resolve", return_value=failure),
            pytest.raises(BambuError),
        ):
            cmd_download(args)
        payload = utils._LAST_ERROR_PAYLOAD
        assert payload is not None
        assert payload["error"] == "Unexpected failure talking to Printables."
        assert payload["reason"] == "printables_contract_changed"
        assert payload["remedy"] == "Pass the local file instead."
    finally:
        utils._LAST_ERROR_PAYLOAD = None


def test_zip_list_files_and_extract_with_selector(tmp_path):
    from bambu_cli.download.extract import _extract_zip_model, list_zip_files

    zpath = tmp_path / "parts.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("sub/body.stl", b"solid body\n" + b"a" * 200 + b"\nendsolid body\n")
        zf.writestr("sub/lid.stl", b"solid lid\nendsolid lid\n")
        zf.writestr("readme.txt", b"docs")

    catalog = list_zip_files(str(zpath))
    assert catalog.source_kind == "zip"
    assert [e.name for e in catalog.entries] == ["body.stl", "lid.stl"]
    assert catalog.entries[0].is_default is True
    assert catalog.entries[0].archive_path == "sub/body.stl"

    args = argparse.Namespace(max_download_mb=100, json=False)
    out_by_name = tmp_path / "by_name"
    out_by_name.mkdir()
    extracted, filename, _entry, _size = _extract_zip_model(str(zpath), str(out_by_name), args, file_selector="lid.stl")
    assert filename == "lid.stl"
    assert extracted.endswith("lid.stl")

    out_by_idx = tmp_path / "by_idx"
    out_by_idx.mkdir()
    extracted_idx, filename_idx, _, _ = _extract_zip_model(str(zpath), str(out_by_idx), args, file_selector="2")
    assert filename_idx == "lid.stl"
    assert extracted_idx.endswith("lid.stl")

    out_by_path = tmp_path / "by_path"
    out_by_path.mkdir()
    extracted_path, filename_path, _, _ = _extract_zip_model(
        str(zpath), str(out_by_path), args, file_selector="sub/lid.stl"
    )
    assert filename_path == "lid.stl"
    assert extracted_path.endswith("lid.stl")


def test_download_list_files_zip_json_and_text(tmp_path, capsys, caplog):
    import json
    import logging

    from tests.contracts.test_schema_validation import _load_schema, _validate

    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("body.stl", b"solid body\n" + b"a" * 200 + b"\nendsolid body\n")
        zf.writestr("lid.stl", b"solid lid\nendsolid lid\n")

    args_json = argparse.Namespace(
        url="https://example.com/parts.zip",
        output=str(tmp_path),
        name=None,
        file=None,
        list_files=True,
        max_download_mb=100,
        allow_private_ips=False,
        json=True,
    )
    with patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())):
        cmd_download(args_json)

    payload = json.loads(capsys.readouterr().out)
    _validate(payload, _load_schema("file_list.json"))
    assert payload["command"] == "download"
    assert payload["count"] == 2
    assert [f["name"] for f in payload["files"]] == ["body.stl", "lid.stl"]

    args_text = argparse.Namespace(
        url="https://example.com/parts.zip",
        output=str(tmp_path),
        name=None,
        file=None,
        list_files=True,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )
    with (
        caplog.at_level(logging.INFO, logger="bambu"),
        patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())),
    ):
        cmd_download(args_text)
    assert "body.stl" in caplog.text
    assert "lid.stl" in caplog.text
    assert "[default]" in caplog.text


def test_download_zip_with_file_selector_and_unknown_selector(tmp_path):
    import pytest

    from bambu_cli.errors import BambuError

    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("body.stl", b"solid body\n" + b"a" * 200 + b"\nendsolid body\n")
        zf.writestr("lid.stl", b"solid lid\nendsolid lid\n")

    outdir = tmp_path / "models"
    outdir.mkdir()
    args = argparse.Namespace(
        url="https://example.com/parts.zip",
        output=str(outdir),
        name=None,
        file="lid.stl",
        list_files=False,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )
    with patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())):
        cmd_download(args)
    assert (outdir / "lid.stl").exists()

    bad_args = argparse.Namespace(
        url="https://example.com/parts.zip",
        output=str(outdir),
        name=None,
        file="nope.stl",
        list_files=False,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
    )
    with (
        patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())),
        pytest.raises(BambuError) as exc_info,
    ):
        cmd_download(bad_args)
    msg = str(exc_info.value)
    assert "nope.stl" in msg
    assert "body.stl" in msg
    assert "lid.stl" in msg


def test_download_ephemeral_output_does_not_preserve_zip_and_logs_guidance(tmp_path):
    zip_bytes = io.BytesIO()
    with zipfile.ZipFile(zip_bytes, "w") as zf:
        zf.writestr("body.stl", b"solid body\n" + b"a" * 200 + b"\nendsolid body\n")
        zf.writestr("lid.stl", b"solid lid\nendsolid lid\n")

    outdir = tmp_path / "ephemeral"
    outdir.mkdir()
    args = argparse.Namespace(
        url="https://example.com/parts.zip",
        output=str(outdir),
        name=None,
        file=None,
        list_files=False,
        max_download_mb=100,
        allow_private_ips=False,
        json=False,
        ephemeral_output=True,
    )
    with (
        patch("bambu_cli.download.downloader.polite_open", return_value=FakeResp(zip_bytes.getvalue())),
        patch("bambu_cli.logging_utils._BACKEND") as mock_log,
    ):
        cmd_download(args)

    assert (outdir / "body.stl").exists()
    assert not (outdir / "parts.zip").exists()
    info_msgs = [c.args[0] for c in mock_log.info.call_args_list if c.args]
    assert not any("preserved" in m.lower() for m in info_msgs), info_msgs
    assert any("2 model files" in m and "--file" in m and "--output" in m for m in info_msgs), info_msgs

