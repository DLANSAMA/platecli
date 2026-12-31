"""Tests for typed pipeline results, retired global side channels, and ZIP/orientation seams."""

from __future__ import annotations

import argparse
import io
import json
import subprocess
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from bambu_cli import context as _context
from bambu_cli import utils
from bambu_cli.cliparse import build_parser
from bambu_cli.constants import EXIT_FILE_ERROR
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.download import DownloadResult, _cmd_download
from bambu_cli.errors import BambuError
from bambu_cli.interactive import core
from bambu_cli.job import JobSteps, _last_error_for, _run_job
from bambu_cli.slicer import SliceResult, _finalize_slice
from bambu_cli.slicer.orientation import parse_orientation_summary


def _parse(argv: list[str]) -> argparse.Namespace:
    return build_parser().parse_args(argv)


def _ctx() -> RuntimeContext:
    return RuntimeContext(
        settings=Settings(printer_ip="192.168.1.23", printer_model="P1S", nozzle_size="0.4"),
        simulation=True,
    )


def _sliced_3mf_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/plate_1.gcode", "G28\n")
    return buf.getvalue()


class _FakeHTTPResponse:
    def __init__(self, body: bytes, *, url: str, content_type: str = "application/octet-stream"):
        self._buf = io.BytesIO(body)
        self._url = url
        self._headers = {"Content-Type": content_type, "Content-Length": str(len(body))}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def getheader(self, name: str, default=None):
        return self._headers.get(name, default)

    def geturl(self) -> str:
        return self._url


class _FakeOpener:
    def __init__(self, response: _FakeHTTPResponse):
        self._response = response

    def open(self, _req, timeout=None):
        return self._response


def test_cmd_download_returns_typed_download_result_for_direct_and_zip(tmp_path):
    # Direct STL download
    direct_args = argparse.Namespace(
        url="https://example.com/cube.stl",
        output=str(tmp_path),
        name=None,
        max_download_mb=10,
        json=False,
        progress=False,
    )
    direct = _cmd_download(
        direct_args,
        opener_factory=lambda: _FakeOpener(_FakeHTTPResponse(b"solid x\nendsolid x\n", url=direct_args.url)),
    )
    assert isinstance(direct, DownloadResult)
    assert isinstance(direct, str)
    assert direct.archive_entry is None
    assert direct.extracted_path is None
    assert Path(direct).is_file()

    # ZIP download with extracted model
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as zf:
        zf.writestr("nested/widget.stl", b"solid w\nendsolid w\n")
    zip_args = argparse.Namespace(
        url="https://example.com/bundle.zip",
        output=str(tmp_path),
        name=None,
        max_download_mb=10,
        json=False,
        progress=False,
    )
    extracted = _cmd_download(
        zip_args,
        opener_factory=lambda: _FakeOpener(
            _FakeHTTPResponse(zip_buf.getvalue(), url=zip_args.url, content_type="application/zip")
        ),
    )
    assert isinstance(extracted, DownloadResult)
    assert extracted.archive_entry == "widget.stl"
    assert extracted.extracted_path == str(extracted)
    assert Path(extracted).is_file()


def test_job_ignores_stale_last_download_payload_global(tmp_path, capsys):
    downloaded = tmp_path / "model.stl"
    downloaded.write_bytes(b"solid x\nendsolid x\n")
    out = tmp_path / "out"
    sliced = out / "model.3mf"
    out.mkdir()
    sliced.write_bytes(_sliced_3mf_bytes())

    # Pollute the legacy global before _run_job runs: orchestrator must ignore it.
    utils._LAST_DOWNLOAD_PAYLOAD = {"path": "/stale/path.stl", "archive_entry": "stale.stl"}
    try:
        args = _parse(["job", "https://example.com/model.stl", "--json", "--output", str(out)])
        steps = JobSteps(
            download=lambda _a: DownloadResult(str(downloaded)),
            slice=lambda _a: SliceResult(str(sliced), orientation={"mode": "auto", "face": 1}),
            upload=lambda _a: "model.3mf",
        )
        _run_job(_ctx(), args, steps)
    finally:
        utils._LAST_DOWNLOAD_PAYLOAD = None

    payload = json.loads(capsys.readouterr().out)
    assert payload["would_extract"] is False
    assert payload["archive_entry"] is None
    assert payload["extracted_path"] is None
    assert payload["orientation"] == {"mode": "auto", "face": 1}


def test_finalize_slice_returns_typed_slice_result(tmp_path):
    outpath = tmp_path / "part.3mf"
    outpath.write_bytes(_sliced_3mf_bytes())
    summary = {"mode": "face", "changed": True, "face": 2, "rotations": [], "height_mm": 4.5}
    proc = subprocess.CompletedProcess(args=["orca"], returncode=0, stdout="", stderr="")
    args = argparse.Namespace(file=str(tmp_path / "part.stl"), json=False)

    res = _finalize_slice(proc, str(outpath), args, str(tmp_path / "part.stl"), False, orientation=summary)
    assert isinstance(res, SliceResult)
    assert isinstance(res, str)
    assert res == str(outpath)
    assert res.orientation == summary


def test_job_and_interactive_read_slice_result_not_mutated_namespace(tmp_path, capsys):
    stl = tmp_path / "part.stl"
    stl.write_bytes(b"solid p\nendsolid p\n")
    sliced = tmp_path / "part_3mf_sliced.3mf"
    sliced.write_bytes(_sliced_3mf_bytes())

    real_orient = {"mode": "auto", "changed": True, "face": 1, "rotations": [], "height_mm": 5.0}
    stale_ns_orient = {"mode": "keep", "changed": False, "face": 9}

    def fake_slice(ns):
        ns.orientation_result = stale_ns_orient
        return SliceResult(str(sliced), orientation=real_orient)

    args = _parse(["job", str(stl), "--json", "--output", str(tmp_path)])
    steps = JobSteps(slice=fake_slice, upload=lambda _a: "part_3mf_sliced.3mf")
    _run_job(_ctx(), args, steps)
    payload = json.loads(capsys.readouterr().out)
    assert payload["orientation"] == real_orient

    orca = tmp_path / "orca"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    orca.chmod(0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True)
    saved = _context.get_current()
    _context.set_current(
        RuntimeContext(
            settings=Settings(
                printer_ip="192.168.1.23",
                printer_model="P1S",
                nozzle_size="0.4",
                orca_slicer=str(orca),
                profiles_dir=str(profiles),
            )
        )
    )
    try:
        state = core.WizardState(source=str(stl))
        core.slice_fetched_model(core.GoSteps(slice=fake_slice), state, str(tmp_path), str(stl))
        assert state.orientation_summary == real_orient
        assert state.printable_path == str(sliced)
        assert type(state.printable_path) is str
    finally:
        _context.set_current(saved)


def test_last_error_for_ignores_global_side_channel():
    ctx = _ctx()
    utils._LAST_ERROR_PAYLOAD = {"command": "download", "error": "stale global"}
    try:
        assert _last_error_for("download", ctx=ctx, exc=None) is None
        assert ctx.last_error is None

        exc = BambuError("boom", failed_step="http", exit_code=2)
        payload = _last_error_for("download", ctx=ctx, exc=exc)
        assert payload is not None
        assert payload["command"] == "download"
        assert payload["error"] == "boom"
        assert payload["failed_step"] == "http"
        assert ctx.last_error == payload
    finally:
        utils._LAST_ERROR_PAYLOAD = None


def test_fetch_model_aborts_on_corrupt_local_zip(tmp_path):
    bad_zip = tmp_path / "corrupt.zip"
    bad_zip.write_bytes(b"not a zip archive")
    state = core.WizardState(source=str(bad_zip))
    with pytest.raises(BambuError) as exc_info:
        core.fetch_model(core.GoSteps(), state, str(tmp_path))
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert exc_info.value.failed_step == "extract"


@pytest.mark.parametrize(
    "raised",
    [
        zipfile.BadZipFile("bad crc"),
        PermissionError("permission denied"),
    ],
)
def test_fetch_model_catches_bad_zip_and_os_error_from_extractor(tmp_path, raised):
    archive = tmp_path / "bundle.zip"
    archive.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    state = core.WizardState(source=str(archive))
    with patch("bambu_cli.download._extract_zip_model", side_effect=raised), pytest.raises(BambuError) as exc_info:
        core.fetch_model(core.GoSteps(), state, str(tmp_path))
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert exc_info.value.failed_step == "extract"


def test_parse_orientation_summary_shared_contract():
    assert parse_orientation_summary(None) is None
    assert parse_orientation_summary({"mode": "keep", "presliced": True}) is None

    auto_failed = parse_orientation_summary({"mode": "keep", "warning": "unreadable"})
    assert auto_failed is not None
    assert auto_failed.auto_failed is True
    assert auto_failed.unstable_keep is False
    assert auto_failed.tips_over is False

    unstable_keep = parse_orientation_summary(
        {"mode": "keep", "stable": False, "warning": "rests on point", "height_mm": True}
    )
    assert unstable_keep is not None
    assert unstable_keep.auto_failed is False
    assert unstable_keep.unstable_keep is True
    assert unstable_keep.tips_over is True
    assert unstable_keep.height_mm is None

    turned = parse_orientation_summary(
        {"mode": "face", "face": 2, "rotations": ["z=15"], "turned": "15° about Z", "height_mm": 12.34, "stable": True}
    )
    assert turned is not None
    assert turned.mode == "face"
    assert turned.face == 2
    assert turned.rotations == ("z=15",)
    assert turned.has_turned is True
    assert turned.turned == "15° about Z"
    assert turned.height_mm == 12.34
    assert turned.tips_over is False


# --- a job that will print: busy printer, unverified upload, deleted temp paths --------------------


def _ready_file(tmp_path: Path) -> Path:
    path = tmp_path / "part.3mf"
    path.write_bytes(_sliced_3mf_bytes())
    return path


def test_a_busy_printer_stops_the_job_before_the_upload(tmp_path, capsys):
    from bambu_cli.errors import PrinterError

    def busy(_printer, name):
        raise PrinterError(f"Not starting {name}: the printer is busy", extra={"printed": False, "sent": False})

    calls = []
    steps = JobSteps(
        upload=lambda _a: calls.append("upload"), print_=lambda _a: calls.append("print"), check_ready=busy
    )
    with pytest.raises(PrinterError):
        _run_job(_ctx(), _parse(["job", str(_ready_file(tmp_path)), "--confirm", "--json"]), steps)
    payload = json.loads(capsys.readouterr().out)
    assert calls == []
    assert payload["failed_step"] == "print"
    assert payload["uploaded"] is False and payload["printed"] is False
    assert payload["next_command"] == ["status", "--json"]


def test_an_upload_without_confirm_does_not_ask_whether_the_printer_is_ready(tmp_path):
    calls = []
    steps = JobSteps(upload=lambda _a: "part.3mf", check_ready=lambda *_a: calls.append("asked"))
    _run_job(_ctx(), _parse(["job", str(_ready_file(tmp_path))]), steps)
    assert calls == []


def test_an_upload_of_unknown_size_is_not_started(tmp_path, capsys):
    ctx = _ctx()
    calls = []

    def upload(_args):
        ctx.printer().last_size_verified = False
        return "part.3mf"

    steps = JobSteps(upload=upload, print_=lambda _a: calls.append("print"))
    with pytest.raises(BambuError):
        _run_job(ctx, _parse(["job", str(_ready_file(tmp_path)), "--confirm", "--json"]), steps)
    payload = json.loads(capsys.readouterr().out)
    assert calls == []
    assert payload["uploaded"] is True and payload["printed"] is False
    assert payload["next_command"][:2] == ["print", "part.3mf"]


@pytest.mark.parametrize("keep", [False, True])
def test_paths_in_a_deleted_temp_dir_are_not_reported(tmp_path, capsys, monkeypatch, keep):
    import shutil

    if keep:
        monkeypatch.setenv("BAMBU_KEEP_WORKDIR", "1")
    else:
        monkeypatch.delenv("BAMBU_KEEP_WORKDIR", raising=False)
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("part.3mf", _sliced_3mf_bytes())
    _run_job(_ctx(), _parse(["job", str(bundle), "--json"]), JobSteps(upload=lambda _a: "part.3mf"))
    payload = json.loads(capsys.readouterr().out)
    assert "_temp_dirs" not in payload
    for key in ("workdir", "extracted_path", "printable_path"):
        assert (payload[key] is not None) is keep, key
    if keep:
        shutil.rmtree(payload["workdir"])


def test_zip_dry_run_says_a_project_3mf_will_be_sliced(tmp_path, capsys):
    project = io.BytesIO()
    with zipfile.ZipFile(project, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    bundle = tmp_path / "bundle.zip"
    with zipfile.ZipFile(bundle, "w") as zf:
        zf.writestr("part.3mf", project.getvalue())
    _run_job(_ctx(), _parse(["job", str(bundle), "--dry-run", "--json"]), JobSteps())
    payload = json.loads(capsys.readouterr().out)
    assert payload["would_slice"] is True
    assert payload["remote_name"] == "part_3mf_sliced.3mf"


def test_paths_inside_an_error_detail_are_cleared_too(tmp_path, capsys):
    from bambu_cli.job.support import _emit_job_failure

    gone = str(tmp_path / "work")
    summary = {"command": "job", "_temp_dirs": [gone], "workdir": gone}
    detail = {"file": f"{gone}/part.stl", "nested": {"output": gone}, "note": "kept"}
    _emit_job_failure(argparse.Namespace(json=True, cmd="job"), summary, "slice", 5, "no", detail=detail)
    payload = json.loads(capsys.readouterr().out)
    assert payload["slice_error"] == {"file": None, "nested": {"output": None}, "note": "kept"}


def test_copies_that_spill_onto_more_plates_are_uploaded_but_not_started(tmp_path, capsys):
    model = tmp_path / "part.stl"
    model.write_bytes(b"solid x\nendsolid x\n")

    def slice_(args):
        out = Path(args.output) / "part.3mf"
        out.write_bytes(_sliced_3mf_bytes())
        return SliceResult(str(out), plates=[1, 2])

    calls = []
    steps = JobSteps(slice=slice_, upload=lambda _a: "part.3mf", print_=lambda _a: calls.append("print"))
    argv = ["job", str(model), "--copies", "20", "--output", str(tmp_path), "--confirm", "--json"]
    with pytest.raises(BambuError):
        _run_job(_ctx(), _parse(argv), steps)
    payload = json.loads(capsys.readouterr().out)
    assert calls == []
    assert (payload["uploaded"], payload["printed"], payload["plates"]) == (True, False, [1, 2])
    assert payload["failed_step"] == "print"
    assert payload["next_command"][:2] == ["print", "part.3mf"]


def test_a_connection_somebody_else_holds_is_not_closed_by_the_job(tmp_path):
    ctx = _ctx()
    printer = ctx.printer()
    held, released, checked = [], [], []
    printer.hold_mqtt = lambda: held.append(1)
    printer.release_mqtt = lambda: released.append(1)
    steps = JobSteps(upload=lambda _a: "part.3mf", print_=lambda _a: None, check_ready=lambda *_a: checked.append(1))
    argv = ["job", str(_ready_file(tmp_path)), "--confirm"]
    printer._mqtt_session = object()
    _run_job(ctx, _parse(argv), steps)
    assert (held, released, checked) == ([], [], [1])
    printer._mqtt_session = None
    _run_job(ctx, _parse(argv), steps)
    assert (held, released, checked) == ([1], [1], [1, 1])


def test_a_deleted_windows_folder_is_cleared_in_either_spelling(monkeypatch):
    from bambu_cli.job import support

    monkeypatch.setattr(support.os, "sep", "\\")
    gone = "C:\\tmp\\work"
    data = {
        "_temp_dirs": [gone],
        "a": gone,
        "b": f"{gone}\\x.stl",
        "c": "C:/tmp/work/x.stl",
        "d": "C:/tmp/workshop/x.stl",
    }
    assert support._reportable(data) == {"a": None, "b": None, "c": None, "d": "C:/tmp/workshop/x.stl"}
