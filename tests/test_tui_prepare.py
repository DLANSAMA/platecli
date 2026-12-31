"""Textual pilot tests for the prepare flow (source → presets → slice → preview).

Driven headlessly via ``PlateApp(...).run_test()`` with an injected ``TuiDeps``:
the pipeline is the real ``PipelineService`` running the real shared
``interactive.core`` pipeline, but its ``GoSteps`` collaborators are fakes — no
network, no slicer, no MQTT. Preflight passes because a fake OrcaSlicer
executable and profiles directory are installed in the test context.
"""

from __future__ import annotations

import argparse
import os
import zipfile

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Input, RadioButton, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.prepare import PreflightErrorScreen, PrepareScreen  # noqa: E402
from bambu_cli.tui.services import StatusSnapshot  # noqa: E402
from tests.tui_text import widget_text  # noqa: E402

_IDLE = StatusSnapshot(ok=True, raw={"gcode_state": "IDLE", "mc_percent": 0}, ams={"units": []})


class FakeStatusProvider:
    def fetch(self, args):
        return _IDLE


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


def _sliced_3mf(tmp_path, name="cube.gcode.3mf"):
    p = tmp_path / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config>'
            '<metadata key="prediction" value="6120"/>'
            '<metadata key="weight" value="13.05"/>'
            "</config>",
        )
    return str(p)


def _deps(steps=None, ams_detector=None):
    return TuiDeps(
        status_provider=FakeStatusProvider(),
        steps=steps if steps is not None else GoSteps(),
        ams_detector=ams_detector if ams_detector is not None else (lambda args: None),
    )


async def _settle(pilot):
    """Let queued messages AND thread workers finish before asserting."""
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


async def _open_prepare(pilot):
    await pilot.press("ctrl+n")
    await _settle(pilot)
    screen = pilot.app.screen
    assert isinstance(screen, PrepareScreen)
    return screen


async def _submit_source(pilot, screen, source):
    screen.query_one("#source-input", Input).value = source
    screen.query_one("#source-input", Input).focus()
    await pilot.press("enter")
    await _settle(pilot)


def _text(widget) -> str:
    return widget_text(widget)


# ---------------------------------------------------------------------------


async def test_n_opens_prepare_screen(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await _open_prepare(pilot)
        # Pressing 'ctrl+n' again does not stack a second prepare screen.
        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert sum(isinstance(s, PrepareScreen) for s in app.screen_stack) == 1


async def test_invalid_source_shows_inline_error(tmp_path):
    _install_ready_settings(tmp_path)
    slicer = Recorder()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, str(tmp_path / "does-not-exist.stl"))
        error = _text(screen.query_one("#source-error", Static))
        assert "File not found" in error
        # Nothing was prepared: the pipeline never ran.
        assert slicer.calls == []
        assert screen.result is None
        # Typing again clears the error.
        screen.query_one("#source-input", Input).value = "x"
        await pilot.pause()
        assert _text(screen.query_one("#source-error", Static)) == ""


async def test_valid_local_stl_reaches_preview(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(), slice=slicer)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        preview = _text(screen.query_one("#preview", Static))
        assert screen.result is not None
        workdir = screen.result.state.workdir

    assert "cube.stl" in preview
    assert "P1S" in preview or "0.4mm nozzle" in preview
    assert "PLA" in preview  # the default material was applied to the slice
    assert "Estimate" in preview
    # The slicer ran once, inside the temp workdir the screen owns.
    assert len(slicer.calls) == 1
    assert slicer.calls[0].output == workdir
    # Leaving the screen took the temp workdir with it.
    assert not os.path.exists(workdir)


async def test_presliced_3mf_shows_material_not_applied_caveat(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder()
    steps = GoSteps(download=Recorder(), slice=slicer)

    app = PlateApp(_args(), _deps(steps, ams_detector=lambda args: "PETG"))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, presliced)
        preview = _text(screen.query_one("#preview", Static))

    assert "pre-sliced — material settings not applied" in preview
    # It must NOT claim the chosen material was applied to a file we did not
    # slice. Assert on the material NAME, not on a padded "Material   PETG":
    # that spelling was coupled to the old f-string layout and went vacuous the
    # moment the preview became a Rich grid. The name cannot appear in any other
    # row here (model, printer, estimate), so its absence is the whole guard.
    assert "PETG" not in preview
    assert slicer.calls == []


async def test_editing_source_after_presliced_3mf_unlocks_settings_and_orient(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, presliced)
        assert screen.result is not None
        assert screen.query_one("#settings-button", Button).disabled is True
        assert screen.query_one("#orient-button", Button).disabled is True
        assert screen.settings_lock_reason() is not None

        screen.query_one("#source-input", Input).value = stl
        await pilot.pause()

        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert screen.query_one("#settings-button", Button).disabled is False
        assert screen.query_one("#orient-button", Button).disabled is False
        assert _text(screen.query_one("#settings-summary", Static)) == ""
        assert _text(screen.query_one("#orient-summary", Static)) == ""
        assert _text(screen.query_one("#preview", Static)) == ""
        assert screen.settings_lock_reason() is None


async def test_failed_prepare_after_presliced_3mf_unlocks_settings_and_orient(tmp_path):
    _install_ready_settings(tmp_path)
    model = _sliced_3mf(tmp_path, name="ready.3mf")
    steps = GoSteps(
        download=Recorder(),
        slice=Recorder(raises=BambuError("slicer exploded", exit_code=4)),
    )

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, model)
        assert screen.result is not None
        assert screen.query_one("#settings-button", Button).disabled is True
        assert screen.query_one("#orient-button", Button).disabled is True
        assert "pre-sliced" in _text(screen.query_one("#settings-summary", Static)).lower()
        assert "pre-sliced" in _text(screen.query_one("#orient-summary", Static)).lower()

        # Replace with an un-sliced 3MF without changing #source-input so the
        # next prepare enters the slicer and fails while controls are locked.
        with zipfile.ZipFile(model, "w") as zf:
            zf.writestr("3D/3dmodel.model", "<model/>")
        await _submit_source(pilot, screen, model)

        assert screen.result is None
        assert "slicer exploded" in _text(screen.query_one("#prepare-status", Static))
        assert screen.query_one("#settings-button", Button).disabled is False
        assert screen.query_one("#orient-button", Button).disabled is False
        assert _text(screen.query_one("#settings-summary", Static)) == ""
        assert _text(screen.query_one("#orient-summary", Static)) == ""
        assert screen.settings_lock_reason() is None


async def test_ams_detected_material_is_preselected(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps(ams_detector=lambda args: "PETG"))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.selected_material() == "PETG"
        petg = screen.query_one("#material-petg", RadioButton)
        pla = screen.query_one("#material-pla", RadioButton)
        assert "(detected in AMS)" in str(petg.label)
        assert "(detected in AMS)" not in str(pla.label)
        assert petg.value is True
        assert pla.value is False


async def test_no_ams_detection_keeps_pla_default(tmp_path):
    _install_ready_settings(tmp_path)
    # A detector that fails entirely (the real one returns None on any error).
    app = PlateApp(_args(), _deps(ams_detector=lambda args: None))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.selected_material() == "PLA"
        assert screen.selected_quality() == "standard"
        assert screen.selected_supports() is False
        for name in ("pla", "petg", "abs", "tpu"):
            assert "(detected in AMS)" not in str(screen.query_one(f"#material-{name}", RadioButton).label)


async def test_pipeline_failure_renders_inline_and_app_survives(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(raises=BambuError("slicer exploded", exit_code=4)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        status = _text(screen.query_one("#prepare-status", Static))
        assert "slicer exploded" in status
        assert screen.result is None
        assert app.is_running is True


async def test_supports_checkbox_and_quality_reach_the_slicer(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(), slice=slicer)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#supports-check").value = True
        screen.query_one("#quality-draft", RadioButton).value = True
        await pilot.pause()
        assert screen.selected_quality() == "draft"
        await _submit_source(pilot, screen, stl)

    assert len(slicer.calls) == 1
    assert slicer.calls[0].supports is True
    assert slicer.calls[0].quality == "draft"


async def test_missing_slicer_opens_prepare_with_notice_and_allows_presliced(tmp_path):
    settings = _install_ready_settings(tmp_path)
    import shutil

    shutil.rmtree(os.path.join(settings.profiles_dir, "process"))
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    stl = _make_stl(tmp_path)
    slicer = Recorder()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        notice = screen.query_one("#slicer-notice", Static)
        assert notice.has_class("shown")
        assert "OrcaSlicer" in _text(notice)
        assert "pre-sliced" in _text(notice).lower()

        # Pre-sliced .gcode.3mf prepares and enables Start print without OrcaSlicer.
        await _submit_source(pilot, screen, presliced)
        assert screen.result is not None and screen.result.ok is True
        assert screen.query_one("#print-button", Button).disabled is False
        assert slicer.calls == []

        # Local .stl renders the slicer_preflight_problem error inline instead of slicing.
        await _submit_source(pilot, screen, stl)
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        status = _text(screen.query_one("#prepare-status", Static))
        assert "profiles" in status.lower()
        assert slicer.calls == []


async def test_missing_orca_binary_shows_install_hint_inline_for_stl(tmp_path, monkeypatch):
    monkeypatch.setattr("bambu_cli.config.detect_orca_slicer", lambda: None)
    _install_ready_settings(tmp_path, orca_slicer="/no/such/orca")
    stl = _make_stl(tmp_path)
    slicer = Recorder()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.query_one("#slicer-notice", Static).has_class("shown")
        await _submit_source(pilot, screen, stl)
        status = _text(screen.query_one("#prepare-status", Static))
        assert "OrcaSlicer" in status
        assert "plate setup" in status
        assert slicer.calls == []


async def test_missing_orca_binary_omits_install_hint_when_detected_elsewhere(tmp_path, monkeypatch):
    monkeypatch.setattr("bambu_cli.config.detect_orca_slicer", lambda: "/opt/OrcaSlicer.AppImage")
    _install_ready_settings(tmp_path, orca_slicer="/no/such/orca")
    stl = _make_stl(tmp_path)
    slicer = Recorder()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.query_one("#slicer-notice", Static).has_class("shown")
        await _submit_source(pilot, screen, stl)
        status = _text(screen.query_one("#prepare-status", Static))
        assert "OrcaSlicer not found at /no/such/orca" in status
        assert "plate setup" not in status
        assert slicer.calls == []


async def test_unconfigured_printer_blocks_prepare(tmp_path):
    _install_ready_settings(tmp_path, printer_ip="0.0.0.0")
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        assert "plate setup" in _text(app.screen.query_one("#preflight-problem", Static))
        assert "plate setup" in _text(app.screen.query_one("#preflight-hint", Static))
        # Escape returns to the dashboard rather than trapping the user.
        await pilot.press("escape")
        await _settle(pilot)
        assert not isinstance(app.screen, PreflightErrorScreen)


async def test_escape_returns_to_dashboard_from_prepare(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await _open_prepare(pilot)
        await pilot.press("escape")
        await _settle(pilot)
        assert not isinstance(app.screen, PrepareScreen)


async def test_unexpected_pipeline_error_is_reported_not_raised(tmp_path):
    """A non-BambuError from a collaborator still renders inline (thread worker)."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(raises=OSError("disk on fire")))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert "disk on fire" in _text(screen.query_one("#prepare-status", Static))
        assert screen.result is None
        assert app.is_running is True


async def test_second_prepare_cleans_up_the_first_workdir(tmp_path):
    """Re-preparing must not leak the previous run's temp workdir."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        first_workdir = screen.result.state.workdir
        await _submit_source(pilot, screen, stl)
        second_workdir = screen.result.state.workdir
        assert first_workdir != second_workdir
        assert not os.path.exists(first_workdir)


async def _open_prepare_nowait(pilot):
    """Open the prepare screen WITHOUT waiting for its workers to finish.

    Used by the race tests, where the AMS detector / slicer is deliberately
    still running when we assert.
    """
    await pilot.press("ctrl+n")
    await pilot.pause()
    await pilot.pause()
    screen = pilot.app.screen
    assert isinstance(screen, PrepareScreen)
    return screen


async def _wait_for(condition, pilot, timeout=5.0):
    """Pump the UI until ``condition()`` is true (never sleeps blindly)."""
    import asyncio

    deadline = asyncio.get_event_loop().time() + timeout
    while not condition():
        assert asyncio.get_event_loop().time() < deadline, "condition never became true"
        await pilot.pause()
        await asyncio.sleep(0.02)


async def test_escaping_mid_prepare_does_not_leak_the_workdir(tmp_path):
    """Leaving the screen while the pipeline is still running still cleans up.

    The temp workdir is created by the prepare run, so whoever created it must
    delete it even when the worker finishes after the screen is gone (nothing is
    handed to the caller in that case, and multi-MB downloads live in there).
    """
    import threading

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    gate = threading.Event()
    seen: dict[str, str] = {}

    def slow_slice(ns=None, **kwargs):
        seen["workdir"] = ns.output
        gate.wait(10)
        return sliced

    steps = GoSteps(download=Recorder(), slice=slow_slice)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)
            screen.query_one("#source-input", Input).value = stl
            screen.query_one("#source-input", Input).focus()
            await pilot.press("enter")
            # The slicer is now blocked inside the thread worker, holding the workdir.
            await _wait_for(lambda: "workdir" in seen, pilot)
            assert os.path.isdir(seen["workdir"])
            await pilot.press("escape")  # leave mid-prepare
            await pilot.pause()
            gate.set()  # let the pipeline finish into a screen that is gone
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
    finally:
        gate.set()

    assert not os.path.exists(seen["workdir"]), f"leaked temp workdir {seen['workdir']}"


async def test_manual_material_choice_survives_late_ams_detection(tmp_path):
    """A slow AMS read must never overwrite a choice the user already made.

    The real detector blocks on MQTT for seconds; anything it reports after the
    user has touched the material control would silently slice the wrong
    filament profile.
    """
    import threading

    _install_ready_settings(tmp_path)
    gate = threading.Event()

    def slow_detector(args, on_active_slot=None):
        gate.wait(10)
        on_active_slot(0)
        return "PLA"

    app = PlateApp(_args(), _deps(ams_detector=slow_detector))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _open_prepare_nowait(pilot)
            # The user picks PETG while detection is still in flight.
            screen.query_one("#material-set").focus()
            await pilot.press("down")
            await pilot.press("enter")
            await pilot.pause()
            assert screen.selected_material() == "PETG"
            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()
            # Detection landed late: it may TAG its finding, but must not re-pick.
            assert screen.selected_material() == "PETG"
            assert "(detected in AMS)" in str(screen.query_one("#material-pla", RadioButton).label)
    finally:
        gate.set()


async def test_slicer_preflight_runs_off_event_loop_and_updates_notice(tmp_path, monkeypatch):
    """PrepareScreen mounts and focuses #source-input while slicer preflight runs."""
    import threading

    _install_ready_settings(tmp_path)
    started = threading.Event()
    gate = threading.Event()

    def slow_preflight(_settings):
        started.set()
        gate.wait(10)
        return "OrcaSlicer not found"

    monkeypatch.setattr("bambu_cli.tui.screens.prepare.slicer_preflight_problem", slow_preflight)
    app = PlateApp(_args(), _deps())
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _open_prepare_nowait(pilot)
            await _wait_for(started.is_set, pilot)
            # Screen is already mounted and focused while preflight is blocked.
            assert app.focused is screen.query_one("#source-input", Input)
            notice = screen.query_one("#slicer-notice", Static)
            assert not notice.has_class("shown")

            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            assert notice.has_class("shown")
            assert "OrcaSlicer" in _text(notice)
    finally:
        gate.set()


async def test_escaping_during_slicer_preflight_ignores_late_result(tmp_path, monkeypatch):
    """Leaving PrepareScreen while slicer preflight is in flight discards the late result."""
    import threading

    _install_ready_settings(tmp_path)
    started = threading.Event()
    gate = threading.Event()

    def slow_preflight(_settings):
        started.set()
        gate.wait(10)
        return "OrcaSlicer not found"

    monkeypatch.setattr("bambu_cli.tui.screens.prepare.slicer_preflight_problem", slow_preflight)
    app = PlateApp(_args(), _deps())
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _open_prepare_nowait(pilot)
            notice = screen.query_one("#slicer-notice", Static)
            await _wait_for(started.is_set, pilot)

            await pilot.press("escape")
            await pilot.pause()
            assert not isinstance(app.screen, PrepareScreen)

            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            assert app.is_running is True
            assert not notice.has_class("shown")
    finally:
        gate.set()


def test_message_less_prepare_failure_is_not_diagnosed_as_unreachable(tmp_path):
    """A blank OSError from the slicer is a prepare failure, not a dead printer."""
    from bambu_cli.tui.services import PipelineService

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    service = PipelineService(steps=GoSteps(download=Recorder(), slice=Recorder(raises=OSError())))
    result = service.prepare(_args(), source=stl, material="PLA", quality="standard", supports=False)

    assert result.ok is False
    assert "unreachable" not in (result.error or "").lower()
    assert result.error == "Preparing the model failed (OSError)."
    assert not os.path.exists(result.state.workdir)


# ---------------------------------------------------------------------------
# Layout: the form on the left, what the run produced on the right
#
# Geometry, not text: these assert where the widgets actually land, because a
# containment assertion alone passed happily while the preview sat below the
# fold. Sizes are the two the project supports (see PrepareScreen and
# tests/test_tui_polish.py's 80x24 cases).
# ---------------------------------------------------------------------------

_WIDE = (100, 30)
_NARROW = (80, 24)


def _column_of(screen, selector):
    """Which prepare column owns a widget ('prepare-inputs'/'prepare-output')."""
    for ancestor in screen.query_one(selector).ancestors:
        if ancestor.id in ("prepare-inputs", "prepare-output"):
            return ancestor.id
    return None


async def test_wide_terminal_puts_the_form_beside_the_results(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test(size=_WIDE) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        for selector in (
            "#source-input",
            "#source-error",
            "#material-set",
            "#material-pla",
            "#quality-set",
            "#quality-standard",
            "#supports-check",
            "#prepare-actions",
            "#prepare-button",
            "#settings-button",
            "#settings-summary",
        ):
            assert _column_of(screen, selector) == "prepare-inputs", selector
        for selector in ("#prepare-status", "#preview", "#print-button"):
            assert _column_of(screen, selector) == "prepare-output", selector

        inputs = screen.query_one("#prepare-inputs")
        output = screen.query_one("#prepare-output")
        # Side by side and not overlapping, on the same row.
        assert output.region.x >= inputs.region.right
        assert output.region.y == inputs.region.y
        assert not screen.query_one("#prepare-columns").has_class("narrow")


async def test_wide_terminal_shows_the_estimate_without_scrolling(tmp_path):
    """The point of the restructure: preview + Start print visible with the form."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=_sliced_3mf(tmp_path)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=_WIDE) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)

        assert "Estimate" in _text(screen.query_one("#preview", Static))
        assert screen.query_one("#print-button").disabled is False
        viewport = app.screen.region
        for selector in ("#source-input", "#material-set", "#prepare-button", "#preview", "#print-button"):
            assert viewport.contains_region(screen.query_one(selector).region), selector
        # …and nothing had to scroll to get there.
        assert screen.query_one("#prepare-body").scroll_offset.y == 0


async def test_narrow_terminal_stacks_the_columns(tmp_path):
    """Two 40-column halves cannot hold a material label, so 80x24 stacks."""
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps(ams_detector=lambda args: "ABS"))
    async with app.run_test(size=_NARROW) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        assert screen.query_one("#prepare-columns").has_class("narrow")
        inputs = screen.query_one("#prepare-inputs")
        output = screen.query_one("#prepare-output")
        assert output.region.x == inputs.region.x
        assert output.region.y >= inputs.region.bottom
        # The longest label there is (material + the AMS tag) still fits on one
        # line — the reason the two-column layout has a width floor at all.
        material = screen.query_one("#material-set")
        assert "(detected in AMS)" in str(screen.query_one("#material-abs", RadioButton).label)
        assert material.outer_size.width <= 80
        # compact: one row per material and no border, so the form and its
        # result share an 80x24 screen.
        assert material.outer_size.height == len(("PLA", "PETG", "ABS", "TPU"))


async def test_detected_material_label_survives_the_form_scrollbar(tmp_path):
    """A short terminal must not truncate WHICH material was detected.

    The form is taller than a 14-row terminal, so #prepare-inputs grows a
    vertical scrollbar — and a Textual scrollbar takes real cells rather than
    overlaying. (It was 25 rows before the controls went compact; 14 keeps the
    scrollbar this test needs.) With the column at 60 that left the RadioSet 54 cells against a
    53-cell button, then 52 once the scrollbar appeared, so the label rendered
    as "…(detected in AMS" with the closing paren shaved off. Found by
    recording the TUI and looking at the frames; no assertion had caught it.
    """
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps(ams_detector=lambda args: "PLA"))
    async with app.run_test(size=(122, 14)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        inputs = screen.query_one("#prepare-inputs")
        assert inputs.show_vertical_scrollbar, "test is vacuous without the scrollbar"
        from rich.text import Text

        button = screen.query_one("#material-pla", RadioButton)
        # +4 for the toggle glyph and its padding.
        needed = Text.from_markup(str(button.label)).cell_len + 4
        assert screen.query_one("#material-set").content_size.width >= needed


async def test_narrow_terminal_scrolls_the_finished_run_into_view(tmp_path):
    """Stacked, the results start below the fold; the finished run must come up."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=_sliced_3mf(tmp_path)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=_NARROW) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        button = screen.query_one("#print-button")
        preview = screen.query_one("#preview")
        assert not app.screen.region.contains_region(button.region)  # below the fold

        await _submit_source(pilot, screen, stl)
        await pilot.pause()

        assert "Estimate" in _text(screen.query_one("#preview", Static))
        assert app.screen.region.contains_region(preview.region)
        assert app.screen.region.contains_region(button.region)
        assert preview.outer_size.width <= 80


# ---------------------------------------------------------------------------
# The results column: a titled box that says what will land in it, and a
# label/value grid whose wrapped values stay out of the label column.
# ---------------------------------------------------------------------------


def _render_at(renderable, width):
    """Plain text of a Rich renderable at an exact console width.

    force_terminal=False as well as no_color: the label column is styled bold,
    and bold is not a colour — without it the capture carries SGR codes and the
    column arithmetic below measures escape sequences instead of glyphs.
    """
    from rich.console import Console

    console = Console(width=max(width, 1), no_color=True, force_terminal=False)
    with console.capture() as capture:
        console.print(renderable)
    return capture.get()


def test_summary_grid_wraps_a_value_under_the_value_column():
    """The defect: f"{label:<11}{value}" continued a wrap in the label column.

    "Bambu Lab P1S, 0.4mm nozzle" then rendered as a Printer row followed by a
    line reading "nozzle", which looks like a field name.
    """
    from bambu_cli.tui.widgets.summary import summary_grid

    rows = [("Printer", "Bambu Lab P1S, 0.4mm nozzle"), ("Estimate", "1h 42m, ~13 g")]
    lines = _render_at(summary_grid(rows), 30).splitlines()

    value_column = lines[0].index("Bambu")
    assert value_column > 0
    wrapped = [line for line in lines if line.strip() == "nozzle"]
    assert wrapped, lines  # it did wrap at this width
    for line in wrapped:
        # …to the value column, with the label column left blank.
        assert line.index("nozzle") == value_column, line
        assert line[:value_column].strip() == "", line


def test_summary_grid_renders_a_bracketed_filename_verbatim():
    """A "[" in a filename is not Rich markup: str cells would eat it."""
    from bambu_cli.tui.widgets.summary import summary_grid

    out = _render_at(summary_grid([("Model", "benchy [remix].stl")]), 60)
    assert "benchy [remix].stl" in out

    # And the shape that does not merely render wrong but raises MarkupError.
    closing = _render_at(summary_grid([("Model", "a[/b]c.gcode")]), 60)
    assert "a[/b]c.gcode" in closing


def test_summary_grid_tolerates_no_rows():
    from bambu_cli.tui.widgets.summary import summary_grid

    assert _render_at(summary_grid(None), 40).strip() == ""
    assert _render_at(summary_grid([]), 40).strip() == ""


async def test_results_column_is_a_titled_box_with_a_placeholder(tmp_path):
    """Before any run the column must not read as a half-rendered widget."""
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test(size=_WIDE) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        output = screen.query_one("#prepare-output")
        assert str(output.border_title) == "Result"
        # round, not thick: thick renders as solid slabs top and bottom (0d63378).
        assert output.styles.border_top[0] == "round"

        placeholder = _text(screen.query_one("#prepare-status", Static))
        assert "Nothing prepared yet" in placeholder
        assert "Prepare" in placeholder
        # Never mistakable for a real result: no estimate-shaped claim in it.
        assert "Estimate" not in placeholder
        assert _text(screen.query_one("#preview", Static)) == ""


async def test_placeholder_is_replaced_by_the_real_status(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=_sliced_3mf(tmp_path)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=_WIDE) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)

        status = _text(screen.query_one("#prepare-status", Static))
        assert "Nothing prepared yet" not in status
        assert "Start print" in status


async def test_preview_never_starts_a_line_in_the_label_column(tmp_path):
    """The screen, not just the helper: a wrap must not invent a field name."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=_sliced_3mf(tmp_path)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=_WIDE) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)

        preview = screen.query_one("#preview", Static)
        labels = {str(label) for label, _ in screen.result.rows}
        rendered = widget_text(preview)
        # A wrapped value must stay in the value column (leading spaces), never
        # start a line that looks like a new label. Textual 8 tables do not
        # always wrap at this width; unwrapped rows still start with a label.
        for line in rendered.splitlines():
            if line and not line.startswith(" "):
                assert line.split()[0] in labels, line


async def test_preview_shows_a_bracketed_filename_verbatim(tmp_path):
    """End to end: the preview Static must not markup-parse a filename."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "benchy [remix] v2.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=_sliced_3mf(tmp_path)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=_WIDE) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, str(stl))

        assert "benchy [remix] v2.stl" in _text(screen.query_one("#preview", Static))


async def test_form_groups_are_one_width_that_fills_the_column(tmp_path):
    """One form, not four boxes of unrelated size with a ragged right edge."""
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test(size=(120, 34)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        column = screen.query_one("#prepare-inputs").content_size.width
        widths = {
            selector: screen.query_one(selector).outer_size.width
            for selector in ("#material-set", "#quality-set", "#supports-check", "#prepare-actions")
        }
        assert set(widths.values()) == {column}, widths


async def test_narrow_terminal_scrolls_a_failure_into_view(tmp_path):
    """Stacked, a failure lands below the fold too — and looks like nothing ran.

    80x18, not 80x24: the compact form leaves the status line on screen at 24
    rows, and this test needs it below the fold.
    """
    from bambu_cli.errors import BambuError

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(raises=BambuError("slicer failed: disk on fire", exit_code=4)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=(80, 18)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        status = screen.query_one("#prepare-status", Static)
        assert not app.screen.region.contains_region(status.region)  # below the fold

        await _submit_source(pilot, screen, stl)
        await pilot.pause()

        assert "disk on fire" in _text(status)
        assert app.screen.region.contains_region(status.region)


async def test_prepare_opens_with_focus_on_source_input(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert isinstance(screen.focused, Input)
        assert screen.focused.id == "source-input"


@pytest.mark.parametrize("button_id", ["#prepare-button", "#orient-button"])
async def test_empty_source_marks_invalid_and_focuses_source_input(tmp_path, button_id):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        source_input = screen.query_one("#source-input", Input)
        button = screen.query_one(button_id, Button)
        button.focus()
        button.press()
        await pilot.pause()

        assert source_input.has_class("-invalid")
        assert _text(screen.query_one("#source-error", Static)) != ""
        assert screen.focused is source_input

        # Editing the source clears -invalid and the error message.
        source_input.value = "cube.stl"
        await pilot.pause()
        assert not source_input.has_class("-invalid")
        assert _text(screen.query_one("#source-error", Static)) == ""


# ---------------------------------------------------------------------------
# Unified immediate invalidation + open_confirm safety gate
# ---------------------------------------------------------------------------


def test_state_matches_prepare_inputs_pure():
    from bambu_cli.interactive.core import SliceOverrides, WizardState, state_matches_prepare_inputs
    from bambu_cli.mesh import OrientRequest

    state = WizardState(
        source="cube.stl",
        material="PLA",
        quality="standard",
        supports=False,
        sliced=True,
        overrides=SliceOverrides(fields={"walls": 3}),
        orientation=None,
    )
    assert state_matches_prepare_inputs(
        state,
        source="cube.stl",
        material="PLA",
        quality="standard",
        supports=False,
        overrides=SliceOverrides(fields={"walls": 3}),
        orientation=OrientRequest(mode="auto"),
    )
    # Any single changed input fails the check.
    assert not state_matches_prepare_inputs(
        state,
        source="other.stl",
        material="PLA",
        quality="standard",
        supports=False,
        overrides=SliceOverrides(fields={"walls": 3}),
    )
    assert not state_matches_prepare_inputs(
        state,
        source="cube.stl",
        material="PETG",
        quality="standard",
        supports=False,
        overrides=SliceOverrides(fields={"walls": 3}),
    )
    assert not state_matches_prepare_inputs(
        state,
        source="cube.stl",
        material="PLA",
        quality="fine",
        supports=False,
        overrides=SliceOverrides(fields={"walls": 3}),
    )
    assert not state_matches_prepare_inputs(
        state,
        source="cube.stl",
        material="PLA",
        quality="standard",
        supports=True,
        overrides=SliceOverrides(fields={"walls": 3}),
    )
    assert not state_matches_prepare_inputs(
        state,
        source="cube.stl",
        material="PLA",
        quality="standard",
        supports=False,
        overrides=SliceOverrides(fields={"walls": 4}),
    )
    assert not state_matches_prepare_inputs(
        state,
        source="cube.stl",
        material="PLA",
        quality="standard",
        supports=False,
        overrides=SliceOverrides(fields={"walls": 3}),
        orientation=OrientRequest(mode="face", face=2),
    )

    # Pre-sliced files ignore preset/override/orientation changes, only checking source.
    presliced = WizardState(source="ready.gcode.3mf", material="PLA", quality="standard", supports=False, sliced=False)
    assert state_matches_prepare_inputs(
        presliced,
        source="ready.gcode.3mf",
        material="PETG",
        quality="fine",
        supports=True,
        overrides=SliceOverrides(fields={"walls": 5}),
        orientation=OrientRequest(mode="face", face=1),
    )
    assert not state_matches_prepare_inputs(
        presliced,
        source="other.gcode.3mf",
        material="PLA",
        quality="standard",
        supports=False,
    )

    # Scheme-less URLs normalize the same way validate_source normalizes them.
    url_state = WizardState(source="https://www.example.com/models/123.stl", sliced=True)
    assert state_matches_prepare_inputs(
        url_state,
        source="  www.example.com/models/123.stl  ",
        material="PLA",
        quality="standard",
        supports=False,
    )


@pytest.mark.parametrize(
    "edit_kind",
    ["material", "quality", "supports"],
)
async def test_editing_presets_after_slice_invalidates_preview(tmp_path, edit_kind):
    from textual.widgets import Checkbox

    from bambu_cli.tui.widgets.model_view import ModelView

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert screen.query_one("#print-button", Button).disabled is False
        assert _text(screen.query_one("#preview", Static)) != ""

        if edit_kind == "material":
            screen.query_one("#material-petg", RadioButton).value = True
        elif edit_kind == "quality":
            screen.query_one("#quality-fine", RadioButton).value = True
        elif edit_kind == "supports":
            screen.query_one("#supports-check", Checkbox).value = True
        await pilot.pause()

        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert _text(screen.query_one("#preview", Static)) == ""
        assert not screen.query_one("#pose-view", ModelView).has_class("shown")
        assert _text(screen.query_one("#pose-view", ModelView)) == ""
        assert "prepare again" in _text(screen.query_one("#prepare-status", Static)).lower()


async def test_editing_source_after_slice_invalidates_and_discards_workdir(tmp_path):
    from bambu_cli.tui.widgets.model_view import ModelView

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path, name="cube.stl")
    other = _make_stl(tmp_path, name="benchy.stl")
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        workdir = screen.result.state.workdir
        assert os.path.isdir(workdir)

        screen.query_one("#source-input", Input).value = other
        await pilot.pause()

        assert screen.result is None
        assert not os.path.exists(workdir)
        assert screen.query_one("#print-button", Button).disabled is True
        assert screen.query_one("#settings-button", Button).disabled is False
        assert screen.query_one("#orient-button", Button).disabled is False
        assert _text(screen.query_one("#preview", Static)) == ""
        assert not screen.query_one("#pose-view", ModelView).has_class("shown")
        assert "prepare again" in _text(screen.query_one("#prepare-status", Static)).lower()


async def test_editing_presets_after_presliced_3mf_leaves_result_intact(tmp_path):
    from textual.widgets import Checkbox

    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    steps = GoSteps(download=Recorder(), slice=Recorder())

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, presliced)
        assert screen.result is not None
        assert screen.query_one("#print-button", Button).disabled is False

        screen.query_one("#material-petg", RadioButton).value = True
        screen.query_one("#quality-draft", RadioButton).value = True
        screen.query_one("#supports-check", Checkbox).value = True
        await pilot.pause()

        assert screen.result is not None
        assert screen.query_one("#print-button", Button).disabled is False
        assert "pre-sliced" in _text(screen.query_one("#preview", Static)).lower()


async def test_reslicing_after_material_change_reuses_fetched_remote_model(tmp_path):
    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    downloads: list[str] = []

    def fake_download(ns=None, **kwargs):
        downloads.append(ns.url)
        dest = os.path.join(ns.output, "remote.stl")
        with open(dest, "w", encoding="utf-8") as fh:
            fh.write("solid remote\nendsolid remote\n")
        return dest

    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=fake_download, slice=slicer)
    url = "https://example.com/remote.stl"

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, url)
        assert screen.result is not None
        first_workdir = screen.result.state.workdir
        assert len(downloads) == 1
        assert len(slicer.calls) == 1
        assert screen.result.state.material == "PLA"
        assert "PLA" in (slicer.calls[0].filament or "")

        # Switching material invalidates the preview but keeps the fetched model.
        screen.query_one("#material-petg", RadioButton).value = True
        await pilot.pause()
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert os.path.isdir(first_workdir)

        # Preparing again slices the cached model without downloading again.
        await _submit_source(pilot, screen, url)
        assert screen.result is not None
        assert len(downloads) == 1
        assert len(slicer.calls) == 2
        assert screen.result.state.material == "PETG"
        assert "PETG" in (slicer.calls[1].filament or "")
        assert screen.query_one("#print-button", Button).disabled is False
        final_workdir = screen.result.state.workdir

    assert not os.path.exists(first_workdir)
    assert not os.path.exists(final_workdir)


async def test_open_confirm_blocks_when_live_inputs_differ_from_prepared_state(tmp_path):
    from bambu_cli.tui.screens.confirm import ConfirmModal

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced), job=job)

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert screen.query_one("#print-button", Button).disabled is False

        # Simulate a stale result whose recorded state disagrees with live form inputs
        # (e.g. an edit made while a slice worker was still running).
        screen.result.state.material = "PETG"
        screen.open_confirm()
        await _settle(pilot)

        assert not isinstance(app.screen, ConfirmModal)
        assert isinstance(app.screen, PrepareScreen)
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert _text(screen.query_one("#preview", Static)) == ""
        assert "prepare again" in _text(screen.query_one("#prepare-status", Static)).lower()
        assert job.calls == []


async def test_late_ams_detection_does_not_flip_material_after_prepare(tmp_path):
    import threading

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    gate = threading.Event()

    def slow_detector(args, on_active_slot=None):
        gate.wait(10)
        if on_active_slot is not None:
            on_active_slot(1)
        return "PETG"

    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))
    app = PlateApp(_args(), _deps(steps, ams_detector=slow_detector))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _open_prepare_nowait(pilot)
            # Prepare completes with default PLA before AMS detection returns PETG.
            screen.query_one("#source-input", Input).value = stl
            screen.query_one("#source-input", Input).focus()
            await pilot.press("enter")
            await _wait_for(lambda: screen.result is not None, pilot)
            assert screen.selected_material() == "PLA"
            assert screen.query_one("#print-button", Button).disabled is False

            gate.set()
            await pilot.app.workers.wait_for_complete()
            await pilot.pause()

            # Label is tagged, but selected material stays PLA and result stays valid.
            assert "(detected in AMS)" in str(screen.query_one("#material-petg", RadioButton).label)
            assert screen.selected_material() == "PLA"
            assert screen.result is not None
            assert screen.query_one("#print-button", Button).disabled is False
    finally:
        gate.set()


# ---------------------------------------------------------------------------
# Unified filament source selector in PrepareScreen
# ---------------------------------------------------------------------------


def _sample_ams_trays():
    from bambu_cli.interactive.core import AmsTrayOption

    return [
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=True),
        AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", color="0000FF", remain=60, active=False),
        AmsTrayOption(slot=2, label="A3", material_type="PLA", preset="PLA", color="111111", remain=90, active=False),
    ]


async def test_feed_selector_populates_and_syncs_material_on_tray_pick(tmp_path):
    from textual.widgets import RadioSet

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))
    trays = _sample_ams_trays()

    app = PlateApp(_args(), _deps(steps, ams_detector=lambda _args: trays))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        feed_set = screen.query_one("#feed-set", RadioSet)
        assert feed_set.has_class("shown")
        assert screen.selected_ams_slot() == 0
        assert screen.selected_material() == "PLA"

        # Switch to non-active A2 (PETG) -> Material syncs to PETG automatically.
        screen.query_one("#feed-slot-1", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_ams_slot() == 1
        assert screen.selected_material() == "PETG"

        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert screen.result.state.selected_ams_slot == 1
        assert screen.result.state.selected_ams_material == "PETG"
        assert "AMS A2 (PETG)" in _text(screen.query_one("#preview", Static))


async def test_feed_selector_post_slice_same_material_updates_feed_without_reslice(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slicer = Recorder(return_value=sliced)
    steps = GoSteps(download=Recorder(), slice=slicer)
    trays = _sample_ams_trays()

    app = PlateApp(_args(), _deps(steps, ams_detector=lambda _args: trays))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert "AMS A1 (PLA)" in _text(screen.query_one("#preview", Static))

        # Switch to A3 (PLA, same material): Feed row updates in place, slice stays valid.
        screen.query_one("#feed-slot-2", RadioButton).value = True
        await _settle(pilot)
        assert screen.result is not None
        assert screen.result.state.selected_ams_slot == 2
        assert screen.query_one("#print-button", Button).disabled is False
        assert "AMS A3 (PLA)" in _text(screen.query_one("#preview", Static))
        assert len(slicer.calls) == 1

        # Switch to A2 (PETG, different material): prepared preview is invalidated.
        screen.query_one("#feed-slot-1", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_material() == "PETG"
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True


async def test_feed_selector_external_spool_overrides_matching_ams_tray_and_fits_80x24(tmp_path):
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))
    trays = _sample_ams_trays()

    app = PlateApp(_args(), _deps(steps, ams_detector=lambda _args: trays))
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.query_one("#prepare-columns").has_class("narrow")

        # Explicitly pick External spool while keeping PLA.
        screen.query_one("#feed-external", RadioButton).value = True
        await pilot.pause()
        assert screen.selected_ams_slot() is None
        assert screen.selected_material() == "PLA"

        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert screen.result.state.selected_external_spool is True
        assert "External spool" in _text(screen.query_one("#preview", Static))


async def test_material_change_matches_loaded_ams_tray_and_falls_back_to_external(tmp_path):
    """Switching Material selects a matching AMS tray and only falls back to External spool when unmatched."""
    _install_ready_settings(tmp_path)
    trays = _sample_ams_trays()
    app = PlateApp(_args(), _deps(ams_detector=lambda _args: trays))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.selected_ams_slot() == 0
        assert screen.selected_material() == "PLA"

        # Select PETG -> matches loaded tray A2 (#feed-slot-1).
        screen.query_one("#material-petg", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_material() == "PETG"
        assert screen.selected_ams_slot() == 1

        # Select ABS (not in AMS) -> falls back to External spool.
        screen.query_one("#material-abs", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_material() == "ABS"
        assert screen.selected_ams_slot() is None

        # Select PLA again -> switches back to active PLA tray A1 (#feed-slot-0).
        screen.query_one("#material-pla", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_material() == "PLA"
        assert screen.selected_ams_slot() == 0


async def test_explicit_external_spool_pin_survives_material_change(tmp_path):
    """Once the user explicitly selects External spool, changing Material keeps External spool active."""
    _install_ready_settings(tmp_path)
    trays = _sample_ams_trays()
    app = PlateApp(_args(), _deps(ams_detector=lambda _args: trays))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.selected_ams_slot() == 0

        screen.query_one("#feed-external", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_ams_slot() is None

        # Switching to PETG (even though A2 holds PETG) must keep External spool pinned.
        screen.query_one("#material-petg", RadioButton).value = True
        await _settle(pilot)
        assert screen.selected_material() == "PETG"
        assert screen.selected_ams_slot() is None


async def test_idle_ams_tray_now_255_defaults_to_matching_ams_tray_and_tag(tmp_path):
    """When AMS is idle (tray_now=255), PrepareScreen selects the matching tray and tags its material."""
    from bambu_cli.interactive.core import AmsTrayOption

    _install_ready_settings(tmp_path)
    idle_trays = [
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FFFFFF", remain=80, active=False),
        AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", color="0000FF", remain=60, active=False),
    ]

    def idle_detector(_args, on_active_slot=None):
        if hasattr(on_active_slot, "see_trays"):
            on_active_slot.see_trays(idle_trays)
        return "PLA"

    app = PlateApp(_args(), _deps(ams_detector=idle_detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.selected_ams_slot() == 0
        assert screen.selected_material() == "PLA"
        assert "(detected in AMS)" in str(screen.query_one("#material-pla", RadioButton).label)


async def test_prepare_ctrl_r_and_app_refresh_update_ams_tags_and_invalidate_stale_result(tmp_path):
    """ctrl+r and PlateApp.action_refresh() re-query AMS, clear stale tags, and invalidate changed trays."""
    from bambu_cli.interactive.core import AmsTrayOption

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    snapshots = [
        [
            AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=80, active=True),
            AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", remain=60, active=False),
        ],
        [
            AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=75, active=True),
            AmsTrayOption(slot=1, label="A2", material_type="ABS", preset="ABS", remain=90, active=False),
        ],
        [
            AmsTrayOption(slot=0, label="A1", material_type="PETG", preset="PETG", remain=95, active=True),
        ],
    ]
    reads = {"n": 0}

    def detector(_args):
        idx = min(reads["n"], len(snapshots) - 1)
        reads["n"] += 1
        return snapshots[idx]

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert reads["n"] == 1
        assert screen.selected_ams_slot() == 0
        assert "(detected in AMS)" in str(screen.query_one("#material-pla", RadioButton).label)
        assert "(detected in AMS)" not in str(screen.query_one("#material-petg", RadioButton).label)

        # Prepare with A1 (PLA).
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None

        # Refresh via ctrl+r: A1 is still PLA, A2 changed to ABS -> result stays valid, A2 label updates.
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert reads["n"] == 2
        assert screen.result is not None
        assert screen.selected_ams_slot() == 0
        assert "ABS" in str(screen.query_one("#feed-slot-1", RadioButton).label)

        # Refresh via PlateApp.action_refresh(): A1 swapped to PETG -> stale result invalidated & tags updated.
        app.action_refresh()
        await _settle(pilot)
        assert reads["n"] == 3
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert "(detected in AMS)" not in str(screen.query_one("#material-pla", RadioButton).label)
        assert "(detected in AMS)" in str(screen.query_one("#material-petg", RadioButton).label)
        assert "PETG" in str(screen.query_one("#feed-slot-0", RadioButton).label)
        assert screen.selected_ams_slot() == 0
        assert screen.selected_material() == "PETG"


@pytest.mark.parametrize("size", [(100, 30), (80, 24)])
async def test_prepare_screen_tab_traversal_skips_scroll_containers(tmp_path, size):
    """Tab traversal cycles through interactive controls only and never focuses FormScroll containers."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=size) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        expected_disabled = [
            "source-input",
            "material-set",
            "quality-set",
            "supports-check",
            "prepare-button",
            "orient-button",
            "settings-button",
        ]
        scroll_ids = {"prepare-body", "prepare-inputs", "prepare-output"}

        assert screen.focused is not None
        assert screen.focused.id == "source-input"
        seen = [screen.focused.id]
        for _ in range(len(expected_disabled)):
            await pilot.press("tab")
            await pilot.pause()
            assert screen.focused is not None
            assert screen.focused.id not in scroll_ids
            seen.append(screen.focused.id)

        assert seen[:-1] == expected_disabled
        assert seen[-1] == "source-input"

        # After preparing, #print-button is enabled and joins the Tab ring (8 controls total).
        await _submit_source(pilot, screen, stl)
        assert screen.query_one("#print-button", Button).disabled is False
        screen.query_one("#source-input", Input).focus()
        await pilot.pause()

        expected_enabled = [*expected_disabled, "print-button"]
        seen_enabled = [screen.focused.id]
        for _ in range(len(expected_enabled)):
            await pilot.press("tab")
            await pilot.pause()
            assert screen.focused is not None
            assert screen.focused.id not in scroll_ids
            seen_enabled.append(screen.focused.id)

        assert seen_enabled[:-1] == expected_enabled
        assert seen_enabled[-1] == "source-input"


async def test_invalidate_result_restores_focus_when_print_button_had_focus(tmp_path):
    """Disabling a focused #print-button moves focus to #prepare-button (or #source-input)."""
    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)

        print_btn = screen.query_one("#print-button", Button)
        prepare_btn = screen.query_one("#prepare-button", Button)
        source_input = screen.query_one("#source-input", Input)
        print_btn.focus()
        await pilot.pause()
        assert app.focused is print_btn

        screen._invalidate_result("Stale result — prepare again.")
        await pilot.pause()
        assert print_btn.disabled is True
        assert app.focused is prepare_btn

        # If #prepare-button is disabled, fallback moves focus to #source-input.
        await _submit_source(pilot, screen, stl)
        print_btn.focus()
        await pilot.pause()
        prepare_btn.disabled = True
        screen._invalidate_result("Stale result — prepare again.")
        await pilot.pause()
        assert app.focused is source_input


async def test_readonly_screens_keep_vertical_scroll_focusable(tmp_path):
    """Read-only VerticalScroll screens retain can_focus=True for keyboard scrolling."""
    from textual.containers import VerticalScroll

    from bambu_cli.tui.screens.dashboard import DashboardScreen
    from bambu_cli.tui.screens.help import HelpScreen
    from bambu_cli.tui.screens.monitor import MonitorScreen

    _install_ready_settings(tmp_path, printer_ip="0.0.0.0")
    app = PlateApp(_args(), _deps())
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert app.screen.query_one("#dashboard-body", VerticalScroll).can_focus is True

        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        assert app.screen.query_one("#help-body", VerticalScroll).can_focus is True
        await pilot.press("escape")
        await _settle(pilot)

        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        assert app.screen.query_one("#preflight-body", VerticalScroll).can_focus is True
        await pilot.press("escape")
        await _settle(pilot)

        app.push_screen(MonitorScreen(_args(), _deps()))
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        assert app.screen.query_one("#monitor-body", VerticalScroll).can_focus is True
        await pilot.press("escape")
        await _settle(pilot)


async def test_overflowing_prepare_failure_is_keyboard_focusable_and_scrollable(tmp_path):
    """Wide overflowing failure makes #prepare-output focusable after #settings-button with double accent border."""
    from textual.color import Color

    from bambu_cli.tui.form_focus import FormScroll

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    long_error = "\n".join(f"Slicer diagnostic line {i:02d}: extrusion mismatch detail" for i in range(1, 61))
    steps = GoSteps(download=Recorder(), slice=Recorder(raises=BambuError(long_error)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=(110, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        output = screen.query_one("#prepare-output", FormScroll)
        # Idle: no overflow, must not be a Tab stop.
        assert output.max_scroll_y == 0
        assert output.allow_focus() is False

        await _submit_source(pilot, screen, stl)
        assert screen.query_one("#print-button", Button).disabled is True
        assert screen.query_one("#cancel-button", Button).display is False
        assert output.max_scroll_y > 0
        assert output.allow_focus() is True

        # #prepare-output joins the Tab ring immediately after #settings-button.
        expected_ring = [
            "source-input",
            "material-set",
            "quality-set",
            "supports-check",
            "prepare-button",
            "orient-button",
            "settings-button",
            "prepare-output",
        ]
        screen.query_one("#source-input", Input).focus()
        await pilot.pause()
        seen = [screen.focused.id]
        for _ in range(len(expected_ring)):
            await pilot.press("tab")
            await pilot.pause()
            assert screen.focused is not None
            seen.append(screen.focused.id)

        assert seen[:-1] == expected_ring
        assert seen[-1] == "source-input"

        # Shift+Tab back onto #prepare-output and verify visible focus style.
        await pilot.press("shift+tab")
        await pilot.pause()
        assert screen.focused is output
        accent = Color.parse(app.get_css_variables()["accent"])
        assert output.styles.border_top[0] == "double"
        assert output.styles.border_top[1] == accent
        assert output.styles.border_title_color == accent

        # Native VerticalScroll bindings scroll the pane directly.
        assert output.scroll_y == 0
        await pilot.press("pagedown")
        await pilot.pause()
        after_pagedown = output.scroll_y
        assert after_pagedown > 0

        await pilot.press("down")
        await pilot.pause()
        assert output.scroll_y > after_pagedown

        await pilot.press("end")
        await pilot.pause()
        assert output.scroll_y == output.max_scroll_y

        await pilot.press("pageup")
        await pilot.pause()
        assert output.scroll_y < output.max_scroll_y

        await pilot.press("home")
        await pilot.pause()
        assert output.scroll_y == 0


async def test_prepare_output_stays_non_focusable_when_print_enabled_or_narrow(tmp_path):
    """#prepare-output is never focusable when a focusable child exists or in narrow layout."""
    from bambu_cli.tui.form_focus import FormScroll

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps_ok = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    # Enabled #print-button prevents #prepare-output from becoming a duplicate Tab stop,
    # even when the pane overflows vertically.
    app_ok = PlateApp(_args(), _deps(steps_ok))
    async with app_ok.run_test(size=(110, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert screen.query_one("#print-button", Button).disabled is False

        output = screen.query_one("#prepare-output", FormScroll)
        screen.query_one("#prepare-status", Static).update("\n".join(f"Note {i}" for i in range(40)))
        await pilot.pause()
        assert output.max_scroll_y > 0
        assert output.allow_focus() is False
        assert output not in screen.focus_chain

    # Narrow (80x24) layout stacks #prepare-output with height: auto -> never focusable.
    long_error = "\n".join(f"Narrow failure line {i:02d}" for i in range(1, 50))
    steps_err = GoSteps(download=Recorder(), slice=Recorder(raises=BambuError(long_error)))
    app_narrow = PlateApp(_args(), _deps(steps_err))
    async with app_narrow.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)

        output = screen.query_one("#prepare-output", FormScroll)
        assert screen.query_one("#prepare-columns").has_class("narrow") is True
        assert output.max_scroll_y == 0
        assert output.allow_focus() is False
        assert output not in screen.focus_chain


async def test_prepare_output_releases_focus_when_resize_clears_overflow(tmp_path):
    """If a terminal resize clears overflow while #prepare-output is focused, focus moves to a valid control."""
    from bambu_cli.tui.form_focus import FormScroll

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    long_error = "\n".join(f"Overflowing error line {i:02d}" for i in range(1, 35))
    steps = GoSteps(download=Recorder(), slice=Recorder(raises=BambuError(long_error)))

    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=(110, 24)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)

        output = screen.query_one("#prepare-output", FormScroll)
        assert output.max_scroll_y > 0
        output.focus()
        await pilot.pause()
        assert screen.focused is output

        # Narrowing below TWO_COLUMN_MIN_WIDTH sets height: auto and clears overflow.
        await pilot.resize_terminal(80, 24)
        await pilot.pause()
        assert output.max_scroll_y == 0
        assert output.allow_focus() is False
        assert screen.focused is not None
        assert screen.focused is not output
        assert screen.focused.focusable is True

        # Growing back to wide 110x24 restores overflow; growing tall to 110x60 clears it again.
        await pilot.resize_terminal(110, 24)
        await pilot.pause()
        assert output.max_scroll_y > 0
        output.focus()
        await pilot.pause()
        assert screen.focused is output

        await pilot.resize_terminal(110, 60)
        await pilot.pause()
        assert output.max_scroll_y == 0
        assert output.allow_focus() is False
        assert screen.focused is not None
        assert screen.focused is not output
        assert screen.focused.focusable is True


@pytest.mark.parametrize("model", ["H2C", "X2D"])
async def test_dual_nozzle_prepare_opens_in_upload_only_mode(tmp_path, model):
    from textual.widgets import Checkbox, RadioSet

    # Even with valid OrcaSlicer installed, dual-nozzle opens in upload-only mode.
    _install_ready_settings(tmp_path, printer_model=model)
    stl = _make_stl(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    slicer = Recorder()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=slicer)))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        notice = screen.query_one("#slicer-notice", Static)
        assert notice.has_class("shown")
        assert "Upload-only mode" in _text(notice)
        assert model in _text(notice)

        # Slice-only controls are locked upfront.
        assert screen.query_one("#material-set", RadioSet).disabled is True
        assert screen.query_one("#quality-set", RadioSet).disabled is True
        assert screen.query_one("#supports-check", Checkbox).disabled is True
        assert screen.query_one("#orient-button", Button).disabled is True
        assert screen.query_one("#settings-button", Button).disabled is True
        assert screen.settings_lock_reason() is not None
        assert "dual-nozzle" in screen.settings_lock_reason().lower()

        # Print button is labeled "Upload…".
        print_btn = screen.query_one("#print-button", Button)
        assert str(print_btn.label) == "Upload…"
        assert print_btn.disabled is True

        # Pressing orient stays on PrepareScreen with a clear caveat.
        screen.action_orient()
        await pilot.pause()
        assert app.screen is screen
        assert "dual-nozzle" in _text(screen.query_one("#orient-summary", Static)).lower()

        # Local .stl is rejected inline before starting a worker.
        await _submit_source(pilot, screen, stl)
        assert screen.result is None
        assert print_btn.disabled is True
        assert model in _text(screen.query_one("#prepare-status", Static))
        assert slicer.calls == []

        # Pre-sliced .gcode.3mf succeeds, enables "Upload…", and keeps slice controls locked.
        await _submit_source(pilot, screen, presliced)
        assert screen.result is not None and screen.result.ok is True
        assert print_btn.disabled is False
        assert 'Press "Upload…" to confirm.' in _text(screen.query_one("#prepare-status", Static))
        assert screen.query_one("#material-set", RadioSet).disabled is True
        assert screen.query_one("#quality-set", RadioSet).disabled is True
        assert screen.query_one("#supports-check", Checkbox).disabled is True
        assert screen.query_one("#orient-button", Button).disabled is True
        assert screen.query_one("#settings-button", Button).disabled is True


@pytest.mark.parametrize("size", [(103, 24), (103, 22)])
async def test_pose_view_at_103_cols_fits_scrollbar_and_stays_visible(tmp_path, size):
    """At 103x24 and 103x22 with a vertical scrollbar, #pose-view matches its cell width without wrapping."""
    from bambu_cli.mesh.formats import write_stl
    from bambu_cli.slicer import SliceResult
    from bambu_cli.tui.widgets.model_view import ModelView
    from tests.mesh_shapes import box

    _install_ready_settings(tmp_path)
    stl_path = tmp_path / "pose_box.stl"
    write_stl(str(stl_path), box(60, 40, 6))
    sliced = _sliced_3mf(tmp_path)
    turned = {
        "mode": "auto",
        "changed": True,
        "face": 1,
        "rotations": [],
        "turned": "-90° about X",
        "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]],
        "height_mm": 6.0,
        "stable": True,
    }
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=SliceResult(sliced, orientation=turned)))
    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=size) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, str(stl_path))
        await _settle(pilot)

        assert not screen.query_one("#prepare-columns").has_class("narrow")
        pose_view = screen.query_one("#pose-view", ModelView)
        pose_line = screen.query_one("#pose-line", Static)
        output = screen.query_one("#prepare-output")
        assert pose_view.has_class("shown") and pose_view.display is True

        cols, rows = pose_view.cell_size()
        assert cols > 0 and rows > 0
        assert pose_view._rendered_size == (cols, rows)

        lines = pose_view.content.plain.split("\n")
        assert len(lines) == rows
        assert all(cols - 1 <= len(line) <= cols for line in lines[:-1])
        assert len({len(line) for line in lines[:-1]}) == 1
        assert len(lines[-1]) <= cols
        assert pose_view.get_content_height(pose_view.size, pose_view.content_size, cols) == rows

        # Keep #pose-view and #pose-line visible in two-column mode without scrolling above the fold.
        assert pose_view.region.y >= output.content_region.y
        assert pose_view.region.bottom <= output.content_region.bottom
        assert pose_line.region.y >= output.content_region.y
        assert pose_line.region.bottom <= output.content_region.bottom
        assert app.screen.region.contains_region(pose_view.region)
        assert app.screen.region.contains_region(pose_line.region)


def test_pipeline_prepare_cleans_up_uncached_step_dir_on_success_and_failure(tmp_path, monkeypatch):
    from bambu_cli.mesh.formats import write_stl
    from bambu_cli.tui.services import PipelineService
    from tests.mesh_shapes import box

    _install_ready_settings(tmp_path)
    step = tmp_path / "part.step"
    step.write_text("ISO-10303-21;\n", encoding="utf-8")
    sliced = _sliced_3mf(tmp_path)
    created_dirs = []

    def convert_step(_path: str):
        d = tmp_path / f"uncached_step_{len(created_dirs)}"
        d.mkdir()
        created_dirs.append(d)
        out = d / "part.stl"
        write_stl(str(out), box(10, 10, 10))
        return str(out), True

    # Force _ensure_step_stl to take the uncached_dir path (key is None).
    monkeypatch.setattr("bambu_cli.tui.services._file_stat_key", lambda _path: None)

    ok_svc = PipelineService(
        steps=GoSteps(download=Recorder(), slice=Recorder(return_value=sliced)),
        convert_step=convert_step,
    )
    ok_res = ok_svc.prepare(
        _args(),
        source=str(step),
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path / "work_ok"),
    )
    assert ok_res.ok is True
    assert len(created_dirs) == 1
    assert not created_dirs[0].exists()

    fail_svc = PipelineService(
        steps=GoSteps(download=Recorder(), slice=Recorder(raises=BambuError("slice failed", exit_code=4))),
        convert_step=convert_step,
    )
    fail_res = fail_svc.prepare(
        _args(),
        source=str(step),
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path / "work_fail"),
    )
    assert fail_res.ok is False
    assert len(created_dirs) == 2
    assert not created_dirs[1].exists()


async def test_reprepare_failure_keeps_cached_fetched_and_clears_stale_preview(tmp_path):
    from bambu_cli.mesh.formats import write_stl
    from bambu_cli.slicer import SliceResult
    from bambu_cli.tui.widgets.model_view import ModelView
    from tests.mesh_shapes import box

    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    downloads: list[str] = []
    slice_calls = {"n": 0}
    turned = {
        "mode": "auto",
        "changed": True,
        "face": 1,
        "rotations": [],
        "turned": "-90° about X",
        "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]],
        "height_mm": 6.0,
        "stable": True,
    }

    def fake_download(ns=None, **kwargs):
        downloads.append(ns.url)
        dest = os.path.join(ns.output, "remote.stl")
        write_stl(dest, box(20, 20, 10))
        return dest

    def fake_slice(ns=None, **kwargs):
        slice_calls["n"] += 1
        if slice_calls["n"] == 2:
            raise BambuError("Slicer failed on retry", exit_code=4)
        return SliceResult(sliced, orientation=turned)

    steps = GoSteps(download=fake_download, slice=fake_slice)
    url = "https://example.com/remote.stl"
    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, url)
        assert screen.result is not None
        assert len(downloads) == 1
        assert "Estimate" in _text(screen.query_one("#preview", Static))
        assert screen.query_one("#pose-view", ModelView).has_class("shown")

        # Re-prepare directly from existing result: 2nd slice fails, keeping cached model.
        screen.start_prepare()
        await _settle(pilot)
        assert screen.result is None
        assert len(downloads) == 1
        assert "Slicer failed on retry" in _text(screen.query_one("#prepare-status", Static))
        assert _text(screen.query_one("#preview", Static)) == ""
        assert _text(screen.query_one("#pose-line", Static)) == ""
        assert not screen.query_one("#pose-view", ModelView).has_class("shown")
        assert screen.query_one("#print-button", Button).disabled is True
        assert screen._fetched is not None
        assert os.path.isfile(screen._fetched[2])

        # Retrying after failure reuses the cached model without downloading again.
        screen.start_prepare()
        await _settle(pilot)
        assert screen.result is not None and screen.result.ok is True
        assert len(downloads) == 1
        assert slice_calls["n"] == 3


async def test_reprepare_cancel_clears_stale_preview_and_pose(tmp_path):
    import threading

    from bambu_cli.mesh.formats import write_stl
    from bambu_cli.operation import OperationCancelled
    from bambu_cli.slicer import SliceResult
    from bambu_cli.tui.widgets.model_view import ModelView
    from tests.mesh_shapes import box

    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    slice_started = threading.Event()
    slice_gate = threading.Event()
    slice_calls = {"n": 0}
    turned = {
        "mode": "auto",
        "changed": True,
        "face": 1,
        "rotations": [],
        "turned": "-90° about X",
        "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, 1.0], [0.0, -1.0, 0.0]],
        "height_mm": 6.0,
        "stable": True,
    }

    def fake_download(ns=None, **kwargs):
        dest = os.path.join(ns.output, "remote.stl")
        write_stl(dest, box(20, 20, 10))
        return dest

    def fake_slice(ns=None, *, control=None, **kwargs):
        slice_calls["n"] += 1
        if slice_calls["n"] == 1:
            return SliceResult(sliced, orientation=turned)
        slice_started.set()
        slice_gate.wait(5)
        if control is not None and control.is_cancelled:
            raise OperationCancelled("Cancelled.")
        return SliceResult(sliced, orientation=turned)

    app = PlateApp(_args(), _deps(GoSteps(download=fake_download, slice=fake_slice)))
    try:
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)
            await _submit_source(pilot, screen, "https://example.com/remote.stl")
            assert screen.result is not None
            assert "Estimate" in _text(screen.query_one("#preview", Static))
            assert screen.query_one("#pose-view", ModelView).has_class("shown")

            screen.start_prepare()
            await _wait_for(slice_started.is_set, pilot)
            await pilot.pause()
            # Cleared immediately on _begin_prepare, before cancel.
            assert _text(screen.query_one("#preview", Static)) == ""
            assert not screen.query_one("#pose-view", ModelView).has_class("shown")

            await pilot.click("#cancel-button")
            await pilot.pause()
            assert _text(screen.query_one("#prepare-status", Static)) == "Cancelled."
            assert _text(screen.query_one("#preview", Static)) == ""
            assert _text(screen.query_one("#pose-line", Static)) == ""
            assert not screen.query_one("#pose-view", ModelView).has_class("shown")
            assert screen.query_one("#print-button", Button).disabled is True
    finally:
        slice_gate.set()


async def test_reprepare_worker_cancelled_result_preserves_cached_fetched(tmp_path):
    from bambu_cli.mesh.formats import write_stl
    from bambu_cli.operation import OperationCancelled
    from tests.mesh_shapes import box

    _install_ready_settings(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    downloads: list[str] = []
    slice_calls = {"n": 0}

    def fake_download(ns=None, **kwargs):
        downloads.append(ns.url)
        dest = os.path.join(ns.output, "remote.stl")
        write_stl(dest, box(20, 20, 10))
        return dest

    def fake_slice(ns=None, **kwargs):
        slice_calls["n"] += 1
        if slice_calls["n"] == 2:
            raise OperationCancelled("Cancelled.")
        return sliced

    app = PlateApp(_args(), _deps(GoSteps(download=fake_download, slice=fake_slice)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, "https://example.com/remote.stl")
        assert screen.result is not None and len(downloads) == 1

        screen.start_prepare()
        await _settle(pilot)
        assert screen.result is None
        assert _text(screen.query_one("#prepare-status", Static)) == "Cancelled."
        assert _text(screen.query_one("#preview", Static)) == ""
        assert screen._fetched is not None
        assert os.path.isfile(screen._fetched[2])

        screen.start_prepare()
        await _settle(pilot)
        assert screen.result is not None and len(downloads) == 1


async def test_ctrl_r_transient_ams_failure_preserves_result_tags_and_feed_set(tmp_path):
    from bambu_cli.interactive.core import AmsTrayOption

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))

    responses: list[object] = [
        [
            AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=80, active=True),
            AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", remain=60, active=False),
        ],
        None,  # transient MQTT/timeout failure (from_inventory=False, trays=())
        [],  # real printer answered with empty inventory (from_inventory=True, trays=())
    ]
    reads = {"n": 0}

    def detector(_args):
        idx = min(reads["n"], len(responses) - 1)
        reads["n"] += 1
        return responses[idx]

    app = PlateApp(_args(), _deps(steps, ams_detector=detector))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert "(detected in AMS)" in str(screen.query_one("#material-pla", RadioButton).label)
        assert screen.selected_ams_slot() == 0

        # Transient failure during ctrl+r must preserve result, tag, and feed selector.
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert reads["n"] == 2
        assert screen.result is not None
        assert screen.query_one("#print-button", Button).disabled is False
        assert "(detected in AMS)" in str(screen.query_one("#material-pla", RadioButton).label)
        assert screen._has_feed_inventory is True
        assert screen.selected_ams_slot() == 0
        assert len(screen.query("#feed-slot-0")) == 1

        # Authoritative empty inventory clears feed selector, tag, and invalidates result.
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert reads["n"] == 3
        assert screen.result is None
        assert screen.query_one("#print-button", Button).disabled is True
        assert "(detected in AMS)" not in str(screen.query_one("#material-pla", RadioButton).label)
        assert screen._has_feed_inventory is False
        assert len(screen.query("#feed-slot-0")) == 0


async def test_apply_detection_mid_await_material_change_has_no_nomatches(tmp_path, monkeypatch):
    import asyncio

    from textual.widgets import RadioSet

    from bambu_cli.interactive.core import AmsInventory, AmsTrayOption

    _install_ready_settings(tmp_path)
    trays = _sample_ams_trays()
    app = PlateApp(_args(), _deps(ams_detector=lambda _a: trays))
    async with app.run_test() as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen._has_feed_inventory is True

        feed_set = screen.query_one("#feed-set", RadioSet)
        orig_mount = feed_set.mount
        observed_flags: list[bool] = []

        async def paused_mount(*widgets, **kwargs):
            observed_flags.append(screen._has_feed_inventory)
            # Trigger a material RadioSet.Changed while #feed-set has no mounted trays.
            screen.on_radio_set_changed(
                RadioSet.Changed(
                    screen.query_one("#material-set", RadioSet),
                    screen.query_one("#material-petg", RadioButton),
                )
            )
            await asyncio.sleep(0)
            return await orig_mount(*widgets, **kwargs)

        monkeypatch.setattr(feed_set, "mount", paused_mount)
        new_trays = (
            AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=90, active=True),
            AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", remain=50, active=False),
        )
        await screen._apply_detection(
            AmsInventory(trays=new_trays, detected_material="PLA", detected_slot=0, from_inventory=True)
        )
        await pilot.pause()

        assert observed_flags == [False]
        assert screen._has_feed_inventory is True
        assert len(screen.query("#feed-slot-1")) == 1


async def test_catalog_inspect_disables_source_input_and_recovers_from_worker_error(tmp_path):
    import threading

    _install_ready_settings(tmp_path)
    started = threading.Event()
    gate = threading.Event()

    deps = _deps(GoSteps(download=Recorder(), slice=Recorder()))
    pipeline = deps.get_pipeline()

    def failing_inspect(_source: str):
        started.set()
        gate.wait(5)
        raise RuntimeError("catalog exploded")

    pipeline.inspect_files = failing_inspect
    app = PlateApp(_args(), deps)
    try:
        async with app.run_test(size=(120, 36)) as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)
            screen.query_one("#source-input", Input).value = "https://example.com/demo.zip"
            screen.start_prepare()

            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert screen._inspecting is True
            assert screen.query_one("#source-input", Input).disabled is True
            assert screen.query_one("#prepare-button", Button).disabled is True
            assert "Checking files in source" in _text(screen.query_one("#prepare-status", Static))

            gate.set()
            await _settle(pilot)
            assert screen._inspecting is False
            assert screen.query_one("#source-input", Input).disabled is False
            assert screen.query_one("#prepare-button", Button).disabled is False
            assert "catalog exploded" in _text(screen.query_one("#prepare-status", Static))
    finally:
        gate.set()


async def test_file_picker_cancel_preserves_existing_prepared_result_status(tmp_path):
    from bambu_cli.tui.screens.prepare import _RESULTS_PLACEHOLDER

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        # When nothing is prepared yet, cancel restores the placeholder.
        screen._file_picker_closed(stl, "prepare", None)
        assert _text(screen.query_one("#prepare-status", Static)) == _RESULTS_PLACEHOLDER

        # With a valid result, cancelling the file picker must not wipe the ready status.
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        ready_status = _text(screen.query_one("#prepare-status", Static))
        assert 'Press "Start print…"' in ready_status

        screen._file_picker_closed(stl, "prepare", None)
        assert screen.result is not None
        assert _text(screen.query_one("#prepare-status", Static)) == ready_status


async def test_begin_orient_fetch_failure_cleans_up_workdir(tmp_path):
    _install_ready_settings(tmp_path)
    created_workdirs: list[str] = []
    cleaned_workdirs: list[str] = []

    deps = _deps(GoSteps(download=Recorder(raises=BambuError("network down", exit_code=4)), slice=Recorder()))
    pipeline = deps.get_pipeline()
    orig_cleanup = pipeline.cleanup_workdir

    def track_cleanup(workdir: str) -> None:
        cleaned_workdirs.append(workdir)
        orig_cleanup(workdir)

    pipeline.cleanup_workdir = track_cleanup

    app = PlateApp(_args(), deps)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = "https://example.com/broken.stl"

        orig_begin_orient = screen._begin_orient

        def wrapped_begin_orient(source: str) -> None:
            orig_begin_orient(source)
            if screen._workdir:
                created_workdirs.append(screen._workdir)

        screen._begin_orient = wrapped_begin_orient
        screen.action_orient()
        await _settle(pilot)

        assert len(created_workdirs) == 1
        assert screen._workdir is None
        assert created_workdirs[0] in cleaned_workdirs
        assert not os.path.exists(created_workdirs[0])
        assert "network down" in _text(screen.query_one("#prepare-status", Static))


async def test_orient_on_local_presliced_file_shows_caveat_without_opening_orient(tmp_path):
    _install_ready_settings(tmp_path)
    ready = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder())))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = ready
        screen.action_orient()
        await pilot.pause()

        assert app.screen is screen
        assert "orientation is fixed" in _text(screen.query_one("#orient-summary", Static)).lower()


async def test_on_worker_progress_and_pose_worker_edge_branches(tmp_path, monkeypatch):
    from bambu_cli.tui.widgets.busy import BusyStatus
    from bambu_cli.tui.widgets.model_view import ModelView

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    deps = _deps(GoSteps(download=Recorder(), slice=Recorder(return_value=sliced)))
    app = PlateApp(_args(), deps)
    async with app.run_test(size=(90, 28)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        assert screen.query_one("#prepare-columns").has_class("narrow")

        # Stale/inactive _apply_progress is ignored cleanly.
        screen._apply_progress(screen._run_token, "Downloading", 25, "cube.stl")
        busy = screen.query_one("#prepare-busy", BusyStatus)
        assert busy.query_one(".busy-bar").display is False

        # Active _apply_progress in narrow mode shows bar and queues scroll without error.
        screen._preparing = True
        screen._apply_progress(screen._run_token, "Slicing", 40, "cube.stl")
        await pilot.pause()
        assert busy.query_one(".busy-bar").display is True
        screen._preparing = False

        # _on_worker_progress swallows RuntimeError from call_from_thread when app is closing.
        monkeypatch.setattr(app, "call_from_thread", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("closed")))
        screen._on_worker_progress(screen._run_token, "Slicing", 50, None)

        # _pose_worker returns early without crashing when load_preview_mesh returns None.
        pipeline = deps.get_pipeline()
        monkeypatch.setattr(pipeline, "load_preview_mesh", lambda _path: (None, "bad mesh"))
        screen._pose_worker(screen._pose_draws, stl, [[1, 0, 0], [0, 1, 0], [0, 0, 1]], 10, 5, (0, 0, 0))

        # _pose_drawn drops stale tickets and redraws when widget size changed.
        pose_view = screen.query_one("#pose-view", ModelView)
        redraw_calls = {"n": 0}
        monkeypatch.setattr(pose_view, "show_views", lambda *a, **kw: None)
        monkeypatch.setattr(pose_view, "redraw", lambda: redraw_calls.__setitem__("n", redraw_calls["n"] + 1))
        screen._pose_drawn(screen._pose_draws + 99, object(), ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (1, 1), (0, 0, 0), "")
        assert redraw_calls["n"] == 0
        screen._pose_drawn(screen._pose_draws, object(), ((1, 0, 0), (0, 1, 0), (0, 0, 1)), (-1, -1), (0, 0, 0), "")
        assert redraw_calls["n"] == 1


async def test_open_confirm_mismatch_branches_on_source_and_ams_slot(tmp_path):
    from bambu_cli.tui.screens.confirm import ConfirmModal

    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    other = _make_stl(tmp_path, name="other.stl")
    trays = _sample_ams_trays()
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=presliced))
    app = PlateApp(_args(), _deps(steps, ams_detector=lambda _a: trays))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, presliced)
        assert screen.result is not None
        assert screen.query_one("#settings-button", Button).disabled is True

        # Source mismatch on pre-sliced result discards workdir and unlocks slice controls.
        screen.result.state.source = other
        screen.open_confirm()
        await _settle(pilot)
        assert not isinstance(app.screen, ConfirmModal)
        assert screen.result is None
        assert screen.query_one("#settings-button", Button).disabled is False
        assert screen.query_one("#orient-button", Button).disabled is False
        assert "inputs changed" in _text(screen.query_one("#prepare-status", Static)).lower()

        # Selected AMS slot mismatch blocks confirm and invalidates result.
        stl = _make_stl(tmp_path)
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert screen._has_feed_inventory is True
        screen.result.state.selected_ams_slot = 3
        screen.open_confirm()
        await _settle(pilot)
        assert not isinstance(app.screen, ConfirmModal)
        assert screen.result is None
        assert "inputs changed" in _text(screen.query_one("#prepare-status", Static)).lower()


def test_presliced_model_gcode_extensions_and_tray_label_without_remain(tmp_path):
    from bambu_cli.interactive.core import AmsTrayOption
    from bambu_cli.tui.screens.prepare import _is_presliced_model, _tray_radio_label

    for ext in (".gcode", ".gco", ".g"):
        assert _is_presliced_model(str(tmp_path / f"part{ext}")) is True
    assert _is_presliced_model(str(tmp_path / "part.stl")) is False

    label = _tray_radio_label(
        AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", color="FF0000", remain=None, active=False)
    )
    assert label == "A1 · PLA · #FF0000"


async def test_preflight_error_screen_quit_exits_app(tmp_path):
    _install_ready_settings(tmp_path, printer_ip="0.0.0.0")
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        await app.screen.action_quit()
        await pilot.pause()
        assert app.is_running is False


async def test_idle_cancel_busy_refresh_and_unmount_cancels_active_worker(tmp_path):
    import threading

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    started = threading.Event()
    gate = threading.Event()
    seen: dict[str, str] = {}

    def blocking_slice(ns=None, **_kwargs):
        seen["workdir"] = ns.output
        started.set()
        gate.wait(5)
        return sliced

    steps = GoSteps(download=Recorder(), slice=blocking_slice)
    app = PlateApp(_args(), _deps(steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            screen = await _open_prepare(pilot)

            # Idle cancel is a clean no-op.
            screen.action_cancel_run()
            assert screen._preparing is False

            screen.query_one("#source-input", Input).value = stl
            screen.start_prepare()
            await _wait_for(started.is_set, pilot)
            await pilot.pause()
            assert screen._preparing is True
            assert screen._active_control is not None
            control = screen._active_control

            # refresh_status is ignored while a prepare worker is active.
            screen.refresh_status()

            # Unmounting directly while active cancels the control and discards workdir.
            await app.pop_screen()
            await pilot.pause()
            assert control.cancel_event.is_set() is True
            assert screen._active_control is None
            assert not os.path.exists(seen["workdir"])

            gate.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
    finally:
        gate.set()


async def test_ams_detection_edge_branches_and_stale_legacy_read(tmp_path, monkeypatch):
    from textual.widgets import Checkbox, RadioSet

    from bambu_cli.interactive.core import AmsInventory, AmsTrayOption

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    steps = GoSteps(download=Recorder(), slice=Recorder(return_value=sliced))
    app = PlateApp(_args(), _deps(steps))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        # selected_tray / _sync_feed_to_prepared_result / _select_synced_button / on_checkbox_changed guards.
        assert screen.selected_tray() is None
        screen._sync_feed_to_prepared_result(None)
        screen.on_checkbox_changed(Checkbox.Changed(Checkbox("other", id="other-check"), True))

        # Active tray with no detected_material selects preset from selected_default_tray.
        await screen._apply_detection(
            AmsInventory(
                trays=(AmsTrayOption(slot=0, label="A1", material_type="PETG", preset="PETG", remain=75, active=True),),
                detected_material=None,
                detected_slot=None,
                from_inventory=True,
            )
        )
        await pilot.pause()
        assert screen.selected_material() == "PETG"

        # Invalid pressed_index on #feed-set returns None from selected_tray().
        feed_set = screen.query_one("#feed-set", RadioSet)
        monkeypatch.setattr(type(feed_set), "pressed_index", property(lambda _self: -1))
        assert screen.selected_tray() is None
        monkeypatch.undo()

        # Changing slot 0 from PETG to ABS while slot 1 has PETG reconciles to slot 1.
        await screen._apply_detection(
            AmsInventory(
                trays=(
                    AmsTrayOption(slot=0, label="A1", material_type="ABS", preset="ABS", remain=80, active=False),
                    AmsTrayOption(slot=1, label="A2", material_type="PETG", preset="PETG", remain=60, active=False),
                ),
                detected_material=None,
                detected_slot=None,
                from_inventory=True,
            )
        )
        await pilot.pause()
        assert screen.selected_ams_slot() == 1

        # Selecting External spool stays pinned on subsequent tray refresh.
        screen.query_one("#feed-external", RadioButton).value = True
        await pilot.pause()
        assert screen.selected_tray() is None
        await screen._apply_detection(
            AmsInventory(
                trays=(AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=90, active=True),),
                detected_material="PLA",
                detected_slot=0,
                from_inventory=True,
            )
        )
        await pilot.pause()
        assert screen.selected_tray() is None

        # Prepare on slot 0, then verify inconclusive vs stale legacy detection (from_inventory=False).
        screen.query_one("#feed-slot-0", RadioButton).value = True
        await pilot.pause()
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        assert screen._result_ams_is_stale(AmsInventory()) is False
        await screen._apply_detection(
            AmsInventory(trays=(), detected_material="PETG", detected_slot=0, from_inventory=False)
        )
        await pilot.pause()
        assert screen.result is None
        assert "AMS changed" in _text(screen.query_one("#prepare-status", Static))

        # _detect_worker swallows RuntimeError when app is closing.
        monkeypatch.setattr(app, "call_from_thread", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("closed")))
        screen._detect_worker()
        monkeypatch.undo()

        # Leaving screen mid-await in _apply_detection (remove_children, mount, and tray-clear paths) returns early.
        orig_remove = feed_set.remove_children
        orig_mount = feed_set.mount

        async def leave_on_remove():
            res = await orig_remove()
            screen._left_screen = True
            return res

        monkeypatch.setattr(feed_set, "remove_children", leave_on_remove)
        await screen._apply_detection(
            AmsInventory(
                trays=(AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=50, active=True),),
                detected_material="PLA",
                detected_slot=0,
                from_inventory=True,
            )
        )
        screen._left_screen = False
        monkeypatch.undo()

        async def leave_on_mount(*widgets, **kwargs):
            res = await orig_mount(*widgets, **kwargs)
            screen._left_screen = True
            return res

        monkeypatch.setattr(feed_set, "mount", leave_on_mount)
        await screen._apply_detection(
            AmsInventory(
                trays=(AmsTrayOption(slot=0, label="A1", material_type="PLA", preset="PLA", remain=50, active=True),),
                detected_material="PLA",
                detected_slot=0,
                from_inventory=True,
            )
        )
        screen._left_screen = False
        monkeypatch.undo()

        # Clear trays path when from_inventory=True and trays=() while _left_screen flips mid-await.
        screen._has_feed_inventory = True
        monkeypatch.setattr(feed_set, "remove_children", leave_on_remove)
        await screen._apply_detection(
            AmsInventory(trays=(), detected_material=None, detected_slot=0, from_inventory=True)
        )
        screen._select_synced_button(screen.query_one("#material-pla", RadioButton), is_feed=False)
        screen._left_screen = False


async def test_presliced_material_change_syncs_feed_row_and_external_fallback(tmp_path):
    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="ready.gcode.3mf")
    trays = _sample_ams_trays()
    app = PlateApp(_args(), _deps(GoSteps(download=Recorder(), slice=Recorder()), ams_detector=lambda _a: trays))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        await _submit_source(pilot, screen, presliced)
        assert screen.result is not None
        assert screen.result.state.selected_ams_slot == 0

        # Switching material on a pre-sliced result syncs feed to matching tray and updates preview in place.
        screen.query_one("#material-petg", RadioButton).value = True
        await pilot.pause()
        assert screen.result is not None
        assert screen.result.state.selected_ams_slot == 1
        assert "A2" in _text(screen.query_one("#preview", Static))

        # Switching to a material with no matching tray falls back to external spool in the prepared state.
        screen.query_one("#material-abs", RadioButton).value = True
        await pilot.pause()
        assert screen.result is not None
        assert screen.result.state.selected_ams_slot is None
        assert screen.result.state.selected_external_spool is True
        assert "External" in _text(screen.query_one("#preview", Static))


async def test_catalog_inspect_and_file_picker_orient_and_cancel_branches(tmp_path, monkeypatch):
    from bambu_cli.catalog import CatalogEntry, FileCatalog
    from bambu_cli.tui.screens.file_picker import FilePickerModal
    from bambu_cli.tui.screens.orient import OrientScreen
    from bambu_cli.tui.services import FetchResult

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    sliced = _sliced_3mf(tmp_path)
    url = "https://example.com/multi.zip"
    catalog = FileCatalog(
        source=url,
        source_kind="zip",
        entries=(
            CatalogEntry(index=1, name="part1.stl", format="stl", size_bytes=120, is_default=True),
            CatalogEntry(index=2, name="part2.stl", format="stl", size_bytes=240, is_default=False),
        ),
    )

    fetch_calls: list[dict] = []
    deps = _deps(GoSteps(download=Recorder(), slice=Recorder(return_value=sliced)))
    pipeline = deps.get_pipeline()
    monkeypatch.setattr(pipeline, "inspect_files", lambda _src: catalog)

    def fake_fetch(_args, *, source, workdir, selected_file=None, **_kw):
        fetch_calls.append({"source": source, "workdir": workdir, "selected_file": selected_file})
        return FetchResult(ok=True, model_path=stl)

    monkeypatch.setattr(pipeline, "fetch", fake_fetch)

    app = PlateApp(_args(), deps)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        # Prepare a result first, then cancel a catalog inspect and verify pre_status and focus are restored.
        await _submit_source(pilot, screen, stl)
        assert screen.result is not None
        ready_status = _text(screen.query_one("#prepare-status", Static))
        screen._start_catalog_inspect(url, "prepare")
        await _settle(pilot)
        assert isinstance(app.screen, FilePickerModal)
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is screen
        assert app.focused is not None
        assert app.focused.id in {"prepare-button", "source-input"}
        assert _text(screen.query_one("#prepare-status", Static)) == ready_status

        # Keyboard flow from #source-input: Enter disables #source-input, then Escape on FilePickerModal restores focus.
        source_input = screen.query_one("#source-input", Input)
        source_input.value = url
        source_input.focus()
        await pilot.pause()
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, FilePickerModal)
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is screen
        assert app.focused is not None
        assert app.focused.id == "prepare-button"

        # action_orient while _preparing is True warns and exits early.
        screen._preparing = True
        screen.action_orient()
        screen._preparing = False

        # action_orient on a multi-file URL inspects catalog, opens FilePickerModal, then fetches selected_file.
        screen.query_one("#source-input", Input).value = url
        screen.action_orient()
        await _settle(pilot)
        assert isinstance(app.screen, FilePickerModal)
        app.screen.query_one("#file-picker-select", Button).press()
        await _settle(pilot)
        assert isinstance(app.screen, OrientScreen)
        assert fetch_calls and fetch_calls[-1]["selected_file"] == "part1.stl"
        await pilot.press("escape")
        await _settle(pilot)

        # _needs_file_pick skips re-inspecting when source matches _selected_file_source.
        assert screen._needs_file_pick(url) is False

        # _prepare_worker forwards selected_file when set via the real worker path.
        from bambu_cli.interactive.core import WizardState
        from bambu_cli.tui.services import PrepareResult

        prep_calls: list[dict] = []
        monkeypatch.setattr(
            pipeline,
            "prepare",
            lambda _args, **kw: (
                prep_calls.append(kw)
                or PrepareResult(
                    ok=False,
                    state=WizardState(
                        source=url,
                        workdir=kw["workdir"],
                        material=kw["material"],
                        quality=kw["quality"],
                        supports=kw["supports"],
                    ),
                    error="done",
                )
            ),
        )
        screen.start_prepare()
        await _settle(pilot)
        assert prep_calls and prep_calls[-1]["selected_file"] == "part1.stl"

        # Single/empty catalog with next_action="orient" routes straight to _begin_orient.
        monkeypatch.setattr(screen, "_begin_orient", lambda _src: fetch_calls.append({"direct_orient": True}))
        screen._catalog_inspected(url, "orient", None)
        assert fetch_calls[-1] == {"direct_orient": True}

        # _inspect_worker RuntimeError and _left_screen guards on callbacks.
        monkeypatch.setattr(app, "call_from_thread", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("closed")))
        screen._inspect_worker(url, "orient")
        monkeypatch.undo()
        screen._left_screen = True
        screen._catalog_inspected(url, "orient", catalog)
        screen._file_picker_closed(url, "orient", catalog.entries[0])
        screen._left_screen = False


async def test_begin_orient_and_fetch_worker_edge_branches(tmp_path, monkeypatch):
    from bambu_cli.tui.services import FetchResult

    _install_ready_settings(tmp_path)
    presliced = _sliced_3mf(tmp_path, name="remote.gcode.3mf")
    url = "https://example.com/remote.gcode.3mf"
    deps = _deps(GoSteps(download=Recorder(), slice=Recorder()))
    pipeline = deps.get_pipeline()

    cleaned: list[str] = []
    orig_cleanup = pipeline.cleanup_workdir

    def track_cleanup(workdir: str) -> None:
        cleaned.append(workdir)
        orig_cleanup(workdir)

    monkeypatch.setattr(pipeline, "cleanup_workdir", track_cleanup)
    monkeypatch.setattr(pipeline, "fetch", lambda *_a, **_kw: FetchResult(ok=True, model_path=presliced))

    app = PlateApp(_args(), deps)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        # _fetched_for returns None when cached workdir no longer matches screen._workdir.
        stale_dir = str(tmp_path / "stale_wd")
        os.makedirs(stale_dir, exist_ok=True)
        screen._fetched = (url, None, presliced, stale_dir)
        screen._workdir = str(tmp_path / "other_wd")
        assert screen._fetched_for(url) is None

        # _fetched_for matching a remote presliced model warns without opening OrientScreen.
        screen._workdir = stale_dir
        screen._begin_orient(url)
        await pilot.pause()
        assert app.screen is screen
        assert "orientation is fixed" in _text(screen.query_one("#orient-summary", Static)).lower()

        # Fetching a remote zip whose extracted model is pre-sliced also stops with the orient caveat.
        screen._fetched = None
        screen._workdir = None
        screen.query_one("#source-input", Input).value = url
        screen.action_orient()
        await _settle(pilot)
        assert app.screen is screen
        assert "orientation is fixed" in _text(screen.query_one("#orient-summary", Static)).lower()

        # _fetched_result stale-token branch discards active workdir; mismatch-workdir branch cleans orphan workdir.
        wd1 = str(tmp_path / "wd1")
        wd2 = str(tmp_path / "wd2")
        os.makedirs(wd1)
        os.makedirs(wd2)
        screen._workdir = wd1
        screen._fetched_result(screen._run_token + 99, wd1, url, None, FetchResult(ok=True, model_path=presliced))
        assert screen._workdir is None
        assert wd1 in cleaned

        stale_other = str(tmp_path / "stale_other")
        os.makedirs(stale_other)
        screen._workdir = wd2
        screen._fetched_result(
            screen._run_token + 99, stale_other, url, None, FetchResult(ok=True, model_path=presliced)
        )
        assert stale_other in cleaned

        screen._workdir = wd2
        orphan = str(tmp_path / "orphan")
        os.makedirs(orphan)
        screen._fetched_result(screen._run_token, orphan, url, None, FetchResult(ok=False, error="bad"))
        assert orphan in cleaned
        assert screen._workdir == wd2

        # _fetch_worker cleans up workdir if call_from_thread raises RuntimeError.
        wd3 = str(tmp_path / "wd3")
        os.makedirs(wd3)
        monkeypatch.setattr(app, "call_from_thread", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("closed")))
        screen._fetch_worker(screen._run_token, wd3, url)
        assert wd3 in cleaned


async def test_pose_worker_left_screen_and_missing_fetched_on_failed_reprepare(tmp_path, monkeypatch):
    from bambu_cli.interactive.core import WizardState
    from bambu_cli.tui.services import PrepareResult

    _install_ready_settings(tmp_path)
    stl = _make_stl(tmp_path)
    deps = _deps(GoSteps(download=Recorder(), slice=Recorder()))
    pipeline = deps.get_pipeline()

    app = PlateApp(_args(), deps)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)

        # _apply_result failure clears _fetched when the cached file vanished from disk.
        ghost = str(tmp_path / "ghost.stl")
        screen._fetched = (stl, None, ghost, None)
        wd = str(tmp_path / "wd_fail")
        os.makedirs(wd)
        state = WizardState(source=stl, workdir=wd, material="PLA", quality="standard", supports=False)
        screen._apply_result(screen._run_token, wd, PrepareResult(ok=False, state=state, error="slice failed"))
        assert screen._fetched is None

        # _pose_worker swallows RuntimeError when call_from_thread fails.
        monkeypatch.setattr(pipeline, "load_preview_mesh", lambda _p: (object(), None))
        monkeypatch.setattr("bambu_cli.tui.screens.prepare.draw_views", lambda *_a, **_kw: "ascii")
        monkeypatch.setattr(app, "call_from_thread", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("closed")))
        screen._pose_worker(screen._pose_draws, stl, [[1, 0, 0], [0, 1, 0], [0, 0, 1]], 10, 5, (0, 0, 0))
        monkeypatch.undo()

        # _start_pose_draw and _scroll_result_into_view return early when _left_screen is True.
        screen._left_screen = True
        screen._start_pose_draw(screen._pose_draws, stl, [[1, 0, 0], [0, 1, 0], [0, 0, 1]])
        screen._scroll_result_into_view("#prepare-status")
        screen._left_screen = False


async def test_model_site_link_offers_the_browser_and_opens_it_only_on_yes(tmp_path, monkeypatch):
    import socket

    from bambu_cli.tui.screens.open_page import OpenPageModal

    def _no_network(*_a, **_k):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "getaddrinfo", _no_network)
    _install_ready_settings(tmp_path)
    opened: list[str] = []
    deps = _deps(GoSteps(open_url=lambda url: opened.append(url) or True))
    pipeline = deps.get_pipeline()
    pipeline.fetch = lambda *a, **k: pytest.fail("a model-site link must not be fetched")
    pipeline.inspect_files = lambda *a, **k: pytest.fail("a model-site link must not be inspected")
    pipeline.prepare = lambda *a, **k: pytest.fail("a model-site link must not be prepared")
    app = PlateApp(_args(), deps)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        source_input = screen.query_one("#source-input", Input)

        # "Not now": nothing is opened, the box is cleared and asks for the file.
        source_input.value = "https://www.printables.com/model/1-x"
        screen.start_prepare()
        await _settle(pilot)
        assert isinstance(app.screen, OpenPageModal)
        assert opened == []
        app.screen.query_one("#open-page-cancel", Button).press()
        await _settle(pilot)
        assert app.screen is screen
        assert opened == []
        assert source_input.value == ""
        assert "Download the file in your browser" in _text(screen.query_one("#prepare-status", Static))

        # "Open in browser": opened once, with the page address.
        source_input.value = "https://makerworld.com/en/models/1"
        screen.start_prepare()
        await _settle(pilot)
        assert isinstance(app.screen, OpenPageModal)
        app.screen.query_one("#open-page-open", Button).press()
        await _settle(pilot)
        assert opened == ["https://makerworld.com/en/models/1"]
        assert app.screen is screen
        assert source_input.value == ""


async def test_model_site_link_stays_on_screen_when_no_browser_opens(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps(GoSteps(open_url=lambda _url: False)))
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        source_input = screen.query_one("#source-input", Input)
        source_input.value = "https://makerworld.com/en/models/1"
        screen.start_prepare()
        await _settle(pilot)
        app.screen.query_one("#open-page-open", Button).press()
        await _settle(pilot)
        assert source_input.value == "https://makerworld.com/en/models/1"
        assert "in a browser yourself" in _text(screen.query_one("#prepare-status", Static))


async def test_model_site_link_on_orient_never_fetches_and_never_opens_without_a_yes(tmp_path):
    from bambu_cli.tui.screens.open_page import OpenPageModal

    _install_ready_settings(tmp_path)
    opened: list[str] = []
    deps = _deps(GoSteps(open_url=opened.append))
    pipeline = deps.get_pipeline()
    pipeline.fetch = lambda *a, **k: pytest.fail("a model-site link must not be fetched")
    pipeline.inspect_files = lambda *a, **k: pytest.fail("a model-site link must not be inspected")
    app = PlateApp(_args(), deps)
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        screen = await _open_prepare(pilot)
        screen.query_one("#source-input", Input).value = "https://www.thingiverse.com/thing:1"
        screen.action_orient()
        await _settle(pilot)
        assert isinstance(app.screen, OpenPageModal)
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is screen
        assert opened == []
