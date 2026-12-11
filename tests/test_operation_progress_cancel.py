"""Unit and integration tests for OperationControl, progress streaming, and cooperative cancellation."""

from __future__ import annotations

import argparse
import io
import os
import signal
import sys
import threading
import time
import zipfile
from unittest.mock import MagicMock

import pytest

from bambu_cli.commands.files import cmd_upload
from bambu_cli.context import RuntimeContext, Settings
from bambu_cli.download.downloader import _cmd_download
from bambu_cli.interactive.core import GoSteps, WizardState, fetch_model, run_prepare_pipeline
from bambu_cli.job.orchestrate import _run_job
from bambu_cli.job.steps import JobSteps
from bambu_cli.operation import OperationCancelled, OperationControl, call_with_control
from bambu_cli.slicer.orca import _run_orcaslicer


def test_operation_control_throttles_and_cancels():
    events: list[tuple[str, int | None, str | None]] = []
    ctrl = OperationControl(on_progress=lambda stage, pct, detail: events.append((stage, pct, detail)))

    ctrl.report("Downloading", 0, "cube.stl")
    ctrl.report("Downloading", 0, "cube.stl")  # duplicate suppressed
    ctrl.report("Downloading", 45, "cube.stl")
    ctrl.report("Downloading", 120, "cube.stl")  # clamped to 100
    ctrl.report("Slicing", None, "cube.stl")
    assert events == [
        ("Downloading", 0, "cube.stl"),
        ("Downloading", 45, "cube.stl"),
        ("Downloading", 100, "cube.stl"),
        ("Slicing", None, "cube.stl"),
    ]

    assert not ctrl.is_cancelled
    ctrl.cancel()
    assert ctrl.is_cancelled
    ctrl.report("Slicing", 50, "cube.stl")  # suppressed after cancel
    assert len(events) == 4
    with pytest.raises(OperationCancelled):
        ctrl.check_cancelled("stopped")


def test_call_with_control_backward_compatible_with_legacy_fakes():
    ctrl = OperationControl()
    seen: list[object] = []

    def legacy_fn(ns):
        seen.append(("legacy", ns))
        return "ok-legacy"

    def control_fn(ns, *, control=None):
        seen.append(("control", ns, control))
        return "ok-control"

    def kwargs_fn(ns, **kwargs):
        seen.append(("kwargs", ns, kwargs.get("control")))
        return "ok-kwargs"

    assert call_with_control(legacy_fn, "a", control=ctrl) == "ok-legacy"
    assert call_with_control(control_fn, "b", control=ctrl) == "ok-control"
    assert call_with_control(kwargs_fn, "c", control=ctrl) == "ok-kwargs"
    # When control is None, no extra kwarg is passed even to **kwargs functions.
    assert call_with_control(kwargs_fn, "d", control=None) == "ok-kwargs"
    assert seen == [
        ("legacy", "a"),
        ("control", "b", ctrl),
        ("kwargs", "c", ctrl),
        ("kwargs", "d", None),
    ]


class _ChunkedResponse:
    def __init__(self, chunks: list[bytes], total: int, url: str = "https://example.com/model.stl") -> None:
        self._chunks = list(chunks)
        self._total = total
        self._url = url
        self.headers = {"Content-Type": "application/octet-stream", "Content-Length": str(total)}

    def getheader(self, name: str, default=None):
        for k, v in self.headers.items():
            if k.lower() == name.lower():
                return v
        return default

    def geturl(self) -> str:
        return self._url

    def read(self, _size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        return self._chunks.pop(0)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_cmd_download_reports_progress_and_cancels_cleanly(tmp_path):
    chunk = b"A" * 4096
    chunks = [chunk] * 4
    total = len(chunk) * len(chunks)

    events: list[tuple[str, int | None, str | None]] = []
    ctrl = OperationControl(on_progress=lambda s, p, d: events.append((s, p, d)))

    class _FakeOpener:
        def open(self, req, timeout=None):
            return _ChunkedResponse(chunks, total)

    args = argparse.Namespace(
        url="https://example.com/model.stl",
        output=str(tmp_path),
        name=None,
        max_download_mb=10,
        json=False,
        progress=True,
    )
    out = _cmd_download(args, opener_factory=lambda: _FakeOpener(), control=ctrl)
    assert os.path.isfile(out)
    percents = [p for s, p, _ in events if s == "Downloading" and p is not None]
    assert percents[0] == 0
    assert 25 in percents
    assert 100 in percents

    # Now cancel mid-download and verify partial file & placeholder are removed.
    cancel_dir = tmp_path / "cancel_run"
    cancel_dir.mkdir()
    ctrl2 = OperationControl()
    read_count = 0

    class _CancellingResponse(_ChunkedResponse):
        def read(self, _size: int = -1) -> bytes:
            nonlocal read_count
            read_count += 1
            if read_count == 2:
                ctrl2.cancel()
            return super().read(_size)

    class _FakeOpener2:
        def open(self, req, timeout=None):
            return _CancellingResponse([chunk] * 5, len(chunk) * 5)

    args2 = argparse.Namespace(
        url="https://example.com/model.stl",
        output=str(cancel_dir),
        name=None,
        max_download_mb=10,
        json=False,
        progress=True,
    )
    with pytest.raises(OperationCancelled):
        _cmd_download(args2, opener_factory=lambda: _FakeOpener2(), control=ctrl2)
    assert list(cancel_dir.iterdir()) == []


def test_run_orcaslicer_forwards_progress_and_cancels_subprocess(tmp_path):
    # 1. Verify stdout percentage lines are forwarded to OperationControl.
    events: list[tuple[str, int | None, str | None]] = []
    ctrl = OperationControl(on_progress=lambda s, p, d: events.append((s, p, d)))
    script = "import sys; print('Slicing 25%', flush=True); print('Exporting 80%', flush=True)"
    res = _run_orcaslicer(
        [sys.executable, "-c", script],
        slicer_timeout=10,
        show_progress=False,
        filepath=str(tmp_path / "cube.stl"),
        control=ctrl,
    )
    assert res.returncode == 0
    assert ("Slicing", 25, "cube.stl") in events
    assert ("Slicing", 80, "cube.stl") in events

    # 2. Verify cooperative cancellation terminates the slicer subprocess promptly on all platforms.
    ready_file = tmp_path / "ready.flag"
    sleeper = f"import time; open({str(ready_file)!r}, 'w').write('ready'); time.sleep(30)"
    ctrl_cancel = OperationControl()

    def _trigger_cancel() -> None:
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        ctrl_cancel.cancel()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(OperationCancelled):
        _run_orcaslicer(
            [sys.executable, "-c", sleeper],
            slicer_timeout=15,
            show_progress=False,
            filepath=str(tmp_path / "cube.stl"),
            control=ctrl_cancel,
        )
    elapsed = time.monotonic() - started
    t.join(timeout=5)
    assert ready_file.exists()
    assert elapsed < 10.0, f"cancellation took {elapsed:.1f}s instead of killing the subprocess promptly"


@pytest.mark.skipif(os.name == "nt", reason="process-group kill is POSIX-only")
def test_run_orcaslicer_kills_process_group_on_cancel(tmp_path):
    # Verify cooperative cancellation kills the whole POSIX process group (parent + child).
    child_pid_file = tmp_path / "child.pid"
    sleeper = (
        "import subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(child_pid_file)!r}, 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    ctrl_cancel = OperationControl()

    def _trigger_cancel() -> None:
        deadline = time.monotonic() + 5.0
        while not child_pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        ctrl_cancel.cancel()

    t = threading.Thread(target=_trigger_cancel, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(OperationCancelled):
        _run_orcaslicer(
            [sys.executable, "-c", sleeper],
            slicer_timeout=15,
            show_progress=False,
            filepath=str(tmp_path / "cube.stl"),
            control=ctrl_cancel,
        )
    elapsed = time.monotonic() - started
    t.join(timeout=5)
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())
    # Give OS a moment to reap the SIGKILLed child process.
    deadline = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline:
        try:
            os.kill(child_pid, 0)
        except ProcessLookupError:
            alive = False
            break
        time.sleep(0.05)
    assert not alive, f"child process {child_pid} survived process-group kill"
    assert elapsed < 10.0, f"process-group cancel blocked {elapsed:.1f}s"


def test_interactive_pipeline_reports_stages_and_handles_legacy_steps(tmp_path):
    # Create a zip containing an STL so Downloading -> Extracting -> Slicing all fire.
    zip_path = tmp_path / "model.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("part.stl", "solid part\nendsolid part\n")
    sliced = tmp_path / "part.gcode.3mf"
    with zipfile.ZipFile(sliced, "w") as zf:
        zf.writestr("Metadata/slice_info.config", "<config/>")

    # Configure fake slicer settings so slicer_preflight_problem passes.
    orca = tmp_path / "orca"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(orca, 0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True)
    from bambu_cli import context as _context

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
        events: list[tuple[str, int | None, str | None]] = []
        ctrl = OperationControl(on_progress=lambda s, p, d: events.append((s, p, d)))
        # Legacy fakes that only accept (ns,) — no control kwarg!
        steps = GoSteps(
            download=lambda ns: str(zip_path),
            slice=lambda ns: str(sliced),
        )
        state = WizardState(source="https://example.com/model.zip")
        workdir = tmp_path / "work"
        workdir.mkdir()
        run_prepare_pipeline(steps, state, str(workdir), control=ctrl)
        stages = [s for s, _, _ in events]
        assert "Downloading" in stages
        assert "Extracting" in stages
        assert "Slicing" in stages

        # Pre-cancelled control aborts before calling download.
        ctrl_cancelled = OperationControl()
        ctrl_cancelled.cancel()
        called = []
        with pytest.raises(OperationCancelled):
            fetch_model(GoSteps(download=lambda ns: called.append(ns)), state, str(workdir), control=ctrl_cancelled)
        assert called == []
    finally:
        _context.set_current(saved)


def test_upload_and_job_bridge_progress_and_start_stage(tmp_path):
    gcode_3mf = tmp_path / "cube.gcode.3mf"
    with zipfile.ZipFile(gcode_3mf, "w") as zf:
        zf.writestr("Metadata/plate_1.gcode", "G28\n")
    filesize = gcode_3mf.stat().st_size

    events: list[tuple[str, int | None, str | None]] = []
    ctrl = OperationControl(on_progress=lambda s, p, d: events.append((s, p, d)))

    fake_printer = MagicMock()
    fake_printer.last_size_verified = True
    fake_printer.remote_file_path.side_effect = lambda name: f"/{name}"
    fake_printer.status.return_value = {"gcode_state": "IDLE"}

    def _fake_upload(local_path, remote_path, timeout=None, progress_callback=None, on_resume=None):
        half = filesize // 2
        if progress_callback:
            progress_callback(b"x" * half)
        if on_resume:
            on_resume(half)
        if progress_callback:
            progress_callback(b"x" * (filesize - half))
        return True

    fake_printer.upload_file.side_effect = _fake_upload
    ctx = RuntimeContext(settings=Settings(printer_ip="192.168.1.23", printer_model="P1S"))
    ctx._printer = fake_printer

    printed = []
    steps = JobSteps(
        upload=lambda ns, control=None: cmd_upload(ns, ctx=ctx, control=control),
        print_=lambda ns: printed.append(ns),
    )
    job_args = argparse.Namespace(
        cmd="job",
        source=str(gcode_3mf),
        confirm=True,
        upload_only=False,
        dry_run=False,
        json=False,
    )
    _run_job(ctx, job_args, steps=steps, control=ctrl)
    assert len(printed) == 1
    assert any(s == "Uploading" and p is not None and p > 0 for s, p, _ in events)
    assert any(s == "Uploading" and p == 100 for s, p, _ in events)
    assert events[-1][0] == "Starting the print"
