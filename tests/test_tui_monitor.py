"""Pilot tests for the live job monitor + the full sim end-to-end flow.

The poll interval is injected (0.01 s) so nothing sleeps; statuses are scripted
snapshots, never a real printer. The end-to-end case walks the whole plan §7
acceptance path: dashboard → n → source/presets → prepare → confirm → monitor →
FINISH.
"""

from __future__ import annotations

import argparse
import os
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual.widgets import Input, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.confirm import ConfirmModal  # noqa: E402
from bambu_cli.tui.screens.dashboard import DashboardScreen  # noqa: E402
from bambu_cli.tui.screens.monitor import MonitorScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from bambu_cli.tui.services import MonitorService, MonitorWatchState, StatusSnapshot  # noqa: E402
from bambu_cli.tui.widgets.job_hero import JobHero  # noqa: E402
from bambu_cli.tui.widgets.topbar import TopBar  # noqa: E402
from tests.tui_text import tree_text, widget_text  # noqa: E402


def _snap(state, percent, layer=0, total=100, remaining=0, wifi_signal=None):
    raw = {
        "gcode_state": state,
        "mc_percent": percent,
        "layer_num": layer,
        "total_layer_num": total,
        "mc_remaining_time": remaining,
        "nozzle_temper": 220,
        "bed_temper": 60,
    }
    if wifi_signal is not None:
        raw["wifi_signal"] = wifi_signal
    return StatusSnapshot(
        ok=True,
        raw=raw,
        ams={"units": []},
    )


class ScriptedStatus:
    """Replays scripted snapshots and counts every fetch."""

    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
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
    _context.set_current(RuntimeContext(settings=settings, simulation=bool(overrides.get("_sim"))))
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
            '<?xml version="1.0"?><config>'
            '<metadata key="prediction" value="6120"/>'
            '<metadata key="weight" value="13.05"/>'
            "</config>",
        )
    return str(p)


def _slicer_into_workdir(ns=None, **kwargs):
    return _sliced_3mf(ns.output)


async def _settle(pilot):
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


async def _pump(pilot, times=10, delay=0.02):
    """Give the poll worker real (short) wall time without waiting on workers."""
    import asyncio

    for _ in range(times):
        await pilot.pause()
        await asyncio.sleep(delay)


async def _wait_until(condition, pilot, timeout=5.0):
    import asyncio

    deadline = asyncio.get_event_loop().time() + timeout
    while not condition():
        assert asyncio.get_event_loop().time() < deadline, "condition never became true"
        await pilot.pause()
        await asyncio.sleep(0.01)


def _text(widget) -> str:
    return widget_text(widget)


# --- MonitorService unit level (no pilot) ----------------------------------


def test_monitor_terminal_states_match_the_cli_monitor():
    from bambu_cli.protocols.mqtt import TERMINAL_GCODE_STATES
    from bambu_cli.tui.services import terminal_gcode_states

    assert terminal_gcode_states() is TERMINAL_GCODE_STATES
    assert set(TERMINAL_GCODE_STATES) == {"FINISH", "FAILED", "STOP", "IDLE"}


def test_monitor_service_is_terminal():
    service = MonitorService(ScriptedStatus([_snap("RUNNING", 10)]))
    assert service.is_terminal(_snap("RUNNING", 10)) is False
    assert service.is_terminal(_snap("FINISH", 100)) is True
    assert service.is_terminal(_snap("FAILED", 50)) is True
    # An unreadable status is never terminal: we keep watching instead of
    # declaring a print finished because MQTT hiccuped.
    assert service.is_terminal(StatusSnapshot(ok=False, error="timeout")) is False


def test_job_view_and_formatting():
    from datetime import datetime

    from bambu_cli.tui.services import format_remaining, job_view, progress_percent

    now = datetime(2026, 11, 6, 12, 0)
    view = job_view(_snap("RUNNING", 42, layer=21, total=100, remaining=95), now)
    assert view.badge.label == "Printing"
    assert view.percent == 42
    assert view.lines[0] == "1h 35m left · done about 13:35"
    assert view.lines[1] == "Layer 21 of 100"
    assert format_remaining(None) == "—"
    assert format_remaining(-1) == "—"
    assert format_remaining(7) == "7m"
    assert progress_percent(_snap("RUNNING", 200)) == 100
    assert progress_percent(StatusSnapshot(ok=False, error="x")) == 0
    offline = job_view(StatusSnapshot(ok=False, error="boom"), now)
    assert offline.percent is None
    assert offline.lines == ("Can't reach the printer", "boom")


# --- pilot -----------------------------------------------------------------


def _deps(monitor_provider, **kwargs):
    """Deps whose MONITOR polls ``monitor_provider``.

    The dashboard keeps its own provider so the monitor's poll count is not
    polluted by the dashboard's periodic refresh.
    """
    kwargs.setdefault("poll_interval", 0.01)
    return TuiDeps(
        status_provider=ScriptedStatus([_snap("IDLE", 0)]),
        monitor_service=MonitorService(monitor_provider),
        **kwargs,
    )


async def test_monitor_progresses_and_stops_on_terminal_state(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 10, layer=5), _snap("RUNNING", 60, layer=60), _snap("FINISH", 100)])
    app = PlateApp(_args(), _deps(provider))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await pilot.pause()
        screen = app.screen
        assert isinstance(screen, MonitorScreen)
        # Deliberately NOT waiting on the worker here: a monitor that never
        # stops polling must fail this test, not hang it.
        await _wait_until(lambda: screen.finished, pilot)
        text = tree_text(screen.query_one("#job-progress", JobHero))
        assert "Finished" in text
        assert "100%" in text
        assert "Finished: this job is over" in _text(screen.query_one("#monitor-hint", Static))
        # Polling STOPPED at the terminal state: no further fetches happen even
        # after many more poll intervals' worth of wall time.
        settled = provider.calls
        await _pump(pilot)
        assert provider.calls == settled
        # And it really did poll three times (RUNNING, RUNNING, FINISH).
        assert settled == 3


async def test_escape_detaches_without_stopping_anything(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 10)])
    stop = Recorder()
    app = PlateApp(_args(), _deps(provider, steps=GoSteps(job=stop)))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await pilot.pause()
        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        await pilot.press("escape")
        await pilot.pause()
        assert isinstance(app.screen, DashboardScreen)
        # The poll loop is cancelled...
        await pilot.app.workers.wait_for_complete()
        detached = provider.calls
        await _pump(pilot)
        assert provider.calls == detached
    # ...and nothing was sent to the printer to stop the print.
    assert stop.calls == []


async def test_monitor_survives_an_unreadable_status(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([StatusSnapshot(ok=False, error="Printer unreachable (timeout)."), _snap("FINISH", 100)])
    app = PlateApp(_args(), _deps(provider))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await pilot.pause()
        screen = app.screen
        # It kept polling past the unreadable status instead of calling the job
        # finished, and only stopped once a real terminal state arrived.
        await _wait_until(lambda: screen.finished, pilot)
        assert provider.calls == 2


async def test_m_does_not_stack_monitor_screens(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("FINISH", 100)])
    app = PlateApp(_args(), _deps(provider))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _settle(pilot)
        assert sum(isinstance(s, MonitorScreen) for s in app.screen_stack) == 1


async def test_full_sim_end_to_end_dashboard_to_finish(tmp_path):
    """Plan §7 acceptance: dashboard → n → presets → prepare → confirm → FINISH."""
    _install_ready_settings(tmp_path)
    model = tmp_path / "cube.stl"
    model.write_text("solid cube\nendsolid cube\n", encoding="utf-8")

    job = Recorder()
    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=job)
    provider = ScriptedStatus([_snap("RUNNING", 5, layer=1), _snap("FINISH", 100, layer=100)])
    deps = TuiDeps(
        status_provider=provider,
        steps=steps,
        ams_detector=lambda args: "PLA",
        poll_interval=0.01,
    )

    app = PlateApp(_args(sim=True), deps)
    async with app.run_test() as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        assert isinstance(prepare, PrepareScreen)
        assert prepare.selected_material() == "PLA"  # AMS detection drove it
        prepare.query_one("#quality-fine").value = True
        prepare.query_one("#supports-check").value = True
        prepare.query_one("#source-input", Input).value = str(model)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        assert "cube.stl" in _text(prepare.query_one("#preview", Static))

        prepare.open_confirm()
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        modal.query_one("#confirm-print").press()
        await _settle(pilot)

        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        assert monitor.finished is True
        assert "Finished" in tree_text(monitor.query_one("#job-progress", JobHero))

        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)

    # One job, started deliberately, on the sliced file, carrying --sim through.
    assert len(job.calls) == 1
    assert job.calls[0].confirm is True
    assert job.calls[0].sim is True
    assert job.calls[0].source.endswith(".gcode.3mf")
    # The temp workdir did not survive the run.
    assert not os.path.exists(os.path.dirname(job.calls[0].source))


# --- MonitorWatchState unit tests -------------------------------------------


def test_watch_state_manual_launch_stops_on_first_terminal():
    watch = MonitorWatchState(expect_start=False)
    assert watch.phase == "active"
    assert watch.observe(StatusSnapshot(ok=False, error="timeout")) == "active"
    assert watch.observe(_snap("RUNNING", 10)) == "active"
    assert watch.stopped is False
    assert watch.observe(_snap("IDLE", 0)) == "finished"
    assert watch.stopped is True


def test_watch_state_startup_grace_ignores_stale_states_until_active():
    watch = MonitorWatchState(expect_start=True, startup_grace_polls=3)
    assert watch.phase == "waiting_for_start"
    assert watch.observe(_snap("IDLE", 0)) == "waiting_for_start"
    # Unreadable polls do not consume startup grace or terminate.
    assert watch.observe(StatusSnapshot(ok=False, error="hiccup")) == "waiting_for_start"
    assert watch.observe(_snap("FINISH", 100)) == "waiting_for_start"
    assert watch.observe(_snap("PREPARE", 0)) == "active"
    assert watch.observe(_snap("RUNNING", 40)) == "active"
    assert watch.observe(_snap("FINISH", 100)) == "finished"
    assert watch.stopped is True


def test_watch_state_startup_grace_expires_to_start_timed_out():
    watch = MonitorWatchState(expect_start=True, startup_grace_polls=3)
    assert watch.observe(_snap("IDLE", 0)) == "waiting_for_start"
    assert watch.observe(_snap("IDLE", 0)) == "waiting_for_start"
    assert watch.observe(_snap("FINISH", 100)) == "start_timed_out"
    assert watch.stopped is True
    # Subsequent polls while stopped stay stopped until reset.
    assert watch.observe(_snap("RUNNING", 10)) == "start_timed_out"


def test_watch_state_startup_grace_stops_immediately_on_failed_or_stop():
    for state in ("FAILED", "STOP"):
        watch = MonitorWatchState(expect_start=True, startup_grace_polls=5)
        assert watch.observe(_snap(state, 0)) == "finished"
        assert watch.stopped is True


def test_watch_state_reset_for_refresh():
    timed_out = MonitorWatchState(expect_start=True, startup_grace_polls=1)
    assert timed_out.observe(_snap("IDLE", 0)) == "start_timed_out"
    timed_out.reset_for_refresh()
    assert timed_out.phase == "waiting_for_start"
    assert timed_out.stale_polls == 0
    assert timed_out.stopped is False

    finished = MonitorWatchState(expect_start=False)
    assert finished.observe(_snap("FINISH", 100)) == "finished"
    finished.reset_for_refresh()
    assert finished.phase == "active"
    assert finished.stopped is False


# --- startup grace, refresh, and telemetry pilot tests ----------------------


async def test_post_print_monitor_stays_active_through_stale_idle_until_final_finish(tmp_path):
    """Post-print launch ignores initial IDLE polls and stops only on final FINISH."""
    _install_ready_settings(tmp_path)
    model = tmp_path / "cube.stl"
    model.write_text("solid cube\nendsolid cube\n", encoding="utf-8")

    steps = GoSteps(download=Recorder(), slice=_slicer_into_workdir, job=Recorder())
    monitor_provider = ScriptedStatus(
        [
            _snap("IDLE", 0),
            _snap("IDLE", 0),
            _snap("PREPARE", 0),
            _snap("RUNNING", 50, layer=50),
            _snap("FINISH", 100, layer=100),
        ]
    )
    app = PlateApp(
        _args(sim=True),
        _deps(monitor_provider, steps=steps, ams_detector=lambda args: "PLA", startup_grace_polls=3),
    )
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        prepare = app.screen
        assert isinstance(prepare, PrepareScreen)
        prepare.query_one("#source-input", Input).value = str(model)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        prepare.open_confirm()
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ConfirmModal)
        modal.query_one("#confirm-print").press()
        await _settle(pilot)

        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        assert monitor.finished is True
        assert monitor.watch_phase == "finished"
        assert monitor_provider.calls == 5
        assert "Finished: this job is over" in _text(monitor.query_one("#monitor-hint", Static))


@pytest.mark.parametrize("stale_state", ["IDLE", "FINISH"])
async def test_post_print_monitor_grace_expiry_shows_non_misleading_hint(tmp_path, stale_state):
    """If no active state arrives within startup grace, pause cleanly without claiming job is over."""
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap(stale_state, 0)])
    app = PlateApp(_args(), _deps(provider, startup_grace_polls=3))
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.open_monitor(expect_start=True)
        await _settle(pilot)

        screen = app.screen
        assert isinstance(screen, MonitorScreen)
        assert screen.finished is True
        assert screen.watch_phase == "start_timed_out"
        assert provider.calls == 3

        hint = _text(screen.query_one("#monitor-hint", Static))
        assert "this job is over" not in hint
        assert "No active job reported yet" in hint
        assert "press ctrl+r to check again" in hint

        settled = provider.calls
        await _pump(pilot)
        assert provider.calls == settled


async def test_monitor_refresh_wakes_active_wait_and_restarts_after_stop(tmp_path):
    """Pressing r wakes an active poll wait immediately and restarts polling after stop."""
    _install_ready_settings(tmp_path)
    snapshots = [_snap("RUNNING", 10), _snap("RUNNING", 55), _snap("FINISH", 100)]

    class MutableStatus:
        def __init__(self, items):
            self.items = items
            self.calls = 0

        def fetch(self, args):
            self.calls += 1
            return self.items[min(self.calls - 1, len(self.items) - 1)]

    provider = MutableStatus(snapshots)
    # Long poll interval proves r wakes the wait immediately rather than sleeping 30s.
    app = PlateApp(_args(), _deps(provider, poll_interval=30.0))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _wait_until(lambda: provider.calls == 1, pilot)
        screen = app.screen
        assert isinstance(screen, MonitorScreen)
        assert screen.finished is False

        # Wake active wait immediately -> poll #2 (RUNNING 55%).
        await pilot.press("ctrl+r")
        await _wait_until(lambda: provider.calls == 2, pilot)
        assert "55%" in tree_text(screen.query_one("#job-progress", JobHero))

        # Wake active wait again -> poll #3 (FINISH 100%), polling stops.
        await pilot.press("ctrl+r")
        await _wait_until(lambda: screen.finished, pilot)
        await pilot.app.workers.wait_for_complete()
        assert provider.calls == 3
        assert screen.watch_phase == "finished"

        # Now press ctrl+r AFTER polling stopped: restarts polling and picks up new snapshots.
        snapshots.extend([_snap("RUNNING", 20), _snap("FINISH", 100)])
        await pilot.press("ctrl+r")
        await _wait_until(lambda: provider.calls == 4, pilot)
        assert screen.finished is False
        assert "20%" in tree_text(screen.query_one("#job-progress", JobHero))

        await pilot.press("ctrl+r")
        await _wait_until(lambda: screen.finished, pilot)
        assert provider.calls == 5


async def test_monitor_refresh_after_startup_timeout_picks_up_active_job(tmp_path):
    """Pressing r after start_timed_out restarts polling and tracks a job that begins."""
    _install_ready_settings(tmp_path)
    snapshots = [_snap("IDLE", 0), _snap("IDLE", 0)]

    class MutableStatus:
        def __init__(self, items):
            self.items = items
            self.calls = 0

        def fetch(self, args):
            self.calls += 1
            return self.items[min(self.calls - 1, len(self.items) - 1)]

    provider = MutableStatus(snapshots)
    app = PlateApp(_args(), _deps(provider, startup_grace_polls=2))
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.open_monitor(expect_start=True)
        await _settle(pilot)

        screen = app.screen
        assert isinstance(screen, MonitorScreen)
        assert screen.watch_phase == "start_timed_out"
        assert provider.calls == 2

        snapshots.extend([_snap("RUNNING", 30), _snap("FINISH", 100)])
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert screen.watch_phase == "finished"
        assert screen.finished is True
        assert provider.calls == 4
        assert "Finished: this job is over" in _text(screen.query_one("#monitor-hint", Static))


async def test_monitor_displays_wifi_signal_and_updated_timestamp(tmp_path):
    """MonitorScreen shows Wi-Fi signal in TopBar and updated HH:MM:SS / retry in JobHero."""
    from datetime import datetime

    _install_ready_settings(tmp_path)
    provider = ScriptedStatus(
        [
            StatusSnapshot(ok=False, error="Printer unreachable (timeout)."),
            _snap("FINISH", 100, wifi_signal="-48dBm"),
        ]
    )
    app = PlateApp(_args(), _deps(provider, poll_interval=30.0))
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _wait_until(lambda: provider.calls == 1, pilot)
        screen = app.screen
        assert isinstance(screen, MonitorScreen)
        screen.clock = lambda: datetime(2026, 11, 6, 14, 32, 5)

        hero = screen.query_one("#job-progress", JobHero)
        assert str(hero.border_subtitle) == "press ctrl+r to retry"

        await pilot.press("ctrl+r")
        await _wait_until(lambda: screen.finished, pilot)
        assert "Wi-Fi -48 dBm" in tree_text(screen.query_one("#topbar", TopBar))
        assert str(hero.border_subtitle) == "updated 14:32:05"


def test_monitor_service_caches_default_status_provider_and_closes_cleanly(monkeypatch):
    import bambu_cli.tui.services as tui_services

    instances = []

    class FakeStatusService:
        def __init__(self):
            self.fetches = 0
            self.closes = 0
            instances.append(self)

        def fetch(self, args):
            self.fetches += 1
            return _snap("RUNNING", 10 * self.fetches)

        def close(self):
            self.closes += 1

    monkeypatch.setattr(tui_services, "StatusService", FakeStatusService)

    owned = MonitorService()
    for _ in range(3):
        snap = owned.poll(_args())
        assert snap.ok is True
    assert len(instances) == 1
    assert instances[0].fetches == 3

    owned.close()
    owned.close()  # idempotent
    assert instances[0].closes == 1

    # An externally injected provider is NOT owned and must not be closed by MonitorService.close().
    external = FakeStatusService()
    unowned = MonitorService(external)
    unowned.poll(_args())
    unowned.close()
    assert external.closes == 0


async def test_monitor_screen_unmount_closes_owned_monitor_service(tmp_path, monkeypatch):
    import bambu_cli.tui.services as tui_services

    _install_ready_settings(tmp_path)
    created = []

    class FakeStatusService:
        def __init__(self):
            self.fetches = 0
            self.closes = 0
            created.append(self)

        def fetch(self, args):
            self.fetches += 1
            return _snap("FINISH", 100)

        def close(self):
            self.closes += 1

    monkeypatch.setattr(tui_services, "StatusService", FakeStatusService)

    monitor_service = MonitorService()
    deps = TuiDeps(
        status_provider=ScriptedStatus([_snap("IDLE", 0)]),
        monitor_service=monitor_service,
        poll_interval=0.01,
    )
    app = PlateApp(_args(), deps)
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

    assert len(created) == 1
    assert created[0].closes == 1


async def test_rapid_keys_malformed_telemetry_and_clean_shutdown(tmp_path):
    """Malformed telemetry and rapid navigation/refresh/quit keys never crash or leak."""
    _install_ready_settings(tmp_path)
    malformed = StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": "RUNNING",
            "mc_percent": "bad",
            "bed_temper": "nan",
            "nozzle_temper": float("inf"),
            "layer_num": None,
            "total_layer_num": "nope",
            "mc_remaining_time": "NaN",
        },
        ams={
            "units": [
                "not-a-dict",
                {
                    "id": 0,
                    "humidity": "nan",
                    "temp": "inf",
                    "trays": [
                        "bad-tray",
                        {"slot": 0, "type": None, "color": 12345, "remain": "nan", "empty": False},
                    ],
                },
            ],
            "external_tray": "bad-ext",
        },
    )
    provider = ScriptedStatus([malformed, _snap("RUNNING", 50)])
    app = PlateApp(_args(), _deps(provider, poll_interval=0.01))
    async with app.run_test() as pilot:
        await _settle(pilot)
        for key in ("ctrl+r", "ctrl+w", "ctrl+r", "escape", "ctrl+n", "escape", "ctrl+r", "ctrl+q"):
            await pilot.press(key)
            await pilot.pause()
        await pilot.app.workers.wait_for_complete()
    assert app.is_running is False


def test_monitor_normalizes_lowercase_and_padded_gcode_state():
    from datetime import datetime

    from bambu_cli.tui.services import job_view

    assert StatusSnapshot(ok=True, raw={"gcode_state": " finish "}).gcode_state == "FINISH"
    assert StatusSnapshot(ok=True, raw={"gcode_state": ""}).gcode_state == "UNKNOWN"

    service = MonitorService(ScriptedStatus([_snap("running", 10)]))
    assert service.is_terminal(_snap("running", 10)) is False
    assert service.is_terminal(_snap("finish", 100)) is True
    assert service.is_terminal(_snap(" failed ", 50)) is True
    assert service.is_terminal(_snap("stop", 0)) is True
    assert service.is_terminal(_snap("idle", 0)) is True

    watch = MonitorWatchState(expect_start=False)
    assert watch.observe(_snap("running", 10)) == "active"
    assert watch.observe(_snap("finish", 100)) == "finished"
    assert watch.stopped is True

    grace_watch = MonitorWatchState(expect_start=True, startup_grace_polls=2)
    assert grace_watch.observe(_snap("idle", 0)) == "waiting_for_start"
    assert grace_watch.observe(_snap("prepare", 0)) == "active"
    assert grace_watch.observe(_snap("finish", 100)) == "finished"

    for immediate_terminal in ("failed", "stop"):
        immediate = MonitorWatchState(expect_start=True, startup_grace_polls=3)
        assert immediate.observe(_snap(immediate_terminal, 0)) == "finished"

    view = job_view(_snap("finish", 100), datetime(2026, 11, 6, 12, 0))
    assert view.badge.label == "Finished"


async def test_post_print_monitor_error_banner_during_startup_grace_and_stale_recovery(tmp_path):
    """Unreadable status during startup grace shows the retry banner and tolerates stale IDLE until RUNNING."""
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus(
        [
            StatusSnapshot(ok=False, error="Printer unreachable (timeout)."),
            _snap("IDLE", 0),
            _snap("RUNNING", 35),
            _snap("FINISH", 100),
        ]
    )
    app = PlateApp(_args(), _deps(provider, poll_interval=0.01, startup_grace_polls=3))
    async with app.run_test() as pilot:
        await _settle(pilot)
        app.open_monitor(expect_start=True)
        await _wait_until(lambda: provider.calls >= 1 and isinstance(app.screen, MonitorScreen), pilot)
        screen = app.screen
        assert isinstance(screen, MonitorScreen)

        await _wait_until(lambda: screen.polls >= 1, pilot)
        screen.query_one("#job-progress", JobHero)
        # First poll failed while waiting_for_start (or progressed fast); wait until finished and check transition.
        await _wait_until(lambda: screen.finished, pilot)
        assert screen.watch_phase == "finished"
        assert provider.calls >= 4
        assert "Finished: this job is over" in _text(screen.query_one("#monitor-hint", Static))

    # Deterministic step-by-step gate to verify the exact waiting_for_start + ok=False hint & banner.
    import threading

    step_gate = threading.Event()
    calls = {"n": 0}

    class GatedStatus:
        def fetch(self, _args):
            calls["n"] += 1
            if calls["n"] == 1:
                return StatusSnapshot(ok=False, error="Printer unreachable (timeout).")
            step_gate.wait(5)
            return _snap("FINISH", 100)

    app2 = PlateApp(_args(), _deps(GatedStatus(), poll_interval=30.0, startup_grace_polls=3))
    try:
        async with app2.run_test() as pilot:
            await _settle(pilot)
            app2.open_monitor(expect_start=True)
            await _wait_until(
                lambda: isinstance(app2.screen, MonitorScreen) and app2.screen.polls >= 1,
                pilot,
            )
            screen2 = app2.screen
            assert isinstance(screen2, MonitorScreen)
            assert screen2.watch_phase == "waiting_for_start"
            assert screen2.finished is False
            assert str(screen2.query_one("#job-progress", JobHero).border_subtitle) == "press ctrl+r to retry"
            assert "Status unavailable — still waiting for the job to start" in _text(
                screen2.query_one("#monitor-hint", Static)
            )
            step_gate.set()
            await pilot.press("escape")
            await _settle(pilot)
    finally:
        step_gate.set()


async def test_monitor_ctrl_r_mid_poll_and_clean_exit_without_service_close(tmp_path):
    """ctrl+r mid-poll wakes immediately; escape/ctrl+q exit cleanly even if poll blocks and service lacks close()."""
    import threading

    _install_ready_settings(tmp_path)
    poll1_started = threading.Event()
    poll1_release = threading.Event()
    poll2_started = threading.Event()
    poll3_started = threading.Event()
    poll3_release = threading.Event()

    class BlockingMonitorService:
        def __init__(self):
            self.calls = 0

        def poll(self, _args):
            self.calls += 1
            if self.calls == 1:
                poll1_started.set()
                poll1_release.wait(5)
                return _snap("RUNNING", 15)
            if self.calls == 2:
                poll2_started.set()
                return _snap("FINISH", 100)
            poll3_started.set()
            poll3_release.wait(5)
            return _snap("RUNNING", 50)

    service = BlockingMonitorService()
    deps = TuiDeps(
        status_provider=ScriptedStatus([_snap("IDLE", 0)]),
        monitor_service=service,
        poll_interval=30.0,
    )
    app = PlateApp(_args(), deps)
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            await pilot.press("ctrl+w")
            await _wait_until(lambda: poll1_started.is_set(), pilot)
            screen = app.screen
            assert isinstance(screen, MonitorScreen)

            # Pressing ctrl+r while poll 1 is active sets _wake_requested so the worker skips the 30s wait.
            await pilot.press("ctrl+r")
            poll1_release.set()
            await _wait_until(lambda: poll2_started.is_set() and screen.finished, pilot)
            assert service.calls == 2

            # Pressing ctrl+r after terminal state restarts polling; pressing ctrl+q while poll 3 blocks exits cleanly.
            await pilot.press("ctrl+r")
            await _wait_until(lambda: poll3_started.is_set(), pilot)
            await pilot.press("ctrl+q")
            poll3_release.set()
            await _settle(pilot)
            # Screen has left; calling refresh_status or _apply afterwards must be a safe no-op.
            screen.refresh_status()
            screen._apply(_snap("RUNNING", 99), "active")
    finally:
        poll1_release.set()
        poll3_release.set()
    assert app.is_running is False


async def test_monitor_post_unmount_noop_mid_poll_escape_and_call_from_thread_runtime_error(tmp_path):
    """Post-Escape refresh/_apply inside run_test, mid-poll Escape, and RuntimeError on unmount are safe."""
    import threading

    _install_ready_settings(tmp_path)
    poll_started = threading.Event()
    poll_release = threading.Event()

    class GatedMonitorService:
        def __init__(self):
            self.calls = 0

        def poll(self, _args):
            self.calls += 1
            if self.calls == 1:
                poll_started.set()
                poll_release.wait(5)
            return _snap("RUNNING", 25)

    app = PlateApp(
        _args(),
        TuiDeps(
            status_provider=ScriptedStatus([_snap("IDLE", 0)]),
            monitor_service=GatedMonitorService(),
            poll_interval=30.0,
        ),
    )
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            await pilot.press("ctrl+w")
            await _wait_until(lambda: poll_started.is_set(), pilot)
            monitor = app.screen
            assert isinstance(monitor, MonitorScreen)

            # Escape mid-poll sets stop and unmounts MonitorScreen before poll 1 returns.
            await pilot.press("escape")
            await pilot.pause()
            assert isinstance(app.screen, DashboardScreen)
            assert monitor._left_screen is True

            # Unblocking poll 1 hits `if stop.is_set(): return` right after poll().
            poll_release.set()
            await pilot.app.workers.wait_for_complete()

            # Post-unmount calls inside an active app session must be safe no-ops.
            polls_before = monitor.polls
            monitor.refresh_status()
            monitor._apply(_snap("RUNNING", 99), "active")
            assert monitor.polls == polls_before + 1

            # Direct pre-set stop and unmount call_from_thread RuntimeError containment.
            pre_stopped = threading.Event()
            pre_stopped.set()
            monitor._poll_worker(pre_stopped)

            stop = threading.Event()
            monitor._stop = stop
            orig_cft = app.call_from_thread
            try:
                app.call_from_thread = lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("unmounted"))  # type: ignore[method-assign]
                monitor._poll_worker(stop)
            finally:
                app.call_from_thread = orig_cft  # type: ignore[method-assign]
            assert monitor._stop is None
    finally:
        poll_release.set()


async def test_monitor_terminal_poll_and_ctrl_r_race_continues_polling(tmp_path):
    """Pressing ctrl+r after terminal _apply sets finished=True but before _poll_worker checks _cond continues loop."""
    import threading

    _install_ready_settings(tmp_path)
    snapshots = [_snap("FINISH", 100), _snap("RUNNING", 40), _snap("FINISH", 100)]
    calls = {"n": 0}
    poll1_ready = threading.Event()
    poll1_release = threading.Event()

    class RacingMonitorService:
        def poll(self, _args):
            calls["n"] += 1
            if calls["n"] == 1:
                poll1_ready.set()
                poll1_release.wait(5)
            return snapshots[min(calls["n"] - 1, len(snapshots) - 1)]

    app = PlateApp(
        _args(),
        TuiDeps(
            status_provider=ScriptedStatus([_snap("IDLE", 0)]),
            monitor_service=RacingMonitorService(),
            poll_interval=0.01,
        ),
    )
    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            await pilot.press("ctrl+w")
            await _wait_until(lambda: poll1_ready.is_set() and isinstance(app.screen, MonitorScreen), pilot)
            monitor = app.screen
            assert isinstance(monitor, MonitorScreen)

            orig_apply = monitor._apply
            raced = {"done": False}

            def racing_apply(snapshot, phase):
                orig_apply(snapshot, phase)
                if not raced["done"] and phase == "finished":
                    raced["done"] = True
                    # Simulates ctrl+r arriving on main thread before _poll_worker re-acquires _cond.
                    monitor.refresh_status()

            monitor._apply = racing_apply  # type: ignore[method-assign]
            poll1_release.set()
            await _wait_until(lambda: calls["n"] >= 3 and monitor.finished, pilot)
            await pilot.app.workers.wait_for_complete()
            assert raced["done"] is True
            assert calls["n"] == 3
            assert monitor.finished is True
    finally:
        poll1_release.set()


async def test_monitor_unexpected_poll_exception_recovers_and_allows_ctrl_r_retry(tmp_path):
    """Unexpected exception from poll() shows readable error + retry banner and resets _stop for ctrl+r."""
    _install_ready_settings(tmp_path)

    class FlakyMonitorService:
        def __init__(self):
            self.calls = 0

        def poll(self, _args):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("socket exploded")
            if self.calls == 2:
                raise OSError("")
            return _snap("FINISH", 100)

    service = FlakyMonitorService()
    app = PlateApp(
        _args(),
        TuiDeps(status_provider=ScriptedStatus([_snap("IDLE", 0)]), monitor_service=service, poll_interval=30.0),
    )
    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await _settle(pilot)
        screen = app.screen
        assert isinstance(screen, MonitorScreen)
        assert service.calls == 1
        assert screen.finished is False
        assert screen._stop is None
        hero = screen.query_one("#job-progress", JobHero)
        assert str(hero.border_subtitle) == "press ctrl+r to retry"
        assert "Offline" in tree_text(screen.query_one("#topbar", TopBar))
        hero_text = tree_text(hero)
        assert "Can't reach the printer" in hero_text
        assert "socket exploded" in hero_text

        # Second ctrl+r triggers an exception with an empty message -> readable fallback message.
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert service.calls == 2
        assert screen._stop is None
        assert str(hero.border_subtitle) == "press ctrl+r to retry"
        assert "Monitor poll failed (OSError)." in tree_text(hero)

        # Third ctrl+r succeeds and finishes cleanly.
        await pilot.press("ctrl+r")
        await _settle(pilot)
        assert service.calls == 3
        assert screen.finished is True
        assert "Finished" in tree_text(hero)
