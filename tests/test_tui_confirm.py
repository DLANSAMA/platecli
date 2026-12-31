"""Pilot tests for the confirm modal — the TUI's only physical-action gate.

Every case drives the real screens with a fake ``GoSteps`` job runner, so the
assertions are about what namespace the pipeline *would* receive: nothing here
touches a printer, and ``confirm=True`` can only originate from the modal's
"Start print" button.
"""

from __future__ import annotations

import argparse
import os
import zipfile

import pytest

pytest.importorskip("textual")

from textual.widgets import Input, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.confirm import ConfirmModal  # noqa: E402
from bambu_cli.tui.screens.monitor import MonitorScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from bambu_cli.tui.services import StatusSnapshot  # noqa: E402
from tests.tui_text import renderable_text, widget_text  # noqa: E402

_IDLE = StatusSnapshot(ok=True, raw={"gcode_state": "IDLE", "mc_percent": 0}, ams={"units": []})


class FakeStatusProvider:
    def __init__(self, snapshots=None):
        self._snapshots = list(snapshots) if snapshots else [_IDLE]
        self.calls = 0

    def fetch(self, args):
        self.calls += 1
        return self._snapshots[min(self.calls - 1, len(self._snapshots) - 1)]


class Recorder:
    def __init__(self, return_value=None, raises=None):
        self.calls = []
        self.return_value = return_value
        self.raises = raises

    def __call__(self, ns=None, **kwargs):
        self.calls.append(ns)
        if self.raises is not None:
            raise self.raises
        return self.return_value


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    """Never let a declined print drop its preserved file in the repo.

    ``preserve_printable`` relocates the sliced file into the *current working
    directory* by design; tests that decline must therefore own their cwd.
    """
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)


def _install_ready_settings(tmp_path, **overrides):
    from dataclasses import replace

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
    settings = replace(settings, **overrides)
    _context.set_current(RuntimeContext(settings=settings))
    return settings


def _args(**kwargs):
    base = {"cmd": "tui", "sim": False, "json": False, "verbose": False}
    base.update(kwargs)
    return argparse.Namespace(**base)


def _make_stl(tmp_path, name="cube.stl"):
    p = tmp_path / name
    p.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    return str(p)


def _sliced_3mf(path, name="cube.gcode.3mf"):
    p = path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config>'
            '<metadata key="prediction" value="6120"/>'
            '<metadata key="weight" value="13.05"/>'
            "</config>",
        )
    return str(p)


def _slicer_into_workdir(tmp_path):
    """A fake slicer that writes the .3mf inside the workdir, like the real one."""

    def _slice(ns=None, **kwargs):
        return _sliced_3mf(__import__("pathlib").Path(ns.output))

    return _slice


def _deps(steps, ams_detector=None, **kwargs):
    kwargs.setdefault("poll_interval", 0.01)
    return TuiDeps(
        status_provider=FakeStatusProvider(),
        steps=steps,
        ams_detector=ams_detector if ams_detector is not None else (lambda args: None),
        **kwargs,
    )


async def _settle(pilot):
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def _text(widget) -> str:
    return widget_text(widget)


async def _prepare_to_preview(pilot, source):
    """dashboard → ctrl+n → source → prepared preview; returns the prepare screen."""
    await pilot.press("ctrl+n")
    await _settle(pilot)
    screen = pilot.app.screen
    assert isinstance(screen, PrepareScreen)
    screen.query_one("#source-input", Input).value = source
    screen.query_one("#source-input", Input).focus()
    await pilot.press("enter")
    await _settle(pilot)
    assert screen.result is not None, "prepare did not reach the preview"
    return screen


async def _open_modal(pilot, screen):
    screen.open_confirm()
    await _settle(pilot)
    modal = pilot.app.screen
    assert isinstance(modal, ConfirmModal)
    return modal


async def _press_button(pilot, modal, button_id):
    modal.query_one(button_id).press()
    await _settle(pilot)


# ---------------------------------------------------------------------------


async def test_start_print_passes_confirm_true_exactly_once(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        # Nothing has been sent just by preparing.
        assert job.calls == []
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

    assert len(job.calls) == 1
    assert [ns.confirm for ns in job.calls] == [True]
    assert job.calls[0].source.endswith(".gcode.3mf")


async def test_upload_only_passes_confirm_false(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-upload")
        assert isinstance(pilot.app.screen, PrepareScreen)
        message = _text(pilot.app.screen.query_one("#prepare-status", Static))

    assert len(job.calls) == 1
    assert job.calls[0].confirm is False
    assert "Uploaded" in message
    # Upload-only must not open the monitor (nothing is printing).
    assert not any(isinstance(s, MonitorScreen) for s in app.screen_stack)


async def test_no_other_path_reaches_the_job_runner(tmp_path):
    """Preparing, backing out and declining never call the job pipeline."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await pilot.press("escape")  # back out
        await _settle(pilot)
        assert isinstance(pilot.app.screen, PrepareScreen)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-cancel")
        await pilot.press("escape")  # leave the prepare screen entirely
        await _settle(pilot)

    assert job.calls == []


async def test_backing_out_of_the_modal_keeps_the_prepared_file(tmp_path):
    """Esc in the modal returns ownership: the file and preview survive."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        printable = screen.result.state.printable_path
        await _open_modal(pilot, screen)
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(pilot.app.screen, PrepareScreen)
        assert screen.result is not None, "ownership was not handed back"
        assert os.path.exists(printable)
        assert screen.query_one("#print-button").disabled is False


async def test_decline_preserves_the_sliced_file_and_names_it(tmp_path, monkeypatch):
    """Cancel keeps the sliced file (wizard's decline path) and says where."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        workdir = screen.result.state.workdir
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-cancel")
        message = _text(pilot.app.screen.query_one("#prepare-status", Static))

    assert message.startswith("Nothing sent. Sliced file kept at ")
    kept = message.split("Nothing sent. Sliced file kept at ", 1)[1].strip()
    assert os.path.exists(kept), f"declining deleted the sliced file ({kept})"
    assert os.path.dirname(os.path.abspath(kept)) == str(cwd)
    assert not os.path.exists(workdir)


async def test_ams_mapping_only_when_detected_material_is_kept(tmp_path):
    """use_ams rides on the detected-material rule, through the real screens."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    def detector(args, on_active_slot=None):
        on_active_slot(2)
        return "PETG"

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        assert screen.selected_material() == "PETG"  # kept the detected material
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

    assert job.calls[0].use_ams is True
    assert job.calls[0].ams_mapping == "2"


async def test_ams_mapping_absent_when_user_changes_material(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    def detector(args, on_active_slot=None):
        on_active_slot(2)
        return "PETG"

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        screen = pilot.app.screen
        # The user overrides the detected PETG with ABS.
        screen.query_one("#material-abs").value = True
        await pilot.pause()
        screen.query_one("#source-input", Input).value = stl
        screen.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

    assert job.calls[0].confirm is True
    assert not getattr(job.calls[0], "use_ams", False)


async def test_failed_job_keeps_the_modal_open_and_the_file(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder(raises=BambuError("printer refused the upload", exit_code=6))
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        printable = screen.result.state.printable_path
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")
        assert isinstance(pilot.app.screen, ConfirmModal)
        assert "printer refused the upload" in _text(modal.query_one("#confirm-status", Static))
        assert os.path.exists(printable)
        assert app.job_in_flight is False
        assert modal.query_one("#confirm-print").disabled is False
        await _press_button(pilot, modal, "#confirm-cancel")


async def test_quit_is_refused_while_a_job_worker_is_in_flight(tmp_path):
    import threading

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    gate = threading.Event()
    started = threading.Event()

    def slow_job(ns=None, **kwargs):
        started.set()
        gate.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=slow_job)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _prepare_to_preview(pilot, stl)
            modal = await _open_modal(pilot, screen)
            modal.query_one("#confirm-print").press()
            while not started.is_set():
                await pilot.pause()
            assert app.job_in_flight is True
            printable = modal._state.printable_path
            # ctrl+q is Textual's PRIORITY quit binding: unlike plain "q" it
            # pierces a modal screen, so this is the quit path that can actually
            # reach the app while the modal owns the screen.
            await pilot.press("ctrl+q")
            await pilot.pause()
            assert app.is_running is True, "quit abandoned an in-flight upload"
            assert os.path.exists(printable), "quitting mid-upload destroyed the file"
            gate.set()
            await _settle(pilot)
            assert app.job_in_flight is False
    finally:
        gate.set()


async def test_start_print_opens_the_monitor(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps, poll_interval=0.01))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")
        assert isinstance(pilot.app.screen, MonitorScreen)


# --- the summary grid renders filenames as data, not Rich markup -----------


async def test_confirm_summary_shows_a_bracketed_filename_verbatim(tmp_path):
    """The one screen that names the file must not let Rich eat part of it.

    A ``str`` cell in a Rich grid is markup-parsed, so "model [remix].stl"
    renders as "model .stl" — the modal would then ask the user to confirm
    sending a file under a name that is not the file's name.
    """
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path, name="model [remix].stl")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        summary = widget_text(modal.query_one("#confirm-summary", Static))
        await _press_button(pilot, modal, "#confirm-cancel")

    assert "model [remix].stl" in summary


def test_confirm_summary_survives_a_markup_shaped_value():
    """A closing-tag shape must render, not raise MarkupError mid-modal."""
    from bambu_cli.tui.screens.confirm import _summary_table

    rows = [("Model", "a[/b]c.gcode"), ("Overrides", "process: layer_height=[0.98]")]
    text = renderable_text(_summary_table(rows))  # raises MarkupError against str cells
    assert "a[/b]c.gcode" in text
    assert "[0.98]" in text


# ---------------------------------------------------------------------------
# The AMS is read again when "Start print" is pressed (2026-11-05 audit, S-2):
# the slot captured while choosing the material can be minutes old by then.


def _changing_detector(*readings):
    """A detector that reports each ``(material, slot)`` in turn, then repeats the last."""
    calls = {"n": 0}

    def detector(args, on_active_slot=None):
        material, slot = readings[min(calls["n"], len(readings) - 1)]
        calls["n"] += 1
        if slot is not None:
            on_active_slot(slot)
        return material

    detector.calls = calls
    return detector


@pytest.mark.parametrize(
    ("second", "expected"),
    [
        (("PLA", 2), "now PLA in AMS A3"),
        (("PETG", 5), "now PETG in AMS B2"),
        ((None, None), "Could not confirm that PETG in AMS A3"),
    ],
)
async def test_start_print_is_refused_when_the_ams_changed(tmp_path, second, expected):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)
    detector = _changing_detector(("PETG", 2), second)

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        assert "AMS A3 (PETG)" in _text(modal.query_one("#confirm-summary", Static))
        await _press_button(pilot, modal, "#confirm-print")
        status = _text(modal.query_one("#confirm-status", Static))
        assert isinstance(pilot.app.screen, ConfirmModal)
        assert modal.query_one("#confirm-upload").disabled is False
        await _press_button(pilot, modal, "#confirm-cancel")

    assert job.calls == [], "the print was sent although the AMS no longer matched"
    assert expected in status
    assert "not started" in status


async def test_start_print_is_refused_before_sending_when_developer_mode_is_off(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": "3EC1AFFF9CFF"})
        on_active_slot(2)
        return "PETG"

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")
        status = _text(modal.query_one("#confirm-status", Static))
        await _press_button(pilot, modal, "#confirm-cancel")

    assert job.calls == []
    assert "Not starting the print: Developer Mode is off." in status
    assert "refused" not in status


async def test_external_spool_print_is_refused_before_sending_when_developer_mode_is_off(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    def detector(args, on_active_slot=None):
        on_active_slot.see_report({"fun": "3EC1AFFF9CFF"})
        return None  # no AMS material: the external spool

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        workdir = modal._state.workdir
        assert workdir and os.path.isdir(workdir)
        await _press_button(pilot, modal, "#confirm-print")
        status = _text(modal.query_one("#confirm-status", Static))
        kept = os.path.isdir(workdir)
        await _press_button(pilot, modal, "#confirm-cancel")

    assert job.calls == []
    assert "Not starting the print: Developer Mode is off." in status
    assert kept, "the slice was deleted after the refusal"


@pytest.mark.parametrize("kind", ["none", "raises"])
async def test_external_spool_print_goes_ahead_when_the_status_read_fails(tmp_path, kind):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)
    seen = {"n": 0}

    def detector(args, on_active_slot=None):
        seen["n"] += 1
        if kind == "raises" and seen["n"] > 1:
            raise RuntimeError("status read failed")
        return None

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

    assert [ns.confirm for ns in job.calls] == [True]


async def test_start_print_goes_ahead_when_the_ams_is_unchanged(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)
    detector = _changing_detector(("PETG", 2))

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

    assert detector.calls["n"] == 2, "the AMS was not read again before printing"
    assert [ns.confirm for ns in job.calls] == [True]
    assert job.calls[0].ams_mapping == "2"


async def test_upload_only_does_not_read_the_ams_again(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)
    detector = _changing_detector(("PETG", 2), (None, None))

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-upload")

    assert detector.calls["n"] == 1
    assert [ns.confirm for ns in job.calls] == [False]


async def test_confirm_modal_opens_with_focus_on_confirm_print(tmp_path):
    from textual.widgets import Button

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        assert isinstance(modal.focused, Button)
        assert modal.focused.id == "confirm-print"


async def test_confirm_modal_idle_ignores_navigation_and_quit_keys(tmp_path):
    """n/m/r/q on idle ConfirmModal must not push screens, quit, or delete the workdir."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        workdir = modal._state.workdir
        printable = modal._state.printable_path
        stack_len = len(app.screen_stack)
        modal.query_one("#confirm-print").focus()

        for key in ("n", "m", "r", "q"):
            await pilot.press(key)
            await pilot.pause()
            assert app.is_running is True, f"{key!r} quit the app from ConfirmModal"
            assert app.screen is modal, f"{key!r} covered or left ConfirmModal"
            assert len(app.screen_stack) == stack_len
            assert os.path.isdir(workdir), f"{key!r} deleted the sliced workdir"
            assert os.path.exists(printable), f"{key!r} deleted the sliced file"

        # Defensive app-level guards also refuse programmatic pushes over a modal.
        app.action_new_print()
        app.open_monitor()
        await pilot.pause()
        assert app.screen is modal
        assert len(app.screen_stack) == stack_len

        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)


async def test_confirm_modal_mid_upload_ignores_navigation_and_quit_keys(tmp_path):
    """During an active upload, n/m/r/q/ctrl+q and programmatic pushes leave ConfirmModal intact."""
    import threading

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    gate = threading.Event()
    started = threading.Event()

    def slow_job(ns=None, **kwargs):
        started.set()
        gate.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=slow_job)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _prepare_to_preview(pilot, stl)
            modal = await _open_modal(pilot, screen)
            modal.query_one("#confirm-upload").press()
            while not started.is_set():
                await pilot.pause()
            printable = modal._state.printable_path
            stack_len = len(app.screen_stack)

            for key in ("n", "m", "r", "q", "ctrl+q"):
                await pilot.press(key)
                await pilot.pause()
                assert app.is_running is True, f"{key!r} quit during upload"
                assert app.screen is modal, f"{key!r} covered ConfirmModal during upload"
                assert len(app.screen_stack) == stack_len
                assert os.path.exists(printable)

            app.action_new_print()
            app.open_monitor()
            await pilot.pause()
            assert app.screen is modal
            assert len(app.screen_stack) == stack_len

            gate.set()
            await _settle(pilot)
            assert isinstance(app.screen, PrepareScreen)
    finally:
        gate.set()


async def test_failed_start_print_restores_focus_to_confirm_print_and_preserves_tab_order(tmp_path):
    from textual.widgets import Button

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder(raises=BambuError("printer refused the print", exit_code=6))
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

        assert isinstance(pilot.app.screen, ConfirmModal)
        assert isinstance(modal.focused, Button)
        assert modal.focused.id == "confirm-print"
        assert app.focused is modal.focused
        assert "printer refused the print" in _text(modal.query_one("#confirm-status", Static))

        # Single Tab reaches Upload only directly without traversing #confirm-body.
        await pilot.press("tab")
        await pilot.pause()
        assert modal.focused is not None
        assert modal.focused.id == "confirm-upload"

        # Shift+Tab returns to Start print, and Enter retries immediately.
        await pilot.press("shift+tab")
        await pilot.pause()
        assert modal.focused is not None
        assert modal.focused.id == "confirm-print"
        await pilot.press("enter")
        await _settle(pilot)
        assert len(job.calls) == 2
        assert modal.focused is not None
        assert modal.focused.id == "confirm-print"

        await _press_button(pilot, modal, "#confirm-cancel")


async def test_an_unanswered_start_leaves_only_cancel(tmp_path):
    """The printer may be printing: neither a second start nor a second upload is offered."""
    from textual.widgets import Button

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder(raises=BambuError("sent, not acknowledged", exit_code=6, extra={"sent": True}))
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

        assert modal.query_one("#confirm-print", Button).disabled
        assert modal.query_one("#confirm-upload", Button).disabled
        assert modal.focused is not None and modal.focused.id == "confirm-cancel"
        modal._start_job(confirm=True)
        await _settle(pilot)
        assert len(job.calls) == 1
        await _press_button(pilot, modal, "#confirm-cancel")


async def test_failed_upload_only_restores_focus_to_confirm_upload_and_preserves_tab_order(tmp_path):
    from textual.widgets import Button

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder(raises=BambuError("FTPS upload timed out", exit_code=6))
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-upload")

        assert isinstance(pilot.app.screen, ConfirmModal)
        assert isinstance(modal.focused, Button)
        assert modal.focused.id == "confirm-upload"
        assert app.focused is modal.focused
        assert "FTPS upload timed out" in _text(modal.query_one("#confirm-status", Static))

        # Single Tab advances directly to Cancel.
        await pilot.press("tab")
        await pilot.pause()
        assert modal.focused is not None
        assert modal.focused.id == "confirm-cancel"

        await _press_button(pilot, modal, "#confirm-cancel")


async def test_ams_refusal_restores_focus_to_confirm_print_for_keyboard_recovery(tmp_path):
    from textual.widgets import Button

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)
    detector = _changing_detector(("PETG", 2), ("PLA", 2))

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")

        assert isinstance(pilot.app.screen, ConfirmModal)
        assert job.calls == []
        assert isinstance(modal.focused, Button)
        assert modal.focused.id == "confirm-print"
        assert app.focused is modal.focused

        # Keyboard user can Tab once to Upload only and press Enter to recover.
        await pilot.press("tab")
        await pilot.pause()
        assert modal.focused is not None
        assert modal.focused.id == "confirm-upload"
        await pilot.press("enter")
        await _settle(pilot)

        assert isinstance(pilot.app.screen, PrepareScreen)
        assert len(job.calls) == 1
        assert job.calls[0].confirm is False


async def test_focus_initial_control_skips_inactive_screen_and_disabled_widget(tmp_path):
    from bambu_cli.tui.form_focus import focus_initial_control

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)

        # Disabled target widget is not focused by the deferred callback.
        upload_btn = modal.query_one("#confirm-upload")
        modal.query_one("#confirm-cancel").focus()
        await pilot.pause()
        focus_initial_control(modal, "#confirm-upload")
        upload_btn.disabled = True
        await pilot.pause()
        assert modal.focused is not None
        assert modal.focused.id == "confirm-cancel"
        upload_btn.disabled = False

        # Inactive screen (covered by ConfirmModal) does not steal focus.
        focus_initial_control(screen, "#source-input")
        await pilot.pause()
        assert app.screen is modal
        assert app.focused is modal.focused
        assert modal.focused.id == "confirm-cancel"

        await _press_button(pilot, modal, "#confirm-cancel")


# ---------------------------------------------------------------------------
# Unified filament source selector in ConfirmModal
# ---------------------------------------------------------------------------


async def test_confirm_modal_prints_selected_non_active_tray_and_refuses_on_removal(tmp_path):
    from textual.widgets import Input, RadioButton

    from bambu_cli.interactive.core import AmsTrayOption

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    trays_ok = [
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=True),
        AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", color="0000FF", remain=60, active=False),
    ]
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    async def _prepare_slot1(pilot):
        await pilot.press("ctrl+n")
        await _settle(pilot)
        screen = pilot.app.screen
        assert isinstance(screen, PrepareScreen)
        screen.query_one("#feed-slot-1", RadioButton).value = True
        await pilot.pause()
        screen.query_one("#source-input", Input).value = stl
        screen.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        return screen

    # 1. Non-active A2 (PETG) passes verification and maps to slot 1.
    app = PlateApp(_args(), _deps(steps, ams_detector=lambda _args: trays_ok))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_slot1(pilot)
        modal = await _open_modal(pilot, screen)
        assert "AMS A2 (PETG)" in _text(modal.query_one("#confirm-summary", Static))
        await _press_button(pilot, modal, "#confirm-print")

    assert len(job.calls) == 1
    assert job.calls[0].use_ams is True
    assert job.calls[0].ams_mapping == "1"

    # 2. If A2 is emptied before confirm, print is refused and sliced file stays intact.
    job2 = Recorder()
    steps2 = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job2)
    reads = {"n": 0}

    def emptied_detector(_args):
        reads["n"] += 1
        return trays_ok if reads["n"] == 1 else [trays_ok[0]]

    app2 = PlateApp(_args(), _deps(steps2, ams_detector=emptied_detector))
    async with app2.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_slot1(pilot)
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")
        status = _text(modal.query_one("#confirm-status", Static))
        assert isinstance(pilot.app.screen, ConfirmModal)
        await _press_button(pilot, modal, "#confirm-cancel")

    assert job2.calls == []
    assert "PETG in AMS A2 is no longer loaded" in status


async def test_confirm_modal_tab_traversal_cycles_buttons_only(tmp_path):
    """Tab on ConfirmModal cycles strictly through the three action buttons, never #confirm-body."""
    from bambu_cli.tui.form_focus import FormScroll

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        modal = await _open_modal(pilot, screen)

        body = modal.query_one("#confirm-body", FormScroll)
        assert body.can_focus is False
        assert modal.focused is not None
        assert modal.focused.id == "confirm-print"

        seen = [modal.focused.id]
        for _ in range(3):
            await pilot.press("tab")
            await pilot.pause()
            assert modal.focused is not None
            assert modal.focused is not body
            seen.append(modal.focused.id)

        assert seen == ["confirm-print", "confirm-upload", "confirm-cancel", "confirm-print"]


@pytest.mark.parametrize("button_id", ["#confirm-cancel", "#confirm-upload"])
async def test_confirm_modal_close_restores_focus_to_prepare_button(tmp_path, button_id):
    """Cancelling or uploading from ConfirmModal disables #print-button and focuses #prepare-button."""
    from textual.widgets import Button

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        print_btn = screen.query_one("#print-button", Button)
        prepare_btn = screen.query_one("#prepare-button", Button)

        # Open ConfirmModal from #print-button via keyboard, matching real user traversal.
        print_btn.focus()
        await pilot.pause()
        assert app.focused is print_btn
        await pilot.press("enter")
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ConfirmModal)

        await _press_button(pilot, modal, button_id)
        assert app.screen is screen
        assert print_btn.disabled is True
        assert app.focused is prepare_btn


async def test_confirm_modal_ams_mismatch_back_refreshes_prepare_and_allows_reprepare_print(tmp_path):
    """After a spool swap fails confirmation, going back refreshes PrepareScreen so re-prepare and print succeed."""
    from textual.widgets import Button, RadioButton

    from bambu_cli.interactive.core import AmsTrayOption

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    initial_trays = [
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=True),
    ]
    swapped_trays = [
        AmsTrayOption(slot=0, label="A1", material_type="PETG", preset="PETG", color="0000FF", remain=95, active=True),
    ]
    state = {"swapped": False, "reads": 0}

    def detector(_args):
        state["reads"] += 1
        return swapped_trays if state["swapped"] else initial_trays

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        assert screen.selected_ams_slot() == 0
        assert screen.selected_material() == "PLA"
        assert state["reads"] == 1

        # Swap spool in A1 from PLA to PETG before confirming.
        state["swapped"] = True
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")
        assert isinstance(pilot.app.screen, ConfirmModal)
        assert "now PETG in AMS A1" in _text(modal.query_one("#confirm-status", Static))
        assert job.calls == []

        # Go back to PrepareScreen -> automatically refreshes AMS, invalidates stale result, updates A1 to PETG.
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(pilot.app.screen, PrepareScreen)
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert "PETG" in str(screen.query_one("#feed-slot-0", RadioButton).label)
        assert "(detected in AMS)" in str(screen.query_one("#material-petg", RadioButton).label)
        assert "(detected in AMS)" not in str(screen.query_one("#material-pla", RadioButton).label)
        assert screen.selected_ams_slot() == 0
        assert screen.selected_material() == "PETG"

        # Re-prepare and start print with fresh PETG metadata.
        screen.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        assert screen.result is not None
        assert screen.result.state.selected_ams_slot == 0
        assert screen.result.state.selected_ams_material == "PETG"

        modal2 = await _open_modal(pilot, screen)
        await _press_button(pilot, modal2, "#confirm-print")

    assert len(job.calls) == 1
    assert job.calls[0].confirm is True
    assert job.calls[0].use_ams is True
    assert job.calls[0].ams_mapping == "0"


async def test_dual_nozzle_confirm_modal_focuses_upload_and_disables_print(tmp_path):
    from textual.widgets import Button, Static

    from bambu_cli.errors import BambuError

    _install_ready_settings(tmp_path, printer_model="H2D")
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    attempts = {"n": 0}
    job = Recorder()

    def flaky_job(ns):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise BambuError("FTPS timeout")
        return job(ns)

    steps = GoSteps(download=Recorder(), slice=Recorder(), job=flaky_job)
    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, presliced)
        modal = await _open_modal(pilot, screen)

        print_btn = modal.query_one("#confirm-print", Button)
        upload_btn = modal.query_one("#confirm-upload", Button)
        notice = modal.query_one("#confirm-notice", Static)

        assert print_btn.disabled is True
        assert upload_btn.variant == "primary"
        assert modal.focused is upload_btn
        assert "H2D" in _text(notice)
        assert "printer's screen" in _text(notice)

        # Failed upload keeps #confirm-print disabled while re-enabling #confirm-upload.
        await _press_button(pilot, modal, "#confirm-upload")
        assert app.screen is modal
        assert print_btn.disabled is True
        assert upload_btn.disabled is False
        assert "FTPS timeout" in _text(modal.query_one("#confirm-status", Static))

        # Second attempt succeeds with confirm=False and upload-only message.
        await _press_button(pilot, modal, "#confirm-upload")
        assert app.screen is screen
        assert len(job.calls) == 1
        assert job.calls[0].confirm is False
        status = _text(screen.query_one("#prepare-status", Static))
        assert "printer's screen" in status
        assert "plate print" not in status


async def test_confirm_modal_ams_mismatch_then_upload_only_dismisses_with_ams_mismatch_and_refreshes_prepare(
    tmp_path, monkeypatch
):
    """After Start print fails with AMS mismatch, falling back to Upload only passes ams_mismatch=True."""
    from textual.widgets import RadioButton

    from bambu_cli.interactive.core import AmsTrayOption
    from bambu_cli.tui.screens.confirm import UPLOADED

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job)

    initial_trays = [
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=True),
    ]
    swapped_trays = [
        AmsTrayOption(slot=0, label="A1", material_type="PETG", preset="PETG", color="0000FF", remain=95, active=True),
    ]
    state = {"swapped": False, "reads": 0}

    def detector(_args):
        state["reads"] += 1
        return swapped_trays if state["swapped"] else initial_trays

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, stl)
        assert state["reads"] == 1
        assert screen.selected_material() == "PLA"

        outcomes = []
        orig_closed = screen._confirm_closed

        def _capture_closed(outcome):
            outcomes.append(outcome)
            return orig_closed(outcome)

        monkeypatch.setattr(screen, "_confirm_closed", _capture_closed)

        state["swapped"] = True
        modal = await _open_modal(pilot, screen)
        await _press_button(pilot, modal, "#confirm-print")
        assert isinstance(pilot.app.screen, ConfirmModal)
        assert modal._ams_mismatch is True
        assert "now PETG in AMS A1" in _text(modal.query_one("#confirm-status", Static))
        assert job.calls == []

        await _press_button(pilot, modal, "#confirm-upload")
        assert isinstance(pilot.app.screen, PrepareScreen)
        assert len(outcomes) == 1
        assert outcomes[0].kind == UPLOADED
        assert outcomes[0].ams_mismatch is True
        assert len(job.calls) == 1
        assert job.calls[0].confirm is False
        assert state["reads"] == 3
        assert "PETG" in str(screen.query_one("#feed-slot-0", RadioButton).label)
        assert "(detected in AMS)" in str(screen.query_one("#material-petg", RadioButton).label)
        assert screen.selected_material() == "PETG"


@pytest.mark.parametrize(
    ("printer_name", "printer_ip", "sim", "expected_title"),
    [
        ("office-x1", "0.0.0.0", True, "Send this to office-x1 (simulated)?"),
        (None, "0.0.0.0", True, "Send this to the simulated printer?"),
        ("office-x1", "0.0.0.0", False, "Send this to office-x1?"),
        (None, "0.0.0.0", False, "Send this to the printer?"),
    ],
)
async def test_confirm_modal_title_variants(tmp_path, printer_name, printer_ip, sim, expected_title):
    from bambu_cli.context import RuntimeContext, Settings
    from bambu_cli.interactive.core import WizardState

    prev_ctx = _context.get_current()
    try:
        _context.set_current(
            RuntimeContext(
                settings=Settings(printer_ip=printer_ip, serial="SN001"),
                printer_name=printer_name,
                simulation=sim,
            )
        )
        stl = _make_stl(tmp_path)
        steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=Recorder())
        app = PlateApp(_args(), _deps(steps))
        async with app.run_test() as pilot:
            await _settle(pilot)
            modal = ConfirmModal(_args(), _deps(steps), WizardState(source=stl, printable_path=stl))
            app.push_screen(modal)
            await _settle(pilot)
            assert _text(modal.query_one("#confirm-title", Static)) == expected_title
    finally:
        _context.set_current(prev_ctx)


async def test_confirm_modal_reports_job_progress_and_ignores_escape_while_running(tmp_path):
    import threading

    from textual.widgets import Button

    from bambu_cli.tui.widgets.busy import BusyStatus

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    started = threading.Event()
    proceed = threading.Event()

    def job_with_progress(ns, control=None):
        assert control is not None
        control.report("Uploading", 45)
        started.set()
        proceed.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir(tmp_path), job=job_with_progress)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _prepare_to_preview(pilot, stl)
            modal = await _open_modal(pilot, screen)

            modal.query_one("#confirm-print", Button).press()
            while not started.is_set():
                await pilot.pause()
            await pilot.pause()

            busy = modal.query_one("#confirm-busy", BusyStatus)
            assert "45%" in _text(busy.query_one(".busy-label", Static))

            # Escape and cancel must be ignored while the job worker is running.
            await pilot.press("escape")
            modal.action_cancel()
            await pilot.pause()
            assert app.screen is modal
            assert modal.busy_with_job is True

            proceed.set()
            await _settle(pilot)
            assert isinstance(app.screen, MonitorScreen)
    finally:
        proceed.set()


async def test_confirm_modal_guards_and_worker_edge_states(tmp_path):
    from types import SimpleNamespace

    from textual.app import App
    from textual.widgets import Button
    from textual.worker import WorkerState

    from bambu_cli.interactive.core import WizardState
    from bambu_cli.tui.screens.confirm import ConfirmOutcome

    _install_ready_settings(tmp_path, printer_model="H2D")
    presliced = _sliced_3mf(tmp_path, name="h2d.gcode.3mf")
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=Recorder(), job=job)
    app = PlateApp(_args(), _deps(steps))

    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _prepare_to_preview(pilot, presliced)
        modal = await _open_modal(pilot, screen)

        # Defense-in-depth: even if #confirm-print receives Button.Pressed on H2D, it refuses to run.
        print_btn = modal.query_one("#confirm-print", Button)
        modal.on_button_pressed(Button.Pressed(print_btn))
        modal.on_button_pressed(Button.Pressed(Button("Other", id="unrelated")))
        await pilot.pause()
        assert job.calls == []
        assert modal.busy_with_job is False

        # Non-"job" worker events are ignored; ERROR and CANCELLED states reset busy state cleanly.
        modal.on_worker_state_changed(SimpleNamespace(worker=SimpleNamespace(group="other"), state=WorkerState.SUCCESS))
        modal._job_running = True
        modal.on_worker_state_changed(SimpleNamespace(worker=SimpleNamespace(group="job"), state=WorkerState.CANCELLED))
        assert modal.busy_with_job is False
        assert app.job_in_flight is False

        modal._job_running = True
        modal._job_confirm = False
        modal.on_worker_state_changed(
            SimpleNamespace(
                worker=SimpleNamespace(group="job", error=RuntimeError("worker crashed")),
                state=WorkerState.ERROR,
            )
        )
        assert modal.busy_with_job is False
        assert "worker crashed" in _text(modal.query_one("#confirm-status", Static))

        # 2-tuple and non-tuple worker results fall back cleanly and dismiss on success.
        outcomes: list[ConfirmOutcome] = []
        modal._owns = False
        modal.dismiss = outcomes.append  # type: ignore[method-assign]
        modal._job_running = True
        modal.on_worker_state_changed(
            SimpleNamespace(
                worker=SimpleNamespace(group="job", result=(False, "retryable")),
                state=WorkerState.SUCCESS,
            )
        )
        assert "retryable" in _text(modal.query_one("#confirm-status", Static))

        modal._job_running = True
        modal._job_confirm = False
        modal.on_worker_state_changed(
            SimpleNamespace(
                worker=SimpleNamespace(group="job", result="ok"),
                state=WorkerState.SUCCESS,
            )
        )
        assert len(outcomes) == 1
        assert outcomes[0].kind == "uploaded"

        # Progress updates arriving when idle/unmounted or when app is unavailable do not raise.
        modal._apply_job_progress("Uploading", 50, None)

    # Progress callback after app teardown swallows RuntimeError.
    modal._on_job_progress("Uploading", 90, None)

    # Modal hosted in an App without set_job_in_flight skips setter cleanly.
    class BareHost(App):
        pass

    bare = BareHost()
    async with bare.run_test() as pilot:
        bare_modal = ConfirmModal(_args(), _deps(steps), WizardState(source=str(presliced)))
        bare.push_screen(bare_modal)
        await pilot.pause()
        bare_modal._set_app_job_in_flight(True)
        bare_modal._apply_job_progress("Uploading", 10, None)
