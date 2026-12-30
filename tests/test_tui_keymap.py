"""Terminal-safe keymap, raw XTermParser decoding, and dashboard action buttons."""

from __future__ import annotations

import argparse
import ast
import os
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("textual")

from textual._xterm_parser import XTermParser  # noqa: E402
from textual.binding import Binding  # noqa: E402
from textual.events import Key  # noqa: E402
from textual.widgets import Input  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.context import RuntimeContext, Settings  # noqa: E402
from bambu_cli.interactive.core import GoSteps  # noqa: E402
from bambu_cli.tui import keymap  # noqa: E402
from bambu_cli.tui import orient_model as om  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.confirm import ConfirmModal  # noqa: E402
from bambu_cli.tui.screens.dashboard import DashboardScreen  # noqa: E402
from bambu_cli.tui.screens.help import HelpScreen  # noqa: E402
from bambu_cli.tui.screens.monitor import MonitorScreen  # noqa: E402
from bambu_cli.tui.screens.orient import OrientScreen  # noqa: E402
from bambu_cli.tui.screens.prepare import PrepareScreen  # noqa: E402
from bambu_cli.tui.screens.settings import SettingsScreen  # noqa: E402
from bambu_cli.tui.services import MonitorService, StatusSnapshot  # noqa: E402


def _decode_raw(seq: str) -> list[str]:
    """Decode a raw terminal byte sequence through Textual's XTermParser."""
    parser = XTermParser()
    events = list(parser.feed(seq))
    if not events:
        events.extend(parser.feed(""))
    return [ev.key for ev in events if isinstance(ev, Key)]


def _args(**kwargs):
    base = {"cmd": "tui", "sim": False, "json": False, "verbose": False}
    base.update(kwargs)
    return argparse.Namespace(**base)


def _snap(state: str = "RUNNING", percent: int = 50) -> StatusSnapshot:
    return StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": state,
            "mc_percent": percent,
            "nozzle_temper": 220,
            "nozzle_target_temper": 220,
            "bed_temper": 60,
            "bed_target_temper": 60,
            "subtask_name": "cube",
        },
        ams={
            "active_tray": 0,
            "units": [
                {
                    "id": 0,
                    "humidity": 4,
                    "temp": 25.0,
                    "trays": [
                        {"slot": 0, "type": "PLA", "color": "FFFFFF", "remain": 80, "empty": False, "active": True},
                    ],
                }
            ],
        },
    )


class _ScriptedStatus:
    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
        self.calls = 0

    def fetch(self, _args):
        self.calls += 1
        return self._snapshots[min(self.calls - 1, len(self._snapshots) - 1)]


def _install_ready_settings(tmp_path: Path) -> None:
    orca = tmp_path / "orca-slicer"
    orca.write_text("#!/bin/sh\n", encoding="utf-8")
    os.chmod(orca, 0o755)
    profiles = tmp_path / "profiles"
    (profiles / "process").mkdir(parents=True, exist_ok=True)
    _context.set_current(
        RuntimeContext(
            settings=Settings.from_config(
                {
                    "printer_ip": "192.168.1.50",
                    "model": "P1P",
                    "serial": "SERIAL01",
                    "access_code": "12345678",
                    "orca_slicer": str(orca),
                    "profiles_dir": str(profiles),
                }
            )
        )
    )


def _slicer_into_workdir(ns, **_kwargs):
    out = Path(ns.output) / "cube.gcode.3mf"
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(
            "Metadata/slice_info.config",
            '<?xml version="1.0"?><config><metadata key="prediction" value="600"/>'
            '<metadata key="weight" value="12.0"/></config>',
        )
    return str(out)


def _deps(steps=None, status_provider=None):
    provider = status_provider or _ScriptedStatus([_snap("IDLE", 0)])
    return TuiDeps(
        status_provider=provider,
        monitor_service=MonitorService(provider),
        steps=steps or GoSteps(),
        ams_detector=lambda _a: None,
        poll_interval=0.01,
    )


async def _settle(pilot) -> None:
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


@pytest.fixture(autouse=True)
def _isolated_cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)


def test_keymap_is_pure_stdlib_without_textual_imports():
    """bambu_cli/tui/keymap.py must not import textual so orient_model stays pure."""
    source = Path(keymap.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("textual"), f"unexpected textual import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert not node.module.startswith("textual"), f"unexpected textual import: {node.module}"


def test_xterm_parser_decodes_every_keymap_shortcut_distinctly_and_safely():
    """Every key in SCREEN_SHORTCUT_BYTES decodes to a distinct terminal-safe Key.key."""
    forbidden = {"enter", "tab", "backspace", "ctrl+s", "ctrl+o"}
    decoded_keys: list[str] = []
    for expected_key, raw_seq in keymap.SCREEN_SHORTCUT_BYTES.items():
        keys = _decode_raw(raw_seq)
        assert keys == [expected_key], f"raw {raw_seq!r} decoded to {keys!r}, expected {[expected_key]!r}"
        assert expected_key not in forbidden, f"keymap shortcut {expected_key!r} collides with forbidden terminal key"
        decoded_keys.append(expected_key)
    assert len(decoded_keys) == len(set(decoded_keys)), "duplicate decoded keys in keymap"


def test_prepare_and_settings_bindings_do_not_collide_with_input_bindings():
    """No PrepareScreen or SettingsScreen binding may collide with Textual Input.BINDINGS."""
    input_keys: set[str] = set()
    for entry in Input.BINDINGS:
        spec = entry.key if isinstance(entry, Binding) else entry[0]
        input_keys.update(k.strip() for k in spec.split(","))

    for screen_cls in (PrepareScreen, SettingsScreen):
        for entry in screen_cls.BINDINGS:
            spec = entry.key if isinstance(entry, Binding) else entry[0]
            for key in (k.strip() for k in spec.split(",")):
                assert key not in input_keys, f"{screen_cls.__name__} binds Input key {key!r}"


async def test_dashboard_ctrl_w_from_raw_byte_and_action_buttons(tmp_path):
    """Both raw \\x17 (ctrl+w) and #dashboard-monitor push MonitorScreen; all #dashboard-actions buttons work."""
    _install_ready_settings(tmp_path)
    provider = _ScriptedStatus([_snap("RUNNING", 40)])
    app = PlateApp(_args(), _deps(status_provider=provider))
    async with app.run_test(size=(80, 24)) as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

        # Verify #dashboard-actions fits within 80x24 above the footer.
        footer_top = app.screen.size.height - 1
        assert app.screen.query_one("#dashboard-actions").region.bottom <= footer_top

        # Raw \x17 decoded through XTermParser -> ctrl+w opens MonitorScreen.
        decoded = _decode_raw("\x17")
        assert decoded == [keymap.MONITOR_KEY]
        await pilot.press(*decoded)
        await pilot.pause()
        assert isinstance(app.screen, MonitorScreen)
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

        # #dashboard-monitor button opens MonitorScreen.
        app.screen.query_one("#dashboard-monitor").press()
        await pilot.pause()
        assert isinstance(app.screen, MonitorScreen)
        await pilot.press("escape")
        await _settle(pilot)

        # #dashboard-refresh button refreshes status.
        before = provider.calls
        app.screen.query_one("#dashboard-refresh").press()
        await _settle(pilot)
        assert provider.calls > before

        # #dashboard-help button opens HelpScreen.
        app.screen.query_one("#dashboard-help").press()
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press("escape")
        await _settle(pilot)

        # #dashboard-new-print button opens PrepareScreen.
        app.screen.query_one("#dashboard-new-print").press()
        await _settle(pilot)
        assert isinstance(app.screen, PrepareScreen)


async def test_prepare_ctrl_b_and_ctrl_t_work_while_source_input_has_focus(tmp_path):
    """Pressing ctrl+b (orient) and ctrl+t (settings) work even while #source-input is focused."""
    _install_ready_settings(tmp_path)
    cube = Path(__file__).parent / "fixtures" / "cube.stl"
    app = PlateApp(_args(), _deps())
    async with app.run_test(size=(120, 36)) as pilot:
        await _settle(pilot)
        await pilot.press(*_decode_raw(keymap.SCREEN_SHORTCUT_BYTES[keymap.NEW_PRINT_KEY]))
        await _settle(pilot)
        prepare = app.screen
        assert isinstance(prepare, PrepareScreen)
        source_input = prepare.query_one("#source-input", Input)
        source_input.value = str(cube)
        source_input.focus()
        await pilot.pause()
        assert prepare.focused is source_input

        # ctrl+b from raw \x02 opens OrientScreen while #source-input is focused.
        await pilot.press(*_decode_raw(keymap.SCREEN_SHORTCUT_BYTES[keymap.ORIENT_KEY]))
        await _settle(pilot)
        assert isinstance(app.screen, OrientScreen)
        await pilot.press("escape")
        await _settle(pilot)
        assert app.screen is prepare

        # ctrl+t from raw \x14 opens SettingsScreen while #source-input is focused.
        source_input.focus()
        await pilot.pause()
        assert prepare.focused is source_input
        await pilot.press(*_decode_raw(keymap.SCREEN_SHORTCUT_BYTES[keymap.SETTINGS_KEY]))
        await _settle(pilot)
        assert isinstance(app.screen, SettingsScreen)


async def test_ctrl_g_opens_and_closes_help_from_every_primary_screen(tmp_path):
    """Pressing ctrl+g (raw \\x07) opens and closes HelpScreen from Dashboard, Prepare, Confirm, and Monitor."""
    _install_ready_settings(tmp_path)
    stl = tmp_path / "cube.stl"
    stl.write_text("solid cube\nendsolid cube\n", encoding="utf-8")
    steps = GoSteps(slice=_slicer_into_workdir)
    app = PlateApp(_args(), _deps(steps=steps))
    ctrl_g = _decode_raw(keymap.SCREEN_SHORTCUT_BYTES[keymap.HELP_ALT_KEY])
    assert ctrl_g == [keymap.HELP_ALT_KEY]

    async with app.run_test() as pilot:
        await _settle(pilot)
        # DashboardScreen
        assert isinstance(app.screen, DashboardScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)

        # PrepareScreen
        await pilot.press(keymap.NEW_PRINT_KEY)
        await _settle(pilot)
        prepare = app.screen
        assert isinstance(prepare, PrepareScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert app.screen is prepare

        # ConfirmModal
        prepare.query_one("#source-input", Input).value = str(stl)
        prepare.query_one("#source-input", Input).focus()
        await pilot.press("enter")
        await _settle(pilot)
        prepare.open_confirm()
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, ConfirmModal)
        app.screen.query_one("#confirm-cancel").press()
        await _settle(pilot)

        # MonitorScreen
        await pilot.press("escape")
        await _settle(pilot)
        await pilot.press(keymap.MONITOR_KEY)
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        await pilot.press(*ctrl_g)
        await _settle(pilot)
        assert isinstance(app.screen, MonitorScreen)


def test_pose_line_non_failure_branches_use_keymap_orient_key():
    """All five non-failure branches of pose_line reference keymap.ORIENT_KEY."""
    orient_label = keymap.key_label(keymap.ORIENT_KEY)
    summaries = [
        {"mode": "keep", "rotations": [], "stable": False, "warning": "rests on a point"},
        {"mode": "keep", "rotations": [], "stable": True},
        {"mode": "auto", "turned": "-90° about X", "rotations": [], "stable": True},
        {"mode": "auto", "turned": None, "rotations": [], "stable": True},
        {"mode": "face", "face": 2, "rotations": ["z=15"], "turned": "15° about Z", "stable": True},
    ]
    for summary in summaries:
        result = om.pose_line(summary)
        assert result is not None
        line, _warns = result
        assert orient_label in line, f"expected {orient_label!r} in {line!r}"
