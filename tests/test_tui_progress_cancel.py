"""TUI pilot tests for live stage progress, form locking, narrow auto-scroll, and cancellation."""

from __future__ import annotations

import argparse
import os
import threading
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Checkbox, Input, LoadingIndicator, RadioSet, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.operation import OperationCancelled  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.confirm import ConfirmModal  # noqa: E402
from bambu_cli.tui.screens.dashboard import DashboardScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from bambu_cli.tui.services import StatusSnapshot  # noqa: E402
from bambu_cli.tui.widgets.busy import BusyStatus  # noqa: E402
from bambu_cli.tui.widgets.job_hero import WideBar  # noqa: E402
from tests.tui_text import widget_text  # noqa: E402


def _snap():
    return StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": "IDLE",
            "mc_percent": 0,
            "nozzle_temper": 25,
            "bed_temper": 25,
            "layer_num": 0,
            "total_layer_num": 100,
            "mc_remaining_time": 0,
        },
        ams={"active_tray": 0, "units": []},
    )


class _ScriptedStatus:
    def fetch(self, args):
        return _snap()


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


def _install_ready_settings(tmp_path):
    from bambu_cli.context import RuntimeContext, Settings

    orca = tmp_path / "orca"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(orca, 0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True)
    settings = Settings(
        printer_ip="192.168.1.23",
        printer_model="P1S",
        nozzle_size="0.4",
        orca_slicer=str(orca),
        profiles_dir=str(profiles),
    )
    _context.set_current(RuntimeContext(settings=settings))
    return settings


def _args():
    return argparse.Namespace(cmd="tui", sim=False, json=False, verbose=False)


def _deps(steps=None):
    return TuiDeps(
        status_provider=_ScriptedStatus(),
        steps=steps,
        ams_detector=lambda args: None,
        poll_interval=0.01,
    )


def _sliced_3mf(path, name="cube.gcode.3mf"):
    p = Path(path) / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config><metadata key="prediction" value="6120"/>'
            '<metadata key="weight" value="13.05"/></config>',
        )
    return str(p)


async def _wait_for(predicate, pilot, *, max_steps: int = 80):
    for _ in range(max_steps):
        if predicate():
            return
        await pilot.pause(0.02)
    assert predicate(), "timed out waiting for condition"


async def test_prepare_streams_stage_progress_and_locks_form_controls(tmp_path):
    _install_ready_settings(tmp_path)
    stl = tmp_path / "remote.stl"
    stl.write_text("solid c\nendsolid c\n", encoding="utf-8")
    sliced = _sliced_3mf(tmp_path)

    dl_gate = threading.Event()
    slice_gate = threading.Event()
    dl_started = threading.Event()
    slice_started = threading.Event()

    def fake_download(ns, *, control=None):
        dl_started.set()
        if control is not None:
            control.report("Downloading", 45, "remote.stl")
        dl_gate.wait(5)
        return str(stl)

    def fake_slice(ns, *, control=None):
        slice_started.set()
        if control is not None:
            control.report("Slicing", 60, "remote.stl")
        slice_gate.wait(5)
        return sliced

    steps = GoSteps(download=fake_download, slice=fake_slice)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+n")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, PrepareScreen)
            screen.query_one("#source-input", Input).value = "https://example.com/remote.stl"
            screen.start_prepare()

            await _wait_for(dl_started.is_set, pilot)
            busy = screen.query_one("#prepare-busy", BusyStatus)
            await _wait_for(lambda: "45%" in widget_text(busy.query_one(".busy-label", Static)), pilot)

            assert busy.has_class("shown")
            assert busy.query_one(LoadingIndicator) is not None
            assert busy.query_one(".busy-bar", WideBar).display is True
            assert busy.query_one(".busy-bar", WideBar).percent == 45
            assert "s" in widget_text(busy.query_one(".busy-elapsed", Static))

            # All form inputs are disabled while preparing, Cancel is shown.
            for selector in (
                "#source-input",
                "#feed-set",
                "#material-set",
                "#quality-set",
                "#supports-check",
                "#prepare-button",
                "#orient-button",
                "#settings-button",
            ):
                assert screen.query_one(selector).disabled is True
            cancel_btn = screen.query_one("#cancel-button", Button)
            assert cancel_btn.has_class("shown")
            assert cancel_btn.disabled is False
            await pilot.pause()
            assert app.focused is not None
            assert app.focused.id == "cancel-button"

            # Advance to slicing stage.
            dl_gate.set()
            await _wait_for(slice_started.is_set, pilot)
            await _wait_for(lambda: "Slicing… 60%" in widget_text(busy.query_one(".busy-label", Static)), pilot)
            assert busy.query_one(".busy-bar", WideBar).percent == 60

            # Finish slicing.
            slice_gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            assert not busy.has_class("shown")
            assert not cancel_btn.has_class("shown")
            for selector in (
                "#source-input",
                "#feed-set",
                "#material-set",
                "#quality-set",
                "#supports-check",
                "#prepare-button",
                "#orient-button",
                "#settings-button",
            ):
                assert screen.query_one(selector).disabled is False
            assert screen.result is not None
            assert app.focused is not None
            assert app.focused.id == "print-button"
    finally:
        dl_gate.set()
        slice_gate.set()


async def test_narrow_terminal_scrolls_busy_status_into_view_on_prepare_and_orient(tmp_path):
    _install_ready_settings(tmp_path)
    gate = threading.Event()
    started = threading.Event()

    def slow_download(ns, *, control=None):
        started.set()
        if control is not None:
            control.report("Downloading", 20, "model.stl")
        gate.wait(5)
        raise OperationCancelled("Download cancelled.")

    steps = GoSteps(download=slow_download, slice=lambda ns: "")
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test(size=(80, 18)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+n")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, PrepareScreen)
            screen.query_one("#source-input", Input).value = "https://example.com/model.stl"

            # 1. Start Prepare on narrow terminal: busy status scrolls into view immediately.
            screen.start_prepare()
            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            status = screen.query_one("#prepare-status", Static)
            busy = screen.query_one("#prepare-busy", BusyStatus)
            assert app.screen.region.contains_region(status.region)
            assert app.screen.region.contains_region(busy.region)

            # Cancel via Escape, then verify Orient fetch also auto-scrolls on narrow terminal.
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, PrepareScreen)

            # Scroll back to top before triggering Orient fetch.
            screen.query_one("#prepare-body").scroll_home(animate=False)
            await pilot.pause()
            started.clear()
            screen.action_orient()
            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert app.screen.region.contains_region(status.region)
            assert app.screen.region.contains_region(busy.region)

            await pilot.press("escape")
            await pilot.pause()
            gate.set()
            await pilot.app.workers.wait_for_complete()
    finally:
        gate.set()


@pytest.mark.parametrize("cancel_via", ["escape", "button"])
async def test_cancel_prepare_stops_worker_cleans_workdir_and_preserves_form(tmp_path, cancel_via):
    _install_ready_settings(tmp_path)
    seen: dict[str, object] = {}
    started = threading.Event()
    gate = threading.Event()

    def slow_download(ns, *, control=None):
        seen["workdir"] = ns.output
        seen["control"] = control
        started.set()
        if control is not None:
            control.report("Downloading", 15, "model.stl")
        while not gate.is_set():
            if control is not None and control.is_cancelled:
                raise OperationCancelled("Download cancelled.")
            gate.wait(0.02)
        return str(tmp_path / "never.stl")

    steps = GoSteps(download=slow_download, slice=lambda ns: "")
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+n")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, PrepareScreen)

            # Customize all form controls before preparing.
            screen.query_one("#source-input", Input).value = "https://example.com/model.stl"
            screen.query_one("#material-petg").value = True
            screen.query_one("#quality-fine").value = True
            screen.query_one("#supports-check", Checkbox).value = True
            await pilot.pause()

            screen.start_prepare()
            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert app.focused is not None
            assert app.focused.id == "cancel-button"

            if cancel_via == "escape":
                await pilot.press("escape")
            else:
                await pilot.click("#cancel-button")
            await pilot.pause()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            # Cancel event was signalled, workdir cleaned, screen stayed open, form intact.
            assert seen["control"].is_cancelled is True
            assert not os.path.exists(str(seen["workdir"]))
            assert isinstance(app.screen, PrepareScreen)
            assert screen.query_one("#source-input", Input).value == "https://example.com/model.stl"
            assert screen.selected_material() == "PETG"
            assert screen.selected_quality() == "fine"
            assert screen.selected_supports() is True
            assert screen.query_one("#source-input", Input).disabled is False
            assert "Cancelled" in widget_text(screen.query_one("#prepare-status", Static))
            assert app.focused is not None
            assert app.focused.id == "prepare-button"

            # Pressing Escape when idle still pops back to the dashboard.
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
    finally:
        gate.set()


async def test_confirm_modal_streams_upload_progress_and_start_transition(tmp_path):
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid c\nendsolid c\n", encoding="utf-8")
    sliced = _sliced_3mf(tmp_path)

    upload_gate = threading.Event()
    start_gate = threading.Event()
    upload_reported = threading.Event()
    start_reported = threading.Event()

    def fake_job(ns, *, control=None):
        if control is not None:
            control.report("Uploading", 68, "cube.gcode.3mf")
        upload_reported.set()
        upload_gate.wait(5)
        if ns.confirm and control is not None:
            control.report("Starting the print", None, "cube.gcode.3mf")
        start_reported.set()
        start_gate.wait(5)

    steps = GoSteps(download=lambda ns: str(stl), slice=lambda ns: sliced, job=fake_job)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+n")
            await pilot.pause()
            prepare = app.screen
            assert isinstance(prepare, PrepareScreen)
            prepare.query_one("#source-input", Input).value = str(stl)
            prepare.start_prepare()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            prepare.open_confirm()
            await pilot.pause()
            modal = app.screen
            assert isinstance(modal, ConfirmModal)

            await pilot.click("#confirm-print")
            await _wait_for(upload_reported.is_set, pilot)
            busy = modal.query_one("#confirm-busy", BusyStatus)
            await _wait_for(lambda: "Uploading… 68%" in widget_text(busy.query_one(".busy-label", Static)), pilot)
            assert busy.has_class("shown")
            assert busy.query_one(".busy-bar", WideBar).percent == 68
            assert app.job_in_flight is True

            # Escape while uploading/starting does not dismiss or cancel.
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)

            # Transition to MQTT print-start.
            upload_gate.set()
            await _wait_for(start_reported.is_set, pilot)
            await _wait_for(lambda: "Starting the print…" in widget_text(busy.query_one(".busy-label", Static)), pilot)
            assert busy.query_one(".busy-bar", WideBar).display is False

            start_gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            assert app.job_in_flight is False
    finally:
        upload_gate.set()
        start_gate.set()


async def test_prepare_error_restores_focus_to_prepare_button(tmp_path):
    _install_ready_settings(tmp_path)
    gate = threading.Event()
    started = threading.Event()

    def failing_download(ns, *, control=None):
        started.set()
        gate.wait(5)
        raise RuntimeError("Download failed.")

    steps = GoSteps(download=failing_download, slice=lambda ns: "")
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test(size=(80, 18)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+n")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, PrepareScreen)
            screen.query_one("#source-input", Input).value = "https://example.com/broken.stl"
            screen.start_prepare()

            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert app.focused is not None
            assert app.focused.id == "cancel-button"

            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            assert app.focused is not None
            assert app.focused.id == "prepare-button"
            status = screen.query_one("#prepare-status", Static)
            assert "Download failed." in widget_text(status)
            assert app.screen.region.contains_region(status.region)
    finally:
        gate.set()


async def test_orient_fetch_error_and_success_restore_focus_to_orient_button(tmp_path):
    from bambu_cli.tui.screens.orient import OrientScreen

    _install_ready_settings(tmp_path)
    stl = tmp_path / "remote.stl"
    stl.write_text(
        "solid c\n"
        "facet normal 0 0 1\nouter loop\n"
        "vertex 0 0 0\nvertex 10 0 0\nvertex 0 10 0\n"
        "endloop\nendfacet\nendsolid c\n",
        encoding="utf-8",
    )

    fail_first = True
    gate = threading.Event()
    started = threading.Event()

    def scripted_download(ns, *, control=None):
        started.set()
        gate.wait(5)
        if fail_first:
            raise RuntimeError("Orient fetch failed.")
        return str(stl)

    steps = GoSteps(download=scripted_download, slice=lambda ns: "")
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test(size=(120, 32)) as pilot:
            await pilot.pause()
            await pilot.press("ctrl+n")
            await pilot.pause()
            screen = app.screen
            assert isinstance(screen, PrepareScreen)
            screen.query_one("#source-input", Input).value = "https://example.com/remote.stl"

            # 1. Orient fetch error restores focus to #orient-button.
            screen.action_orient()
            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert app.focused is not None
            assert app.focused.id == "cancel-button"

            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, PrepareScreen)
            assert app.focused is not None
            assert app.focused.id == "orient-button"
            assert "Orient fetch failed." in widget_text(screen.query_one("#prepare-status", Static))

            # 2. Orient fetch success opens OrientScreen; dismissing returns focus to #orient-button.
            fail_first = False
            started.clear()
            gate.clear()
            screen.action_orient()
            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert app.focused is not None
            assert app.focused.id == "cancel-button"

            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            assert isinstance(app.screen, OrientScreen)

            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, PrepareScreen)
            assert app.focused is not None
            assert app.focused.id == "orient-button"
    finally:
        gate.set()


async def test_narrow_terminal_prepare_success_focuses_and_keeps_print_button_in_viewport(tmp_path):
    """Focus restoration to #print-button must not race with post-refresh scrolling on 80x24."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid c\nendsolid c\n", encoding="utf-8")
    sliced = _sliced_3mf(tmp_path)

    steps = GoSteps(download=lambda ns: str(stl), slice=lambda ns: sliced)
    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+n")
        await pilot.pause()
        await pilot.app.workers.wait_for_complete()
        await pilot.pause()

        screen = app.screen
        assert isinstance(screen, PrepareScreen)
        body = screen.query_one("#prepare-body")
        button = screen.query_one("#print-button")
        preview = screen.query_one("#preview", Static)
        assert not body.region.contains_region(button.region)

        source_input = screen.query_one("#source-input", Input)
        source_input.value = str(stl)
        source_input.focus()
        await pilot.press("enter")
        await pilot.pause()
        await pilot.app.workers.wait_for_complete()
        await pilot.pause(0.3)

        assert app.focused is button
        assert "Estimate" in widget_text(preview)
        assert app.screen.region.contains_region(preview.region)
        assert app.screen.region.contains_region(button.region)
        assert body.region.contains_region(button.region)

