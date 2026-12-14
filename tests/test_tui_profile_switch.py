"""Tests for live TUI profile switching, TopBar descriptors, ConfirmModal headers, and startup picker."""

from __future__ import annotations

import argparse
import os
import threading
import zipfile
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Input, OptionList, Static  # noqa: E402

from bambu_cli import config as _config  # noqa: E402
from bambu_cli import context as _context  # noqa: E402
from bambu_cli.context import RuntimeContext, Settings  # noqa: E402
from bambu_cli.errors import BambuError  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.form_focus import FormScroll  # noqa: E402
from bambu_cli.tui.screens.confirm import ConfirmModal  # noqa: E402
from bambu_cli.tui.screens.dashboard import DashboardScreen  # noqa: E402
from bambu_cli.tui.screens.help import HELP_ROWS, HelpScreen  # noqa: E402
from bambu_cli.tui.screens.monitor import MonitorScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from bambu_cli.tui.screens.profiles import ProfileSwitchModal, profile_choices  # noqa: E402
from bambu_cli.tui.services import StatusService, StatusSnapshot, printer_descriptor  # noqa: E402
from tests.tui_text import tree_text, widget_text  # noqa: E402


def _multi_raw_config(tmp_path: Path, *, default_printer: str | None = "left-p1s") -> dict:
    orca = tmp_path / "orca"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(orca, 0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True, exist_ok=True)
    cfg: dict = {
        "orca_slicer": str(orca),
        "profiles_dir": str(profiles),
        "printers": {
            "left-p1s": {
                "printer_ip": "192.168.1.21",
                "serial": "SNLEFT001",
                "model": "P1S",
                "nozzle": "0.4",
            },
            "right-p1s": {
                "printer_ip": "192.168.1.22",
                "serial": "SNRIGHT002",
                "model": "P1S",
                "nozzle": "0.6",
            },
        },
    }
    if default_printer is not None:
        cfg["default_printer"] = default_printer
    return cfg


def _snap(*, state: str = "IDLE", nozzle: float = 25.0, bed: float = 25.0, job: str = "") -> StatusSnapshot:
    return StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": state,
            "mc_percent": 50 if state == "RUNNING" else 0,
            "nozzle_temper": nozzle,
            "bed_temper": bed,
            "subtask_name": job,
        },
        ams=None,
    )


def _args(**kwargs) -> argparse.Namespace:
    base = {"cmd": "tui", "sim": False, "json": False, "verbose": False, "printer": None}
    base.update(kwargs)
    return argparse.Namespace(**base)


async def _settle(pilot) -> None:
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


@pytest.fixture(autouse=True)
def _restore_context_and_factory():
    saved_ctx = _context.get_current()
    saved_factory = _context.get_printer_factory()
    yield
    _context.set_current(saved_ctx)
    _context.set_printer_factory(saved_factory)


# --- printer_descriptor & profile_choices ------------------------------------


def test_printer_descriptor_prepends_active_profile_name():
    _context.set_current(
        RuntimeContext(
            settings=replace(Settings(), printer_model="P1S", printer_ip="192.168.1.21"),
            printer_name="left-p1s",
        )
    )
    assert printer_descriptor() == "left-p1s · P1S · 192.168.1.21"

    _context.set_current(
        RuntimeContext(
            settings=replace(Settings(), printer_model="P1S", printer_ip="0.0.0.0"),
            printer_name="left-p1s",
        )
    )
    assert printer_descriptor() == "left-p1s · P1S · not set up"

    _context.set_current(
        RuntimeContext(
            settings=replace(Settings(), printer_model="A1", printer_ip="10.0.0.2"),
            printer_name="desk-a1",
            simulation=True,
        )
    )
    assert printer_descriptor() == "desk-a1 · Simulated A1"


def test_profile_choices_extracts_model_ip_nozzle_and_active_marker(tmp_path):
    raw = _multi_raw_config(tmp_path)
    choices = profile_choices(raw, "left-p1s")
    assert [c.name for c in choices] == ["left-p1s", "right-p1s"]
    assert choices[0].active is True
    assert choices[1].active is False
    assert choices[0].ip == "192.168.1.21"
    assert choices[1].nozzle == "0.6"
    assert "(active)" in choices[0].label()
    assert "(active)" not in choices[1].label()
    assert profile_choices({"printer_ip": "192.168.1.10"}, None) == []


# --- StatusService.switch_profile --------------------------------------------


def test_status_service_switch_profile_releases_mqtt_and_reconnects_lazily(tmp_path):
    raw = _multi_raw_config(tmp_path)
    _config.apply_config(raw, printer_name="left-p1s")

    created: list[tuple[str | None, MagicMock]] = []

    def fake_factory(ctx: RuntimeContext):
        printer = MagicMock()
        printer.status.return_value = {
            "gcode_state": "IDLE",
            "nozzle_temper": 210 if ctx.printer_name == "left-p1s" else 30,
            "bed_temper": 60 if ctx.printer_name == "left-p1s" else 25,
        }
        created.append((ctx.printer_name, printer))
        return printer

    _context.set_printer_factory(fake_factory)
    service = StatusService()

    snap1 = service.fetch(_args())
    assert snap1.ok is True
    assert len(created) == 1
    assert created[0][0] == "left-p1s"
    first_printer = created[0][1]
    first_printer.hold_mqtt.assert_called_once()
    first_printer.release_mqtt.assert_not_called()

    # Switch to right-p1s: old MQTT session released, _ctx/_printer cleared
    service.switch_profile("right-p1s")
    first_printer.release_mqtt.assert_called_once()
    assert _context.current_printer_name() == "right-p1s"
    assert _context.current_settings().printer_ip == "192.168.1.22"
    assert service._printer is None
    assert service._ctx is None

    # Next fetch lazily connects to right-p1s
    snap2 = service.fetch(_args())
    assert snap2.ok is True
    assert len(created) == 2
    assert created[1][0] == "right-p1s"
    created[1][1].hold_mqtt.assert_called_once()

    service.close()
    created[1][1].release_mqtt.assert_called_once()


def test_status_service_switch_profile_does_not_block_close_during_mqtt_teardown(tmp_path):
    raw = _multi_raw_config(tmp_path)
    _config.apply_config(raw, printer_name="left-p1s")

    teardown_started = threading.Event()
    allow_teardown = threading.Event()
    created: list[MagicMock] = []

    def fake_factory(ctx: RuntimeContext):
        printer = MagicMock()
        printer.status.return_value = {"gcode_state": "IDLE", "nozzle_temper": 25.0, "bed_temper": 25.0}

        def blocking_release() -> None:
            teardown_started.set()
            allow_teardown.wait(timeout=5.0)

        printer.release_mqtt.side_effect = blocking_release
        created.append(printer)
        return printer

    _context.set_printer_factory(fake_factory)
    service = StatusService()
    assert service.fetch(_args()).ok is True

    switch_errors: list[BaseException] = []

    def run_switch() -> None:
        try:
            service.switch_profile("right-p1s")
        except BaseException as exc:  # noqa: BLE001
            switch_errors.append(exc)

    switch_thread = threading.Thread(target=run_switch)
    switch_thread.start()
    try:
        assert teardown_started.wait(timeout=2.0), "switch_profile did not enter release_mqtt"

        # close() must return immediately without waiting for the old printer's teardown.
        close_thread = threading.Thread(target=service.close)
        close_thread.start()
        close_thread.join(timeout=1.0)
        assert not close_thread.is_alive(), "close() stalled on StatusService._lock during release_mqtt()"
        assert service._closed is True
    finally:
        allow_teardown.set()
        switch_thread.join(timeout=2.0)

    assert not switch_thread.is_alive()
    assert switch_errors == []
    created[0].release_mqtt.assert_called_once()


def test_status_service_switch_profile_does_not_block_fetch_during_mqtt_teardown(tmp_path):
    raw = _multi_raw_config(tmp_path)
    _config.apply_config(raw, printer_name="left-p1s")

    teardown_started = threading.Event()
    allow_teardown = threading.Event()
    created: list[tuple[str | None, MagicMock]] = []

    def fake_factory(ctx: RuntimeContext):
        printer = MagicMock()
        printer.status.return_value = {
            "gcode_state": "IDLE",
            "nozzle_temper": 210 if ctx.printer_name == "left-p1s" else 30,
            "bed_temper": 60 if ctx.printer_name == "left-p1s" else 25,
        }
        if ctx.printer_name == "left-p1s":

            def blocking_release() -> None:
                teardown_started.set()
                allow_teardown.wait(timeout=5.0)

            printer.release_mqtt.side_effect = blocking_release
        created.append((ctx.printer_name, printer))
        return printer

    _context.set_printer_factory(fake_factory)
    service = StatusService()
    assert service.fetch(_args()).ok is True

    switch_errors: list[BaseException] = []

    def run_switch() -> None:
        try:
            service.switch_profile("right-p1s")
        except BaseException as exc:  # noqa: BLE001
            switch_errors.append(exc)

    switch_thread = threading.Thread(target=run_switch)
    switch_thread.start()
    try:
        assert teardown_started.wait(timeout=2.0), "switch_profile did not enter release_mqtt"

        # fetch() must proceed immediately against the newly switched profile.
        fetched: list[StatusSnapshot] = []
        fetch_thread = threading.Thread(target=lambda: fetched.append(service.fetch(_args())))
        fetch_thread.start()
        fetch_thread.join(timeout=1.0)
        assert not fetch_thread.is_alive(), "fetch() stalled on StatusService._lock during release_mqtt()"
        assert len(fetched) == 1
        assert fetched[0].ok is True
        assert fetched[0].raw["nozzle_temper"] == 30
        assert len(created) == 2
        assert created[1][0] == "right-p1s"
    finally:
        allow_teardown.set()
        switch_thread.join(timeout=2.0)
        service.close()

    assert not switch_thread.is_alive()
    assert switch_errors == []
    created[0][1].release_mqtt.assert_called_once()
    created[1][1].release_mqtt.assert_called_once()


def test_status_service_switch_profile_apply_config_error_preserves_state(tmp_path):
    raw = _multi_raw_config(tmp_path)
    _config.apply_config(raw, printer_name="left-p1s")

    created: list[MagicMock] = []

    def fake_factory(ctx: RuntimeContext):
        printer = MagicMock()
        printer.status.return_value = {"gcode_state": "IDLE", "nozzle_temper": 25.0, "bed_temper": 25.0}
        created.append(printer)
        return printer

    _context.set_printer_factory(fake_factory)
    service = StatusService()
    assert service.fetch(_args()).ok is True

    prev_printer = service._printer
    prev_ctx = service._ctx
    assert prev_printer is created[0]
    assert prev_ctx is not None

    with pytest.raises(BambuError, match="unknown-printer"):
        service.switch_profile("unknown-printer")

    assert service._printer is prev_printer
    assert service._ctx is prev_ctx
    assert _context.current_printer_name() == "left-p1s"
    prev_printer.release_mqtt.assert_not_called()

    service.close()
    prev_printer.release_mqtt.assert_called_once()


def test_status_service_switch_profile_ignores_release_mqtt_error(tmp_path):
    raw = _multi_raw_config(tmp_path)
    _config.apply_config(raw, printer_name="left-p1s")

    created: list[tuple[str | None, MagicMock]] = []

    def fake_factory(ctx: RuntimeContext):
        printer = MagicMock()
        printer.status.return_value = {
            "gcode_state": "IDLE",
            "nozzle_temper": 210 if ctx.printer_name == "left-p1s" else 30,
            "bed_temper": 60 if ctx.printer_name == "left-p1s" else 25,
        }
        if ctx.printer_name == "left-p1s":
            printer.release_mqtt.side_effect = RuntimeError("disconnect failed")
        created.append((ctx.printer_name, printer))
        return printer

    _context.set_printer_factory(fake_factory)
    service = StatusService()
    assert service.fetch(_args()).ok is True

    # Must not raise even when old printer teardown fails.
    service.switch_profile("right-p1s")
    created[0][1].release_mqtt.assert_called_once()
    assert _context.current_printer_name() == "right-p1s"
    assert service._printer is None
    assert service._ctx is None

    snap = service.fetch(_args())
    assert snap.ok is True
    assert snap.raw["nozzle_temper"] == 30
    assert len(created) == 2
    assert created[1][0] == "right-p1s"

    service.close()
    created[1][1].release_mqtt.assert_called_once()

    # Switching after close() is a no-op and leaves the active profile unchanged.
    service.switch_profile("left-p1s")
    assert _context.current_printer_name() == "right-p1s"


def test_status_service_switch_profile_before_first_fetch_switches_config(tmp_path):
    raw = _multi_raw_config(tmp_path)
    _config.apply_config(raw, printer_name="left-p1s")

    service = StatusService()
    service.switch_profile("right-p1s")
    assert _context.current_printer_name() == "right-p1s"
    assert service._printer is None
    assert service._ctx is None
    service.close()


# --- Pilot tests: live switching, guards, startup modal, TopBar, Confirm -----


class _ProfileAwareStatus:
    """Fake StatusService that records switch_profile calls and returns per-profile snapshots."""

    def __init__(self, by_profile: dict[str, StatusSnapshot]) -> None:
        self._by_profile = by_profile
        self.switched_to: list[str] = []
        self.fetched_for: list[str | None] = []
        self.closed = False

    def fetch(self, args: argparse.Namespace) -> StatusSnapshot:
        name = _context.current_printer_name()
        self.fetched_for.append(name)
        return self._by_profile.get(name or "", _snap())

    def switch_profile(self, printer_name: str) -> None:
        self.switched_to.append(printer_name)
        _config.apply_config(_context.current_raw_config(), printer_name=printer_name)

    def close(self) -> None:
        self.closed = True


async def test_live_profile_switch_resets_history_updates_topbar_and_refetches(tmp_path):
    raw = _multi_raw_config(tmp_path, default_printer="left-p1s")
    _config.apply_config(raw, printer_name="left-p1s")

    provider = _ProfileAwareStatus(
        {
            "left-p1s": _snap(state="RUNNING", nozzle=215.0, bed=60.0, job="left_part"),
            "right-p1s": _snap(state="IDLE", nozzle=28.0, bed=24.0),
        }
    )
    args = _args(printer="left-p1s")
    app = PlateApp(args, TuiDeps(status_provider=provider, poll_interval=0.01))

    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        dashboard = app.screen
        assert isinstance(dashboard, DashboardScreen)
        assert "left-p1s · P1S · 192.168.1.21" in widget_text(dashboard.query_one("#topbar-printer", Static))
        assert dashboard._history.series("nozzle") == [215.0]

        # Press ctrl+p to open ProfileSwitchModal
        await pilot.press("ctrl+p")
        await _settle(pilot)
        assert isinstance(app.screen, ProfileSwitchModal)
        option_list = app.screen.query_one("#profile-switch-list", OptionList)
        option_labels = [str(opt.prompt) for opt in option_list.options]
        assert any("left-p1s" in label and "(active)" in label for label in option_labels)
        assert any("right-p1s" in label and "192.168.1.22" in label and "0.6mm" in label for label in option_labels)
        assert app.screen.query_one("#profile-switch-body").max_scroll_y == 0

        # Select right-p1s (second item)
        option_list.highlighted = 1
        await pilot.press("enter")
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        assert provider.switched_to == ["right-p1s"]
        assert args.printer == "right-p1s"
        assert _context.current_printer_name() == "right-p1s"
        assert "right-p1s · P1S · 192.168.1.22" in widget_text(dashboard.query_one("#topbar-printer", Static))
        # Heater history was cleared (no 215.0 from left-p1s) and populated with right-p1s's 28.0
        assert dashboard._history.series("nozzle") == [28.0]
        assert provider.fetched_for[-1] == "right-p1s"


async def test_profile_switch_blocked_during_prepare_confirm_monitor_and_job_in_flight(tmp_path):
    raw = _multi_raw_config(tmp_path, default_printer="left-p1s")
    _config.apply_config(raw, printer_name="left-p1s")

    provider = _ProfileAwareStatus({"left-p1s": _snap(), "right-p1s": _snap()})
    app = PlateApp(_args(), TuiDeps(status_provider=provider, ams_detector=lambda a: None, poll_interval=0.01))

    async with app.run_test() as pilot:
        await _settle(pilot)

        # Blocked when _job_in_flight is True
        app.set_job_in_flight(True)
        app.action_switch_profile()
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        app.set_job_in_flight(False)

        # Blocked on MonitorScreen
        await pilot.press("ctrl+w")
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        assert "left-p1s · P1S · 192.168.1.21" in widget_text(app.screen.query_one("#topbar-printer", Static))
        app.action_switch_profile()
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        await pilot.press("escape")
        await _settle(pilot)

        # Blocked on PrepareScreen (and TopBar displays profile name)
        await pilot.press("ctrl+n")
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)
        assert "left-p1s · P1S · 192.168.1.21" in widget_text(app.screen.query_one("#topbar-printer", Static))
        app.action_switch_profile()
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)


async def test_confirm_modal_shows_active_profile_and_ip(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    raw = _multi_raw_config(tmp_path, default_printer="right-p1s")
    _config.apply_config(raw, printer_name="right-p1s")

    model = tmp_path / "cube.stl"
    model.write_text("solid cube\nendsolid cube\n", encoding="utf-8")

    def fake_slice(ns=None, **kwargs):
        out = Path(ns.output) / "cube.gcode.3mf"
        with zipfile.ZipFile(out, "w") as zf:
            zf.writestr(
                "Metadata/slice_info.config",
                '<?xml version="1.0"?><config><metadata key="prediction" value="1200"/>'
                '<metadata key="weight" value="10.0"/></config>',
            )
        return str(out)

    provider = _ProfileAwareStatus({"right-p1s": _snap()})
    deps = TuiDeps(
        status_provider=provider,
        steps=GoSteps(slice=fake_slice, job=lambda ns: None),
        ams_detector=lambda a: None,
        poll_interval=0.01,
    )
    app = PlateApp(_args(printer="right-p1s"), deps)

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
        assert isinstance(app.screen, ConfirmModal)
        title_text = widget_text(app.screen.query_one("#confirm-title", Static))
        assert "right-p1s" in title_text
        assert "192.168.1.22" in title_text
        summary_text = widget_text(app.screen.query_one("#confirm-summary", Static))
        assert "right-p1s" in summary_text
        assert "192.168.1.22" in summary_text
        # Blocked while ConfirmModal is active
        app.action_switch_profile()
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)


async def test_app_opens_profile_picker_on_mount_when_default_printer_unset(tmp_path):
    raw = _multi_raw_config(tmp_path, default_printer=None)
    _context.set_current(RuntimeContext(raw_config=raw, printer_name=None))

    provider = _ProfileAwareStatus(
        {
            "left-p1s": _snap(state="IDLE", nozzle=26.0),
            "right-p1s": _snap(state="RUNNING", nozzle=220.0),
        }
    )
    args = _args()
    app = PlateApp(args, TuiDeps(status_provider=provider, poll_interval=0.01))

    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, ProfileSwitchModal)
        # No premature fetch against 0.0.0.0 before user chooses a profile
        assert provider.fetched_for == []

        option_list = app.screen.query_one("#profile-switch-list", OptionList)
        option_list.highlighted = 0
        await pilot.press("enter")
        await _settle(pilot)

        assert isinstance(app.screen, DashboardScreen)
        assert _context.current_printer_name() == "left-p1s"
        assert args.printer == "left-p1s"
        assert "left-p1s · P1S · 192.168.1.21" in widget_text(app.screen.query_one("#topbar-printer", Static))
        assert provider.fetched_for == ["left-p1s"]


async def test_help_documents_ctrl_p_and_fits_80x24(tmp_path):
    raw = _multi_raw_config(tmp_path, default_printer="left-p1s")
    _config.apply_config(raw, printer_name="left-p1s")
    sections = {name: [key for key, _desc in rows] for name, rows in HELP_ROWS}
    assert "ctrl+p" in sections["Dashboard"]

    app = PlateApp(_args(), TuiDeps(status_provider=_ProfileAwareStatus({"left-p1s": _snap()}), poll_interval=0.01))
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        assert app.screen.query_one("#help-body").max_scroll_y == 0


@pytest.mark.parametrize("theme", ["platecli", "platecli-light"])
async def test_profile_switch_modal_tab_traversal_populated(tmp_path, monkeypatch, theme):
    """Tab and Shift+Tab on populated ProfileSwitchModal cycle strictly between list and cancel."""
    monkeypatch.setenv("TEXTUAL_THEME", theme)
    raw = _multi_raw_config(tmp_path, default_printer="left-p1s")
    _config.apply_config(raw, printer_name="left-p1s")

    provider = _ProfileAwareStatus({"left-p1s": _snap(), "right-p1s": _snap()})
    app = PlateApp(_args(printer="left-p1s"), TuiDeps(status_provider=provider, poll_interval=0.01))

    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert app.theme == theme

        await pilot.press("ctrl+p")
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ProfileSwitchModal)

        body = modal.query_one("#profile-switch-body", FormScroll)
        assert body.can_focus is False
        assert isinstance(modal.focused, OptionList)
        assert modal.focused.id == "profile-switch-list"

        forward = [modal.focused.id]
        for _ in range(2):
            await pilot.press("tab")
            await pilot.pause()
            assert modal.focused is not None
            assert modal.focused is not body
            forward.append(modal.focused.id)
        assert forward == ["profile-switch-list", "profile-switch-cancel", "profile-switch-list"]

        backward = [modal.focused.id]
        for _ in range(2):
            await pilot.press("shift+tab")
            await pilot.pause()
            assert modal.focused is not None
            assert modal.focused is not body
            backward.append(modal.focused.id)
        assert backward == ["profile-switch-list", "profile-switch-cancel", "profile-switch-list"]


@pytest.mark.parametrize("theme", ["platecli", "platecli-light"])
async def test_profile_switch_modal_tab_traversal_empty(monkeypatch, theme):
    """Tab and Shift+Tab on empty ProfileSwitchModal keep focus on #profile-switch-cancel."""
    monkeypatch.setenv("TEXTUAL_THEME", theme)
    _context.set_current(RuntimeContext(raw_config={"printer_ip": "192.168.1.10"}, printer_name=None))

    provider = _ProfileAwareStatus({})
    app = PlateApp(_args(), TuiDeps(status_provider=provider, poll_interval=0.01))

    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert app.theme == theme

        await pilot.press("ctrl+p")
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ProfileSwitchModal)

        body = modal.query_one("#profile-switch-body", FormScroll)
        assert body.can_focus is False
        assert isinstance(modal.focused, Button)
        assert modal.focused.id == "profile-switch-cancel"

        for key in ("tab", "tab", "shift+tab", "shift+tab"):
            await pilot.press(key)
            await pilot.pause()
            assert modal.focused is not None
            assert modal.focused is not body
            assert isinstance(modal.focused, Button)
            assert modal.focused.id == "profile-switch-cancel"

