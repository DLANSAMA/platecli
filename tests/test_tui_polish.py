"""Phase 4: help overlay, footer/binding consistency, 80x24 layout, wiring gaps.

Everything here is fake-driven (no printer, no slicer, no network). The 80x24
cases run the real screens at the smallest terminal the project supports.
"""

from __future__ import annotations

import argparse
import os
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("textual")

from textual.widgets import Footer, Input, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.confirm import ConfirmModal  # noqa: E402
from bambu_cli.tui.screens.dashboard import DashboardScreen  # noqa: E402
from bambu_cli.tui.screens.help import HELP_ROWS, HelpScreen, help_text  # noqa: E402
from bambu_cli.tui.screens.monitor import MonitorScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PreflightErrorScreen, PrepareScreen  # noqa: E402
from bambu_cli.tui.services import StatusSnapshot  # noqa: E402
from tests.tui_text import tree_text, widget_text  # noqa: E402

_SMALL = (80, 24)


def _snap(state="IDLE", percent=0):
    return StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": state,
            "mc_percent": percent,
            "nozzle_temper": 25,
            "bed_temper": 25,
            "layer_num": 0,
            "total_layer_num": 100,
            "mc_remaining_time": 0,
        },
        ams={
            "active_tray": 0,
            "units": [
                {
                    "id": 0,
                    "trays": [
                        {"slot": 0, "type": "PLA", "color": "F2F2F2", "remain": 90, "empty": False, "active": True},
                        {"slot": 1, "type": "PETG", "color": "0A0AC8", "remain": 60, "empty": False, "active": False},
                    ],
                }
            ],
        },
    )


class ScriptedStatus:
    def __init__(self, snapshots=None):
        self._snapshots = list(snapshots) if snapshots else [_snap()]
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


def _sliced_3mf(path, name="cube.gcode.3mf"):
    p = Path(path) / name
    with zipfile.ZipFile(p, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config><metadata key="prediction" value="6120"/>'
            '<metadata key="weight" value="13.05"/></config>',
        )
    return str(p)


def _slicer_into_workdir(ns=None, **kwargs):
    return _sliced_3mf(ns.output)


def _deps(**kwargs):
    kwargs.setdefault("status_provider", ScriptedStatus())
    kwargs.setdefault("ams_detector", lambda args: None)
    kwargs.setdefault("poll_interval", 0.01)
    return TuiDeps(**kwargs)


async def _settle(pilot):
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def _text(widget) -> str:
    return widget_text(widget)


async def _prepared_modal(pilot, app, source):
    """dashboard -> ctrl+n -> prepare(source) -> confirm modal (returns the modal)."""
    await pilot.press("ctrl+n")
    await _settle(pilot)
    prepare = app.screen
    prepare.query_one("#source-input", Input).value = str(source)
    prepare.query_one("#source-input", Input).focus()
    await pilot.press("enter")
    await _settle(pilot)
    assert prepare.result is not None
    prepare.open_confirm()
    await _settle(pilot)
    modal = app.screen
    assert isinstance(modal, ConfirmModal)
    return modal


def _footer_keys(app) -> set[str]:
    """The keys the Footer of the active screen advertises."""
    keys: set[str] = set()
    for _footer in app.screen.query(Footer):
        for active in app.screen.active_bindings.values():
            if active.binding.show:
                keys.add(active.binding.key)
    return keys


# ---------------------------------------------------------------------------
# Help overlay
# ---------------------------------------------------------------------------


def test_help_text_lists_every_section_and_key():
    text = help_text()
    for section, rows in HELP_ROWS:
        assert section in text
        for key, description in rows:
            assert key in text
            assert description in text
    assert "confirm dialog" in text  # the safety model is spelled out


def test_help_rows_only_document_keys_that_are_really_bound():
    """The overlay must not advertise a key nothing answers to."""
    from textual.binding import Binding

    from bambu_cli.tui.screens.orient import OrientScreen
    from bambu_cli.tui.screens.settings import SettingsScreen
    from bambu_cli.tui.widgets.model_view import InteractiveModelView

    bound: set[str] = set()
    for node in (
        PlateApp,
        DashboardScreen,
        PrepareScreen,
        PreflightErrorScreen,
        ConfirmModal,
        MonitorScreen,
        HelpScreen,
        OrientScreen,
        SettingsScreen,
        InteractiveModelView,
    ):
        for entry in node.BINDINGS:
            key = entry.key if isinstance(entry, Binding) else entry[0]
            bound.update(k.strip() for k in key.split(","))
    # Textual's own always-on quit binding and the widget-level keys the help
    # text mentions for the source box.
    bound.update({"ctrl+q", "enter"})
    bound.update({k for entry in bound for k in str(entry).split(",")})
    # A row may list several keys ("x y z"); each must be bound.
    documented = {key for _section, rows in HELP_ROWS for keys, _desc in rows for key in keys.split()}
    normalized = {"?": "question_mark", "[": "left_square_bracket", "]": "right_square_bracket"}
    for key in documented:
        assert normalized.get(key, key) in bound, f"help documents unbound key {key!r}"


async def test_f1_opens_and_closes_the_help_overlay(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        assert "New print" in _text(app.screen.query_one("#help-keys", Static))
        # A second f1 closes the overlay without stacking a second copy.
        await pilot.press("f1")
        await _settle(pilot)
        assert sum(isinstance(s, HelpScreen) for s in app.screen_stack) == 0
        # ... and the dashboard is back underneath.
        assert isinstance(app.screen, DashboardScreen)


async def test_help_closes_with_escape_and_ignores_plain_q(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.action_help()
        await _settle(pilot)
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

        app.action_help()
        await _settle(pilot)
        await pilot.press("q")
        await _settle(pilot)
        # Plain q does not quit the app or dismiss the overlay.
        assert app.is_running is True
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)


async def test_help_is_reachable_from_every_screen(tmp_path):
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())
    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        # Prepare
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await _settle(pilot)
        # Confirm modal
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        prepare.open_confirm()
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        app.screen.query_one("#confirm-cancel").press()
        await _settle(pilot)
        # Monitor
        await pilot.press("escape")
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)


# ---------------------------------------------------------------------------
# Footer consistency
# ---------------------------------------------------------------------------


async def test_footer_advertises_only_keys_that_work_on_that_screen(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        dashboard_keys = _footer_keys(app)
        assert {"ctrl+r", "ctrl+n", "ctrl+w", "ctrl+q", "f1"} <= dashboard_keys

        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare_keys = _footer_keys(app)
        assert {"escape", "ctrl+r", "ctrl+t", "ctrl+b", "f1"} <= prepare_keys
        # Single-character shortcuts are never advertised in the footer.
        assert "q" not in prepare_keys
        assert "r" not in prepare_keys
        assert "n" not in prepare_keys
        assert "s" not in prepare_keys
        assert "o" not in prepare_keys


async def test_monitor_and_preflight_footers(tmp_path):
    _install_ready_settings(tmp_path)

    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _settle(pilot)
        monitor_keys = _footer_keys(app)
        assert {"ctrl+r", "escape", "ctrl+q", "f1"} <= monitor_keys
        await pilot.press("escape")
        await _settle(pilot)
        # Preflight error screen (unconfigured printer)
        unconfigured = tmp_path / "unconfigured"
        unconfigured.mkdir()
        _install_ready_settings(unconfigured, printer_ip="0.0.0.0")
        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        assert {"escape", "ctrl+q", "f1"} <= _footer_keys(app)


# ---------------------------------------------------------------------------
# 80x24
# ---------------------------------------------------------------------------


async def test_main_flow_at_80x24(tmp_path):
    """Every screen renders and works at the smallest supported terminal."""
    _install_ready_settings(tmp_path)
    deep = tmp_path / ("nested/" * 6)
    deep.mkdir(parents=True)
    model = deep / "a-really-long-model-file-name-for-overflow-checks.stl"
    model.write_text("solid cube\nendsolid cube\n", encoding="utf-8")

    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=job)
    provider = ScriptedStatus([_snap("RUNNING", 50), _snap("FINISH", 100)])
    app = PlateApp(_args(), _deps(steps=steps, status_provider=provider))
    async with app.run_test(size=_SMALL) as pilot:
        await _settle(pilot)
        assert app.size.width == 80 and app.size.height == 24
        assert "Printing" in tree_text(app.screen.query_one("#topbar"))
        assert "50%" in tree_text(app.screen.query_one("#job-hero"))
        assert "PLA" in tree_text(app.screen.query_one("#ams-panel"))
        # One AMS unit fits with nothing scrolled off: the job, both heaters
        # and the trays all end above the footer.
        footer_top = app.screen.size.height - 1
        for part in ("#job-hero", "#temps", "#ams-panel", "#dashboard-actions"):
            assert app.screen.query_one(part).region.bottom <= footer_top, part

        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        assert app.screen.query_one("#help-body").outer_size.width <= 80
        await pilot.press("escape")
        await _settle(pilot)

        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.query_one("#source-input", Input).value = str(model)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        assert prepare.result is not None
        # A long path must wrap inside the panel, never widen the screen.
        assert prepare.query_one("#preview").outer_size.width <= 80
        assert app.screen.container_size.width <= 80

        prepare.open_confirm()
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        assert modal.query_one("#confirm-body").outer_size.width <= 80
        assert modal.query_one("#confirm-path").outer_size.width <= 80
        modal.query_one("#confirm-print").press()
        await _settle(pilot)

        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        assert monitor.query_one("#job-progress").outer_size.width <= 80
        assert monitor.finished is True

    assert len(job.calls) == 1
    assert job.calls[0].confirm is True


async def test_long_error_text_fits_at_80x24(tmp_path):
    """A very long slicer error wraps inside the prepare panel."""
    from bambu_cli.errors import BambuError

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    boom = BambuError("slicer failed: " + "verbose-diagnostic-token " * 20, exit_code=4)
    steps = GoSteps(download=Recorder(), slice=Recorder(raises=boom))

    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test(size=_SMALL) as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        screen = app.screen
        screen.query_one("#source-input", Input).value = str(stl)
        screen.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        status = screen.query_one("#prepare-status", Static)
        assert "slicer failed" in _text(status)
        assert status.outer_size.width <= 80
        assert app.screen.container_size.width <= 80


# ---------------------------------------------------------------------------
# Wiring gaps (previously uncovered branches)
# ---------------------------------------------------------------------------


def test_tuideps_defaults_build_the_real_collaborators():
    from bambu_cli.interactive.core import GoSteps as CoreGoSteps
    from bambu_cli.interactive.core import read_loaded_ams_material
    from bambu_cli.tui.services import MonitorService, PipelineService, StatusService

    deps = TuiDeps()
    provider = deps.get_status_provider()
    assert isinstance(provider, StatusService)
    assert deps.get_status_provider() is provider
    assert isinstance(deps.get_steps(), CoreGoSteps)
    pipeline = deps.get_pipeline()
    assert isinstance(pipeline, PipelineService)
    assert deps.get_pipeline() is pipeline
    monitor = deps.get_monitor_service()
    assert isinstance(monitor, MonitorService)
    assert deps.get_monitor_service() is monitor
    assert monitor._provider() is provider
    assert deps.get_ams_detector() is read_loaded_ams_material
    assert deps.get_poll_interval() == 3.0
    assert deps.get_startup_grace_polls() == 10


def test_tuideps_injection_beats_every_default():
    sentinel = object()
    deps = TuiDeps(
        status_provider=sentinel,
        steps=sentinel,
        pipeline=sentinel,
        ams_detector=sentinel,
        monitor_service=sentinel,
        poll_interval=0.5,
        startup_grace_polls=4,
    )
    assert deps.get_status_provider() is sentinel
    assert deps.get_steps() is sentinel
    assert deps.get_pipeline() is sentinel
    assert deps.get_ams_detector() is sentinel
    assert deps.get_monitor_service() is sentinel
    assert deps.get_poll_interval() == 0.5
    assert deps.get_startup_grace_polls() == 4


def test_run_app_constructs_and_runs_the_app(monkeypatch):
    """``run_app`` is the production entry: it builds PlateApp and runs it."""
    from bambu_cli.tui import app as app_mod

    ran = {}

    def fake_run(self):
        ran["args"] = self._args
        ran["deps"] = self._deps

    monkeypatch.setattr(app_mod.PlateApp, "run", fake_run)
    deps = TuiDeps()
    app_mod.run_app(_args(sim=True), deps)
    assert ran["deps"] is deps
    assert ran["args"].sim is True


async def test_refresh_key_is_a_no_op_on_screens_without_status(tmp_path):
    """`r` delegates to the active screen only when it can refresh."""
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus()
    app = PlateApp(_args(), _deps(status_provider=provider))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert provider.calls >= 2  # dashboard refreshed
        after = provider.calls
        await pilot.press("ctrl+n")
        await _settle(pilot)
        app.action_refresh()  # prepare screen has no refresh_status
        await _settle(pilot)
        assert provider.calls == after
        # And asking for a new print again from the prepare screen is a no-op.
        app.action_new_print()
        await _settle(pilot)
        assert sum(isinstance(s, PrepareScreen) for s in app.screen_stack) == 1


async def test_second_start_press_cannot_double_submit(tmp_path):
    """Guards on the modal's re-entrant paths (running job blocks everything)."""
    import threading

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    gate = threading.Event()
    started = threading.Event()

    def slow_job(ns=None, **kwargs):
        started.set()
        gate.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=slow_job)
    app = PlateApp(_args(), _deps(steps=steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            await pilot.press("ctrl+n")
            await _settle(pilot)
            prepare = app.screen
            prepare.query_one("#source-input", Input).value = str(stl)
            prepare.query_one("#source-input", Input).focus()
            await pilot.press("enter")
            await _settle(pilot)
            prepare.open_confirm()
            await _settle(pilot)
            modal = app.screen
            modal.query_one("#confirm-print").press()
            while not started.is_set():
                await pilot.pause()
            # Every other decision is refused while the job runs.
            modal._start_job(confirm=False)
            modal.action_cancel()
            modal.action_back()
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal)
            gate.set()
            await _settle(pilot)
    finally:
        gate.set()


async def test_unexpected_job_error_is_reported_with_captured_output(tmp_path):
    """A non-BambuError from the job surfaces, with a tail of what it printed."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")

    def noisy_job(ns=None, **kwargs):
        print("uploading to printer")
        print("ftp said: 550 permission denied")
        raise RuntimeError("upload aborted")

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=noisy_job)
    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        prepare.open_confirm()
        await _settle(pilot)
        modal = app.screen
        modal.query_one("#confirm-print").press()
        await _settle(pilot)
        message = _text(modal.query_one("#confirm-status", Static))
        assert "upload aborted" in message
        assert "550 permission denied" in message
        modal.query_one("#confirm-cancel").press()
        await _settle(pilot)


def test_output_tail_is_bounded():
    from bambu_cli.tui.screens.confirm import _with_output_tail

    assert _with_output_tail("boom", "") == "boom"
    assert _with_output_tail("boom", "   \n\n") == "boom"
    noisy = "\n".join(f"line {i}" for i in range(50))
    tailed = _with_output_tail("boom", noisy)
    assert tailed.splitlines()[0] == "boom"
    assert len(tailed.splitlines()) == 4  # message + 3 kept lines
    assert tailed.endswith("line 49")
    long_line = _with_output_tail("boom", "x" * 500, width=20)
    assert long_line.splitlines()[1] == "x" * 20


async def test_app_exit_with_the_modal_open_cleans_the_workdir(tmp_path):
    """Quitting mid-decision deletes the temp workdir (the wizard's finally)."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())

    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        workdir = prepare.result.state.workdir
        prepare.open_confirm()
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        assert os.path.isdir(workdir)
        await pilot.press("ctrl+q")
        await _settle(pilot)

    assert not os.path.exists(workdir)


async def test_dashboard_ignores_a_refresh_while_one_is_in_flight(tmp_path):
    import threading

    _install_ready_settings(tmp_path)
    gate = threading.Event()

    class BlockingProvider:
        def __init__(self):
            self.calls = 0

        def fetch(self, args):
            self.calls += 1
            gate.wait(10)
            return _snap()

    provider = BlockingProvider()
    app = PlateApp(_args(), _deps(status_provider=provider))
    try:
        async with app.run_test() as pilot:
            await pilot.pause()
            while provider.calls == 0:
                await pilot.pause()
            app.screen.refresh_status()  # ignored: one is already running
            app.screen.refresh_status()
            await pilot.pause()
            assert provider.calls == 1
            gate.set()
            await _settle(pilot)
    finally:
        gate.set()


# ---------------------------------------------------------------------------
# Service-level branches (pure; no pilot)
# ---------------------------------------------------------------------------


def test_status_service_captures_every_failure_shape(monkeypatch):
    from bambu_cli.tui.services import StatusService, _short_error

    class EmptyPrinter:
        def hold_mqtt(self, **kwargs):
            pass

        def release_mqtt(self):
            pass

        def status(self):
            return {}

    class BoomPrinter:
        def hold_mqtt(self, **kwargs):
            pass

        def release_mqtt(self):
            pass

        def status(self):
            raise RuntimeError("mqtt exploded")

    class SilentPrinter:
        def hold_mqtt(self, **kwargs):
            pass

        def release_mqtt(self):
            pass

        def status(self):
            raise OSError()

    ctx = MagicMock()
    monkeypatch.setattr("bambu_cli.context.RuntimeContext.for_request", classmethod(lambda cls, args: ctx))

    ctx.printer.return_value = EmptyPrinter()
    snapshot = StatusService().fetch(_args())
    assert snapshot.ok is False
    assert snapshot.error == "Printer returned no status."

    ctx.printer.return_value = BoomPrinter()
    assert StatusService().fetch(_args()).error == "mqtt exploded"

    ctx.printer.return_value = SilentPrinter()
    assert StatusService().fetch(_args()).error == "Printer unreachable (OSError)."
    assert _short_error(ValueError("plain")) == "plain"


def test_status_service_holds_one_printer_and_releases_mqtt():
    from bambu_cli.tui.services import StatusService

    class RecordingPrinter:
        def __init__(self):
            self.holds = 0
            self.releases = 0
            self.status_calls = 0

        def hold_mqtt(self, **kwargs):
            self.holds += 1

        def release_mqtt(self):
            self.releases += 1

        def status(self):
            self.status_calls += 1
            return {
                "gcode_state": "IDLE",
                "mc_percent": 0,
                "bed_temper": 25,
                "nozzle_temper": 25,
            }

    printer = RecordingPrinter()
    ctx = MagicMock()
    ctx.printer.return_value = printer
    service = StatusService(ctx=ctx)
    first = service.fetch(_args())
    second = service.fetch(_args())
    assert first.ok and second.ok
    assert printer.holds == 1
    assert printer.status_calls == 2
    assert ctx.printer.call_count == 1
    service.close()
    service.close()
    assert printer.releases == 1


def test_heater_views_show_targets_and_the_job_name():
    from bambu_cli.tui.services import job_name, temp_view

    snapshot = StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": "RUNNING",
            "mc_percent": 12,
            "nozzle_temper": 210,
            "nozzle_target_temper": 220,
            "bed_temper": 59,
            "bed_target_temper": 60,
            "gcode_file": "cube.gcode.3mf",
        },
    )
    nozzle = temp_view(snapshot, "nozzle_temper", "nozzle_target_temper")
    assert (nozzle.value, nozzle.caption) == ("210 °C", "heating to 220 °C")
    bed = temp_view(snapshot, "bed_temper", "bed_target_temper")
    assert (bed.value, bed.caption) == ("59 °C", "target 60 °C")
    assert job_name(snapshot) == "cube"


def test_job_view_names_the_job_and_survives_junk():
    from datetime import datetime

    from bambu_cli.tui.services import job_view, progress_percent

    snapshot = StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": "RUNNING",
            "mc_percent": "n/a",
            "mc_remaining_time": "soon",
            "gcode_file": "cube.gcode.3mf",
        },
    )
    view = job_view(snapshot, datetime(2026, 11, 6, 12, 0))
    assert view.name == "cube"
    assert view.lines[0] == "Time left unknown"
    assert progress_percent(snapshot) == 0  # a non-numeric percent is not a crash


def test_pipeline_and_monitor_services_build_their_own_collaborators():
    from bambu_cli.interactive.core import GoSteps as CoreGoSteps
    from bambu_cli.tui.services import MonitorService, PipelineService, StatusService

    assert isinstance(PipelineService()._get_steps(), CoreGoSteps)
    assert isinstance(MonitorService()._provider(), StatusService)


def test_pipeline_cleanup_tolerates_none_and_missing_dirs(tmp_path):
    from bambu_cli.interactive.core import WizardState, make_workdir
    from bambu_cli.tui.services import PipelineService

    service = PipelineService()
    service.cleanup(None)  # no state: nothing to do, no error
    service.cleanup_workdir(None)
    workdir = make_workdir(prefix="bambu-tui-test-")
    service.cleanup(WizardState(workdir=workdir))
    assert not os.path.exists(workdir)
    service.cleanup_workdir(workdir)  # already gone: still fine


def test_pressed_helper_falls_back_when_nothing_is_selected():
    from bambu_cli.tui.screens.prepare import _pressed

    class NoSelection:
        pressed_index = -1

    assert _pressed(NoSelection(), ["PLA", "PETG"]) == "PLA"
    assert _pressed(NoSelection(), ["draft", "standard"], default="standard") == "standard"


# ---------------------------------------------------------------------------
# Prepare-screen wiring
# ---------------------------------------------------------------------------


async def test_print_button_opens_the_confirm_modal(tmp_path):
    """The preview's button — not just the API — reaches the modal."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())

    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        # The prepare button, too, rather than only Enter in the source box.
        prepare.query_one("#prepare-button").press()
        await _settle(pilot)
        assert prepare.result is not None
        prepare.query_one("#print-button").press()
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        app.screen.query_one("#confirm-cancel").press()
        await _settle(pilot)


async def test_confirm_dismissed_without_an_outcome_returns_ownership(tmp_path):
    """Defensive path: a screen dismissal with no outcome destroys nothing."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())

    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        handed = prepare.take_result()
        printable = handed.state.printable_path
        prepare._confirm_closed(None)
        await _settle(pilot)
        assert prepare.result is handed
        assert os.path.exists(printable)


async def test_open_confirm_is_refused_without_a_prepared_file(tmp_path):
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.open_confirm()  # nothing prepared yet
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)


async def test_app_level_help_and_refresh_actions_are_idempotent(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus()
    app = PlateApp(_args(), _deps(status_provider=provider))
    async with app.run_test() as pilot:
        await _settle(pilot)
        before = provider.calls
        app.action_refresh()  # dashboard CAN refresh: delegated
        await _settle(pilot)
        assert provider.calls > before
        app.action_help()
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        app.action_help()  # already open: no second overlay
        await _settle(pilot)
        assert sum(isinstance(s, HelpScreen) for s in app.screen_stack) == 1


async def test_preflight_screen_quit_goes_through_the_app_guard(tmp_path):
    _install_ready_settings(tmp_path, printer_ip="0.0.0.0")
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        app.set_job_in_flight(True)
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.is_running is True  # the guard applies here too
        app.set_job_in_flight(False)
        await pilot.press("ctrl+q")
        await pilot.pause()
    assert app.is_running is False


async def test_monitor_worker_stops_when_the_screen_goes_away_mid_interval(tmp_path):
    """Leaving between polls ends the loop immediately, not after the interval."""
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 10)])
    app = PlateApp(_args(), _deps(status_provider=provider, poll_interval=30.0))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        while provider.calls == 0:
            await pilot.pause()
        await pilot.pause()
        await pilot.press("escape")
        # If the interruptible wait were a plain sleep, this would hang for 30s.
        await pilot.app.workers.wait_for_complete()
        assert isinstance(app.screen, DashboardScreen)


async def test_prepare_ignores_a_second_start_while_one_is_running(tmp_path):
    import threading

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    gate = threading.Event()
    started = threading.Event()

    def slow_slice(ns=None, **kwargs):
        started.set()
        gate.wait(10)
        return _sliced_3mf(ns.output)

    steps = GoSteps(download=Recorder(), slice=slow_slice)
    app = PlateApp(_args(), _deps(steps=steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            await pilot.press("ctrl+n")
            await _settle(pilot)
            prepare = app.screen
            prepare.query_one("#source-input", Input).value = str(stl)
            prepare.query_one("#source-input", Input).focus()
            await pilot.press("enter")
            while not started.is_set():
                await pilot.pause()
            workdir = prepare._workdir
            prepare.start_prepare()  # refused: one is already running
            await pilot.pause()
            assert prepare._workdir == workdir
            gate.set()
            await _settle(pilot)
            assert prepare.result is not None
    finally:
        gate.set()


async def test_help_is_refused_while_a_job_is_in_flight(tmp_path):
    """No overlay may cover the confirm modal while its job worker runs."""
    import threading

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    gate = threading.Event()
    started = threading.Event()

    def slow_job(ns=None, **kwargs):
        started.set()
        gate.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=slow_job)
    app = PlateApp(_args(), _deps(steps=steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            modal = await _prepared_modal(pilot, app, stl)
            modal.query_one("#confirm-print").press()
            while not started.is_set():
                await pilot.pause()
            assert modal.busy_with_job is True
            await pilot.press("f1")
            await pilot.pause()
            assert isinstance(app.screen, ConfirmModal), "help covered a modal mid-job"
            gate.set()
            await _settle(pilot)
            assert isinstance(app.screen, MonitorScreen)
    finally:
        gate.set()


async def test_job_outcome_lands_even_if_an_overlay_covers_the_modal(tmp_path):
    """Second layer: an overlay pushed over the modal cannot strand the result.

    Reproduces the verifier's scenario with the app-level guard bypassed (the
    help screen is pushed directly), so the modal's own repair path is what is
    under test.
    """
    import threading

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    gate = threading.Event()
    started = threading.Event()

    def slow_job(ns=None, **kwargs):
        started.set()
        gate.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=slow_job)
    app = PlateApp(_args(), _deps(steps=steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            modal = await _prepared_modal(pilot, app, stl)
            modal.query_one("#confirm-print").press()
            while not started.is_set():
                await pilot.pause()
            app.push_screen(HelpScreen())  # bypasses action_help's guard
            await pilot.pause()
            assert isinstance(app.screen, HelpScreen)
            gate.set()
            await _settle(pilot)
            # The outcome landed: overlay gone, modal gone, monitor open.
            assert not any(isinstance(s, HelpScreen) for s in app.screen_stack)
            assert not any(isinstance(s, ConfirmModal) for s in app.screen_stack)
            assert isinstance(app.screen, MonitorScreen)
    finally:
        gate.set()


async def test_upload_only_outcome_lands_from_under_an_overlay(tmp_path):
    """Same repair for upload-only: the prepare screen gets its message."""
    import threading

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    gate = threading.Event()
    started = threading.Event()

    def slow_job(ns=None, **kwargs):
        started.set()
        gate.wait(10)

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=slow_job)
    app = PlateApp(_args(), _deps(steps=steps))
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            modal = await _prepared_modal(pilot, app, stl)
            modal.query_one("#confirm-upload").press()
            while not started.is_set():
                await pilot.pause()
            app.push_screen(HelpScreen())
            await pilot.pause()
            gate.set()
            await _settle(pilot)
            assert isinstance(app.screen, PrepareScreen)
            assert "Uploaded" in _text(app.screen.query_one("#prepare-status", Static))
    finally:
        gate.set()


async def test_dashboard_shows_the_progress_bar_only_when_there_is_a_job(tmp_path):
    """A 0% bar on an idle or heating printer reads as a stalled print, so it stays hidden."""
    from bambu_cli.tui.widgets.job_hero import WideBar

    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("IDLE", 0), _snap("RUNNING", 42), _snap("PREPARE", 0), _snap("FINISH", 100)])
    app = PlateApp(_args(), _deps(status_provider=provider))
    async with app.run_test() as pilot:
        await _settle(pilot)
        bar = app.screen.query_one("#job-hero .hero-bar", WideBar)
        assert bar.display is False  # IDLE

        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert bar.display is True  # RUNNING
        assert bar.percent == 42

        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert bar.display is False  # PREPARE: heating, no progress yet

        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert bar.display is True  # FINISH shows the full bar
        assert bar.percent == 100


async def test_confirm_modal_says_what_it_is_about_to_print(tmp_path):
    """The riskiest dialog in the app must show more than a temp path."""
    _install_ready_settings(tmp_path)
    model = tmp_path / "cube.stl"
    model.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())
    app = PlateApp(_args(), _deps(steps=steps))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        prepare.query_one("#source-input", Input).value = str(model)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        prepare.open_confirm()
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        # The preview rows the prepare screen computed travel to the dialog.
        assert modal._rows, "confirm modal received no summary rows"
        assert modal.query_one("#confirm-body").border_title == "Confirm"
        # Rendered through a Rich grid, so assert on the labels reaching it.
        labels = [str(label) for label, _value in modal._rows]
        assert any("Model" in x for x in labels), labels


# ---------------------------------------------------------------------------
# WCAG 2.2 SC 2.1.4: no accidental exits or screen switches on single letters
# ---------------------------------------------------------------------------


def test_app_and_screens_have_no_single_character_bindings():
    """No app or screen-level BINDINGS may register a bare printable character."""
    from textual.binding import Binding

    from bambu_cli.tui.screens.orient import OrientScreen
    from bambu_cli.tui.screens.settings import SettingsScreen

    single_char_names = {"question_mark", "left_square_bracket", "right_square_bracket"}
    for node in (
        PlateApp,
        DashboardScreen,
        PrepareScreen,
        PreflightErrorScreen,
        ConfirmModal,
        MonitorScreen,
        HelpScreen,
        SettingsScreen,
        OrientScreen,
    ):
        for entry in node.BINDINGS:
            key_spec = entry.key if isinstance(entry, Binding) else entry[0]
            for key in (k.strip() for k in key_spec.split(",")):
                assert len(key) > 1 and key not in single_char_names, (
                    f"{node.__name__} binds bare character key {key!r}"
                )


async def test_single_letter_keys_on_non_text_controls_do_not_exit_or_switch_screens(tmp_path):
    """Pressing q, r, n, m, s, o, or ? on non-text controls keeps screen open and app running."""
    from bambu_cli.tui.screens.settings import SettingsScreen

    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())
    app = PlateApp(_args(), _deps(steps=steps))
    single_keys = ("q", "r", "n", "m", "s", "o", "question_mark")

    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        assert isinstance(prepare, PrepareScreen)

        for selector in ("#material-set", "#supports-check"):
            prepare.query_one(selector).focus()
            await pilot.pause()
            for key in single_keys:
                await pilot.press(key)
            await _settle(pilot)
            assert app.is_running is True
            assert app.screen is prepare

        # SettingsScreen: focus on #settings-apply
        prepare.action_settings()
        await _settle(pilot)
        settings = app.screen
        assert isinstance(settings, SettingsScreen)
        settings.query_one("#settings-apply").focus()
        await pilot.pause()
        for key in single_keys:
            await pilot.press(key)
        await _settle(pilot)
        assert app.is_running is True
        assert app.screen is settings
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is prepare

        # ConfirmModal: focus on #confirm-print
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        prepare.open_confirm()
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        modal.query_one("#confirm-print").focus()
        await pilot.pause()
        for key in single_keys:
            await pilot.press(key)
        await _settle(pilot)
        assert app.is_running is True
        assert app.screen is modal
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is prepare


async def test_non_dashboard_screens_ignore_leaked_navigation_and_quit_keys(tmp_path):
    """Navigation and bare quit keys on PrepareScreen, SettingsScreen, and OrientScreen do not push screens or quit."""
    from pathlib import Path

    from bambu_cli.tui.screens.orient import OrientScreen
    from bambu_cli.tui.screens.settings import SettingsScreen

    _install_ready_settings(tmp_path)
    cube = Path(__file__).parent / "fixtures" / "cube.stl"
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        assert isinstance(prepare, PrepareScreen)

        # PrepareScreen with focus on a non-input widget.
        prepare.query_one("#prepare-button").focus()
        stack_len = len(app.screen_stack)
        for key in ("n", "m", "r", "q", "ctrl+n", "ctrl+m", "ctrl+w", "ctrl+r"):
            await pilot.press(key)
            await pilot.pause()
            assert app.is_running is True, f"{key!r} quit from PrepareScreen"
            assert app.screen is prepare, f"{key!r} changed screen from PrepareScreen"
            assert len(app.screen_stack) == stack_len

        # SettingsScreen with focus on a non-input widget.
        prepare.action_settings()
        await _settle(pilot)
        settings = app.screen
        assert isinstance(settings, SettingsScreen)
        settings.query_one("#settings-apply").focus()
        stack_len = len(app.screen_stack)
        for key in ("n", "m", "r", "q", "ctrl+n", "ctrl+m", "ctrl+w", "ctrl+r"):
            await pilot.press(key)
            await pilot.pause()
            assert app.is_running is True, f"{key!r} quit from SettingsScreen"
            assert app.screen is settings, f"{key!r} changed screen from SettingsScreen"
            assert len(app.screen_stack) == stack_len
        # Programmatic action_new_print is also blocked because PrepareScreen is in screen_stack.
        app.action_new_print()
        await pilot.pause()
        assert app.screen is settings
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is prepare

        # OrientScreen with a real mesh fixture.
        prepare.query_one("#source-input", Input).value = str(cube)
        prepare.action_orient()
        await _settle(pilot)
        orient = app.screen
        assert isinstance(orient, OrientScreen)
        stack_len = len(app.screen_stack)
        for key in ("n", "m", "r", "q", "ctrl+n", "ctrl+m", "ctrl+w", "ctrl+r"):
            await pilot.press(key)
            await pilot.pause()
            assert app.is_running is True, f"{key!r} quit from OrientScreen"
            assert app.screen is orient, f"{key!r} changed screen from OrientScreen"
            assert len(app.screen_stack) == stack_len
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is prepare


async def test_help_screen_ignores_n_and_m_and_blocks_programmatic_pushes(tmp_path):
    """Pressing navigation keys or calling navigation actions over HelpScreen pushes nothing."""
    _install_ready_settings(tmp_path)
    app = PlateApp(_args(), _deps())
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        stack_len = len(app.screen_stack)

        for key in ("n", "m", "r", "ctrl+n", "ctrl+m", "ctrl+w", "ctrl+r"):
            await pilot.press(key)
            await pilot.pause()
            assert app.is_running is True
            assert isinstance(app.screen, HelpScreen), f"{key!r} pushed a screen over HelpScreen"
            assert len(app.screen_stack) == stack_len

        app.action_new_print()
        app.open_monitor()
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        assert len(app.screen_stack) == stack_len

        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)


async def test_monitor_suspends_polling_under_help_and_resumes_cleanly(tmp_path):
    """Covering MonitorScreen with HelpScreen stops _poll_worker and resumes with a fresh event."""
    import asyncio

    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 25)])
    app = PlateApp(_args(), _deps(status_provider=provider, poll_interval=0.01))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await pilot.pause()
        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        while monitor.polls < 1:
            await pilot.pause()
        first_stop = monitor._stop
        assert first_stop is not None

        # Push HelpScreen over MonitorScreen: polling must stop promptly.
        await pilot.press("f1")
        await pilot.pause()
        assert isinstance(app.screen, HelpScreen)
        await pilot.app.workers.wait_for_complete()
        assert first_stop.is_set() is True
        assert monitor._stop is None

        calls_while_suspended = provider.calls
        await asyncio.sleep(0.05)
        await pilot.pause()
        assert provider.calls == calls_while_suspended, "monitor kept polling while suspended"

        # Closing HelpScreen resumes polling with a fresh stop Event and no duplicate workers.
        await pilot.press("escape")
        await pilot.pause()
        assert app.screen is monitor
        assert monitor._stop is not None
        assert monitor._stop is not first_stop
        active_monitor_workers = [w for w in app.workers if w.group == "job-monitor" and not w.is_finished]
        assert len(active_monitor_workers) <= 1

        for _ in range(50):
            if provider.calls > calls_while_suspended:
                break
            await asyncio.sleep(0.01)
            await pilot.pause()
        assert provider.calls > calls_while_suspended, "monitor did not resume polling after HelpScreen closed"


async def test_monitor_does_not_restart_polling_after_help_when_finished(tmp_path):
    """Once a print reaches a terminal state, closing HelpScreen must not restart polling."""
    import asyncio

    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("FINISH", 100)])
    app = PlateApp(_args(), _deps(status_provider=provider, poll_interval=0.01))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await pilot.pause()
        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        while not monitor.finished:
            await pilot.pause()
        await pilot.app.workers.wait_for_complete()
        settled = provider.calls

        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is monitor
        await asyncio.sleep(0.05)
        await pilot.pause()
        assert provider.calls == settled
        assert monitor._stop is None


async def test_help_screen_fits_80x24_and_scopes_q_accurately(tmp_path):
    """Help overlay fits 80x24 without scrolling and documents modifier/function keys accurately."""
    _install_ready_settings(tmp_path)
    sections = {name: [key for key, _desc in rows] for name, rows in HELP_ROWS}
    assert "q" not in sections["Anywhere"]
    assert {"f1", "ctrl+g", "ctrl+q"} <= set(sections["Anywhere"])
    assert {"ctrl+r", "ctrl+n", "ctrl+w"} <= set(sections["Dashboard"])
    assert "ctrl+s" in sections["Settings, confirm, monitor"]

    app = PlateApp(_args(), _deps())
    async with app.run_test(size=_SMALL) as pilot:
        await _settle(pilot)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        assert app.screen.query_one("#help-body").max_scroll_y == 0


def _rendered_cells(app: PlateApp) -> list[tuple[str, object]]:
    """Capture the rendered (text, style) segments of the active screen."""
    screen = app.screen
    strips = screen._compositor.render_strips()
    return [(seg.text, seg.style) for strip in strips for seg in strip]


@pytest.mark.parametrize("theme_name", ["platecli", "platecli-light"])
async def test_readonly_scroll_focus_visible_and_zero_shift_both_themes(tmp_path, monkeypatch, theme_name):
    """All 4 read-only screens use ReadOnlyScroll with visible, zero-shift :focus styling in both themes."""
    from textual.containers import VerticalScroll

    from bambu_cli.tui.form_focus import ReadOnlyScroll

    assert issubclass(ReadOnlyScroll, VerticalScroll)
    assert ReadOnlyScroll.can_focus is True

    monkeypatch.setenv("TEXTUAL_THEME", theme_name)
    _install_ready_settings(tmp_path)

    provider = ScriptedStatus([_snap("RUNNING", 50)])
    app = PlateApp(_args(), _deps(status_provider=provider))
    async with app.run_test(size=_SMALL) as pilot:
        await _settle(pilot)
        assert app.theme == theme_name

        async def _assert_focus_indicator(scroll_id: str, child_id: str, *, is_modal: bool = False) -> ReadOnlyScroll:
            scroll = app.screen.query_one(scroll_id, ReadOnlyScroll)
            assert scroll.can_focus is True
            child = app.screen.query_one(child_id)

            app.set_focus(None)
            await pilot.pause()
            unfocused_cells = _rendered_cells(app)
            unfocused_region = child.region

            scroll.focus()
            await pilot.pause()
            assert app.focused is scroll
            focused_cells = _rendered_cells(app)
            focused_region = child.region

            assert focused_cells != unfocused_cells, f"{scroll_id} showed no visual focus change in {theme_name}"
            assert focused_region.x == unfocused_region.x, f"{scroll_id} shifted horizontally in {theme_name}"
            assert focused_region.width == unfocused_region.width, f"{scroll_id} changed content width in {theme_name}"

            if is_modal:
                assert scroll.styles.border_top[0] == "heavy"
                assert scroll.styles.border_left[0] == "heavy"
            else:
                assert scroll.styles.border_left[0] == "thick"
                assert scroll.styles.border_top[0] in ("", "none")
                assert scroll.styles.border_bottom[0] in ("", "none")
            return scroll

        # 1. DashboardScreen
        assert isinstance(app.screen, DashboardScreen)
        await _assert_focus_indicator("#dashboard-body", "#job-hero")
        footer_top = app.screen.size.height - 1
        for part in ("#job-hero", "#temps", "#ams-panel"):
            assert app.screen.query_one(part).region.bottom <= footer_top, part

        # 2. HelpScreen
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        help_scroll = await _assert_focus_indicator("#help-body", "#help-keys", is_modal=True)
        assert help_scroll.outer_size.width <= 80
        assert help_scroll.max_scroll_y == 0
        await pilot.press("escape")
        await _settle(pilot)

        # 3. MonitorScreen
        app.push_screen(
            MonitorScreen(_args(), _deps(status_provider=ScriptedStatus([_snap("RUNNING", 50), _snap("FINISH", 100)])))
        )
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        await _assert_focus_indicator("#monitor-body", "#monitor-title")
        await pilot.press("escape")
        await _settle(pilot)

        # 4. PreflightErrorScreen
        app.push_screen(PreflightErrorScreen("Printer IP is not configured."))
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        await _assert_focus_indicator("#preflight-body", "#preflight-title")
        await pilot.press("escape")
        await _settle(pilot)


async def test_readonly_scroll_keyboard_scrolling_all_screens(tmp_path):
    """Focused ReadOnlyScroll responds to Down, Up, PageDown, and PageUp on all 4 screens."""
    from bambu_cli.tui.form_focus import ReadOnlyScroll

    _install_ready_settings(tmp_path)
    long_problem = "\n".join(f"Problem detail line {i}" for i in range(1, 25))

    app = PlateApp(_args(), _deps(status_provider=ScriptedStatus([_snap("RUNNING", 50)])))
    # Short viewport so every read-only screen overflows vertically.
    async with app.run_test(size=(80, 12)) as pilot:
        await _settle(pilot)

        async def _assert_keyboard_scroll(scroll_id: str) -> None:
            scroll = app.screen.query_one(scroll_id, ReadOnlyScroll)
            assert scroll.max_scroll_y > 0, f"{scroll_id} did not overflow at 80x12"
            scroll.scroll_home(animate=False)
            scroll.focus()
            await pilot.pause()
            assert scroll.scroll_y == 0

            await pilot.press("down")
            await pilot.pause()
            after_down = scroll.scroll_y
            assert after_down > 0, f"{scroll_id} did not scroll down"

            await pilot.press("pagedown")
            await pilot.pause()
            after_pagedown = scroll.scroll_y
            assert after_pagedown >= after_down, f"{scroll_id} did not scroll pagedown"

            await pilot.press("up")
            await pilot.pause()
            after_up = scroll.scroll_y
            assert after_up < after_pagedown, f"{scroll_id} did not scroll up"

            await pilot.press("pageup")
            await pilot.pause()
            assert scroll.scroll_y < after_up or scroll.scroll_y == 0, f"{scroll_id} did not scroll pageup"

        # 1. DashboardScreen
        assert isinstance(app.screen, DashboardScreen)
        await _assert_keyboard_scroll("#dashboard-body")

        # 2. HelpScreen
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await _assert_keyboard_scroll("#help-body")
        await pilot.press("escape")
        await _settle(pilot)

        # 3. MonitorScreen
        app.push_screen(
            MonitorScreen(_args(), _deps(status_provider=ScriptedStatus([_snap("RUNNING", 50), _snap("FINISH", 100)])))
        )
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        await _assert_keyboard_scroll("#monitor-body")
        await pilot.press("escape")
        await _settle(pilot)

        # 4. PreflightErrorScreen
        app.push_screen(PreflightErrorScreen(long_problem))
        await _settle(pilot)
        assert isinstance(app.screen, PreflightErrorScreen)
        await _assert_keyboard_scroll("#preflight-body")
        await pilot.press("escape")
        await _settle(pilot)


def test_busy_status_formatters_and_unmounted_guards():
    from bambu_cli.tui.widgets.busy import BusyStatus, format_elapsed, format_stage_label

    assert format_stage_label("", None) == "Working…"
    assert format_stage_label("Slicing...", 150) == "Slicing... 100%"
    assert format_stage_label("Uploading", -10) == "Uploading… 0%"
    assert format_elapsed(-3) == "0s"
    assert format_elapsed(59) == "59s"
    assert format_elapsed(65) == "1m 05s"

    # Calling lifecycle methods before mounting must not crash or create timers.
    busy = BusyStatus()
    busy._tick_elapsed()
    busy.start("Preparing", percent=25, detail="cube.stl")
    assert busy._timer is None
    assert busy._percent == 25
    busy.update_progress("Slicing", percent=75)
    assert busy.has_class("shown")
    assert busy._percent == 75
    busy.stop()
    assert not busy.has_class("shown")
    assert busy._percent is None


async def test_busy_status_lifecycle_progress_tick_and_unmount_stops_timer():
    from textual.app import App

    from bambu_cli.tui.widgets.busy import BusyStatus
    from bambu_cli.tui.widgets.job_hero import WideBar

    class Host(App):
        def compose(self):
            yield BusyStatus(id="busy")

    app = Host()
    async with app.run_test() as pilot:
        await pilot.pause()
        busy = app.query_one("#busy", BusyStatus)
        bar = busy.query_one(".busy-bar", WideBar)
        assert bar.display is False

        # update_progress before start activates the shown class and renders bar + percentage.
        busy.update_progress("Downloading", percent=40)
        assert busy.has_class("shown")
        assert _text(busy.query_one(".busy-label", Static)) == "Downloading… 40%"
        assert bar.display is True
        assert bar.percent == 40

        # start resets elapsed clock and installs a periodic timer.
        busy.start("Slicing", percent=15)
        timer = busy._timer
        assert timer is not None
        assert _text(busy.query_one(".busy-label", Static)) == "Slicing… 15%"
        assert _text(busy.query_one(".busy-elapsed", Static)) == "0s"

        assert busy._started_at is not None
        busy._started_at -= 65.0
        busy._tick_elapsed()
        assert _text(busy.query_one(".busy-elapsed", Static)) == "1m 05s"

        busy.stop()
        assert busy._timer is None
        assert not busy.has_class("shown")
        assert _text(busy.query_one(".busy-label", Static)) == ""
        assert _text(busy.query_one(".busy-elapsed", Static)) == ""
        assert bar.display is False
        assert bar.percent == 0

        # Unmounting while active must stop the interval timer cleanly.
        busy.start("Uploading")
        active_timer = busy._timer
        assert active_timer is not None
        await busy.remove()
        await pilot.pause()
        assert busy._timer is None


def test_half_blocks_zero_width_image_and_unmounted_model_view():
    from textual._context import NoActiveAppError

    from bambu_cli.mesh.geometry import rotation_about
    from bambu_cli.mesh.render import BACKGROUND, Image
    from bambu_cli.tui.widgets.model_view import ModelView, _ModelSpec, half_blocks
    from tests.mesh_shapes import box

    assert half_blocks(Image.blank(0, 2)).plain == ""
    assert half_blocks(Image.blank(0, 4)).plain == "\n"

    view = ModelView()
    # Unmounted redraw / theme / resize guards must return without touching content.
    view.redraw()
    view._redraw_for_theme()
    view._redraw_if_resized()
    assert view._render_spec is None

    mesh = box(10, 10, 10)
    rot = rotation_about("z", 0)
    # Without an active app, Static.update / backdrop lookup fails cleanly, while the unmounted
    # redraw guards with a stored _ModelSpec return early before touching self.app.
    with pytest.raises(NoActiveAppError):
        view.show_model(mesh, rot, size=(10, 5), backdrop=BACKGROUND)
    assert view._render_spec == _ModelSpec(mesh=mesh, rotation=rot)

    with pytest.raises(NoActiveAppError):
        view.show_views(mesh, rot, size=(16, 6), backdrop=BACKGROUND)
    assert view._render_spec is not None
    assert view._render_spec.views is not None

    view._rendered_size = (16, 6)
    view.redraw()
    view._redraw_for_theme()
    view._redraw_if_resized()
    assert view._rendered_size == (16, 6)


async def test_model_view_resize_theme_switch_and_update_clears_spec():
    from textual.app import App

    from bambu_cli.mesh.geometry import rotation_about
    from bambu_cli.mesh.render import BACKGROUND
    from bambu_cli.tui.theme import THEMES
    from bambu_cli.tui.widgets.model_view import ModelView
    from tests.mesh_shapes import box

    class Host(App):
        DEFAULT_CSS = """
        Screen { layout: vertical; }
        #main { width: 1fr; height: 1fr; }
        #tiny { width: 1; height: 1; }
        """

        def compose(self):
            yield ModelView(id="main")
            yield ModelView(id="tiny")

    app = Host()
    for theme in THEMES:
        app.register_theme(theme)
    app.theme = "platecli"

    mesh = box(16, 16, 10)
    rot = rotation_about("z", 0)

    async with app.run_test(size=(60, 20)) as pilot:
        await pilot.pause()
        main = app.query_one("#main", ModelView)
        tiny = app.query_one("#tiny", ModelView)

        # Tiny 1x1 widget refuses to redraw (columns < 2).
        tiny.show_model(mesh, rot, size=(4, 2), backdrop=BACKGROUND)
        before_tiny = tiny.content
        tiny.redraw()
        assert tiny.content is before_tiny

        initial_size = main.cell_size()
        assert initial_size[0] >= 20 and initial_size[1] >= 10
        main.show_model(mesh, rot)
        await pilot.pause()
        assert main._rendered_size == initial_size
        assert main._rendered_backdrop == BACKGROUND

        # Terminal resize schedules _redraw_if_resized -> redraw() with new dimensions.
        await pilot.resize_terminal(80, 28)
        await pilot.pause()
        await pilot.pause()
        resized = main.cell_size()
        assert resized != initial_size
        assert main._rendered_size == resized

        # Re-running _redraw_if_resized at the same size is a no-op.
        same_content = main.content
        main._redraw_if_resized()
        assert main.content is same_content

        # Theme switch redraws with light backdrop; switching to another dark theme with matching backdrop is a no-op.
        app.theme = "platecli-light"
        await pilot.pause()
        await pilot.pause()
        light_bg = main.backdrop()
        assert main._rendered_backdrop == light_bg
        assert min(light_bg) > 200

        app.theme = "platecli"
        await pilot.pause()
        await pilot.pause()
        assert main._rendered_backdrop == BACKGROUND
        main._redraw_for_theme()

        # show_views followed by resize also redraws multi-view captions.
        main.show_views(mesh, rot)
        await pilot.pause()
        await pilot.resize_terminal(64, 22)
        await pilot.pause()
        await pilot.pause()
        assert main._rendered_size == main.cell_size()
        assert "from above" in main.content.plain

        # update() clears the stored render spec so later theme switches or resizes do not overwrite it.
        main.update("No preview available")
        assert main._render_spec is None
        assert main._rendered_size is None
        assert main._rendered_backdrop is None
        app.theme = "platecli-light"
        await pilot.resize_terminal(72, 24)
        await pilot.pause()
        await pilot.pause()
        main.redraw()
        main._redraw_for_theme()
        main._redraw_if_resized()
        assert _text(main) == "No preview available"
