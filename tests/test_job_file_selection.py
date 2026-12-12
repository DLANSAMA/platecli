"""Integration tests for --list-files and --file on `plate job` and `plate send`."""

from __future__ import annotations

import io
import json
import logging
import sys
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from bambu_cli import utils
from bambu_cli.catalog import CatalogEntry, FileCatalog
from bambu_cli.cli import build_parser, main
from bambu_cli.commands import cmd_download, cmd_job
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.errors import BambuError
from bambu_cli.job.orchestrate import JobSteps, _run_job
from bambu_cli.job.plan import plan_fingerprint
from bambu_cli.printables import PrintablesCatalogResult, PrintablesResolution
from tests.contracts.test_schema_validation import _load_schema, _validate


@pytest.fixture(autouse=True)
def _reset_json_state():
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None
    yield
    utils._JSON_EMITTED = False
    utils._LAST_ERROR_PAYLOAD = None


def _make_multi_zip(path: Path) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("parts/body.stl", b"solid body\n" + b"x" * 200 + b"\nendsolid body\n")
        zf.writestr("parts/lid.stl", b"solid lid\nendsolid lid\n")
        zf.writestr("notes.txt", b"ignore me")
    return path


def _make_zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("body.stl", b"solid body\n" + b"x" * 200 + b"\nendsolid body\n")
        zf.writestr("lid.stl", b"solid lid\nendsolid lid\n")
    return buf.getvalue()


class _FakeResp:
    def __init__(self, data: bytes):
        self._bio = io.BytesIO(data)

    def read(self, n=None):
        return self._bio.read(n)

    def getheader(self, _name):
        return None

    def geturl(self):
        return None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_job_list_files_local_zip_json_matches_schema(tmp_path, monkeypatch, capsys):
    zpath = _make_multi_zip(tmp_path / "box.zip")
    monkeypatch.setattr(sys, "argv", ["plate", "job", str(zpath), "--list-files", "--json"])
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)

    main()
    payload = json.loads(capsys.readouterr().out)
    _validate(payload, _load_schema("file_list.json"))
    assert payload["command"] == "job"
    assert payload["action"] == "list_files"
    assert payload["source_kind"] == "zip"
    assert payload["count"] == 2
    names = [f["name"] for f in payload["files"]]
    assert names == ["body.stl", "lid.stl"]
    assert payload["files"][0]["default"] is True
    assert payload["files"][1]["default"] is False


def test_send_list_files_local_zip_text_output(tmp_path, monkeypatch, caplog):
    zpath = _make_multi_zip(tmp_path / "box.zip")
    monkeypatch.setattr(sys, "argv", ["plate", "send", str(zpath), "--list-files"])
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)

    with caplog.at_level(logging.INFO, logger="bambu"):
        main()
    assert "parts/body.stl" in caplog.text
    assert "parts/lid.stl" in caplog.text
    assert "[default]" in caplog.text


def test_job_list_files_printables_url_json(tmp_path, monkeypatch, capsys):
    catalog = FileCatalog(
        source="https://www.printables.com/model/123-demo",
        source_kind="printables",
        title="Demo",
        entries=(
            CatalogEntry(index=1, name="body.stl", format="stl", size_bytes=2000, is_default=True, file_id="1"),
            CatalogEntry(index=2, name="lid.stl", format="stl", size_bytes=500, is_default=False, file_id="2"),
        ),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["plate", "job", "https://www.printables.com/model/123-demo", "--list-files", "--json"],
    )
    monkeypatch.setattr("bambu_cli.config.CONFIG_PATH", str(tmp_path / "no" / "config.json"))
    monkeypatch.setattr("bambu_cli.cli.setup_logging", lambda *a, **k: None)

    with patch(
        "bambu_cli.printables.PrintablesAdapter.list_files",
        return_value=PrintablesCatalogResult(ok=True, catalog=catalog),
    ):
        main()

    payload = json.loads(capsys.readouterr().out)
    _validate(payload, _load_schema("file_list.json"))
    assert payload["source_kind"] == "printables"
    assert payload["count"] == 2
    assert payload["title"] == "Demo"


def test_job_local_zip_with_file_selector_selects_non_default_part(tmp_path):
    zpath = _make_multi_zip(tmp_path / "box.zip")
    parser = build_parser()
    args = parser.parse_args(["job", str(zpath), "--file", "lid.stl", "--upload-only"])

    sliced_inputs: list[str] = []

    def _fake_slice(slice_args):
        sliced_inputs.append(slice_args.file)
        out = Path(slice_args.output) / "lid.gcode.3mf"
        out.write_bytes(b"sliced")
        return str(out)

    ctx = RuntimeContext(settings=Settings(printer_ip="192.168.1.23", serial="01S00A000000001", printer_model="P1S"))
    steps = JobSteps(slice=_fake_slice, upload=lambda _a: None)
    _run_job(ctx, args, steps=steps)

    assert len(sliced_inputs) == 1
    assert sliced_inputs[0].endswith("lid.stl")


def test_job_local_zip_with_unknown_file_selector_fails_listing_valid_files(tmp_path, caplog):
    zpath = _make_multi_zip(tmp_path / "box.zip")
    parser = build_parser()
    args = parser.parse_args(["job", str(zpath), "--file", "nonexistent.stl", "--dry-run"])

    with (
        caplog.at_level(logging.ERROR, logger="bambu"),
        pytest.raises(BambuError),
    ):
        cmd_job(args)

    assert "nonexistent.stl" in caplog.text
    assert "parts/body.stl" in caplog.text
    assert "parts/lid.stl" in caplog.text


def test_job_printables_url_forwards_file_selector(tmp_path):
    parser = build_parser()
    args = parser.parse_args(
        ["job", "https://www.printables.com/model/123-demo", "--file", "lid.stl", "--upload-only"]
    )
    seen_selectors: list[str | None] = []

    def _fake_resolve(self, url, *, file_selector=None):
        seen_selectors.append(file_selector)
        return PrintablesResolution(
            ok=True,
            url="https://files.example.com/lid.stl",
            filename="lid.stl",
        )

    def _fake_slice(slice_args):
        out = Path(slice_args.output) / "lid.gcode.3mf"
        out.write_bytes(b"sliced")
        return str(out)

    ctx = RuntimeContext(settings=Settings(printer_ip="192.168.1.23", serial="01S00A000000001", printer_model="P1S"))
    steps = JobSteps(download=cmd_download, slice=_fake_slice, upload=lambda _a: None)
    with (
        patch("bambu_cli.printables.PrintablesAdapter.resolve", new=_fake_resolve),
        patch("bambu_cli.download.downloader.polite_open", return_value=_FakeResp(b"solid lid\nendsolid lid\n")),
    ):
        _run_job(ctx, args, steps=steps)

    assert seen_selectors == ["lid.stl"]


def test_job_multi_model_zip_url_ephemeral_workdir_never_logs_preserved_temp_path():
    parser = build_parser()
    args = parser.parse_args(["job", "https://example.com/multi.zip", "--upload-only"])

    def _fake_slice(slice_args):
        out = Path(slice_args.output) / "body.gcode.3mf"
        out.write_bytes(b"sliced")
        return str(out)

    ctx = RuntimeContext(settings=Settings(printer_ip="192.168.1.23", serial="01S00A000000001", printer_model="P1S"))
    steps = JobSteps(download=cmd_download, slice=_fake_slice, upload=lambda _a: None)
    with (
        patch("bambu_cli.download.downloader.polite_open", return_value=_FakeResp(_make_zip_bytes())),
        patch("bambu_cli.logging_utils._BACKEND") as mock_log,
    ):
        _run_job(ctx, args, steps=steps)

    info_messages = [call.args[0] for call in mock_log.info.call_args_list if call.args]
    assert not any("preserved" in msg.lower() for msg in info_messages), info_messages
    assert any(
        "2 model files" in msg and "--file" in msg and "--output" in msg for msg in info_messages
    ), info_messages


def test_plan_fingerprint_differs_when_file_selector_changes(tmp_path):
    zpath = _make_multi_zip(tmp_path / "box.zip")
    parser = build_parser()
    ctx = RuntimeContext(settings=Settings(printer_ip="192.168.1.23", serial="01S00A000000001", printer_model="P1S"))
    args_a = parser.parse_args(["job", str(zpath), "--file", "body.stl"])
    args_b = parser.parse_args(["job", str(zpath), "--file", "lid.stl"])
    args_default = parser.parse_args(["job", str(zpath)])

    fp_a = plan_fingerprint(ctx, args_a, str(zpath))
    fp_b = plan_fingerprint(ctx, args_b, str(zpath))
    fp_default = plan_fingerprint(ctx, args_default, str(zpath))

    assert fp_a != fp_b
    assert fp_a != fp_default
    assert fp_b != fp_default
