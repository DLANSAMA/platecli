"""Unit and pilot tests for TUI device control (pause, resume, stop, chamber light).

Covers ``DeviceControlService``, shared MQTT payload builders, print-state and
chamber-light helpers, ``ControlConfirmModal`` focus/in-flight guards,
``DashboardScreen`` / ``MonitorScreen`` bindings, error handling, and 80x24 layout.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import threading
from unittest.mock import MagicMock

import pytest

pytest.importorskip("textual")

from textual.widgets import Button, Footer, Static  # noqa: E402

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.commands.device import (  # noqa: E402
    build_chamber_light_payload,
    build_pause_payload,
    build_resume_payload,
    build_stop_payload,
)
from bambu_cli.errors import BambuError, CommandUnconfirmed  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.screens.control_confirm import ControlConfirmModal  # noqa: E402
from bambu_cli.tui.screens.dashboard import DashboardScreen  # noqa: E402
from bambu_cli.tui.screens.help import HELP_ROWS, HelpScreen  # noqa: E402
from bambu_cli.tui.screens.monitor import MonitorScreen  # noqa: E402
from bambu_cli.tui.services import (  # noqa: E402
    ControlResult,
    DeviceControlService,
    MonitorService,
    StatusService,
    StatusSnapshot,
    can_stop_job,
    chamber_light_mode,
    control_refusal,
    next_chamber_light_mode,
    pause_or_resume_action,
)
from tests.tui_text import tree_text, widget_text  # noqa: E402

_SMALL = (80, 24)


def _args(**kwargs):
    base = {"cmd": "tui", "sim": False, "json": False, "verbose": False}
    base.update(kwargs)
    return argparse.Namespace(**base)


def _snap(state="RUNNING", percent=42, *, lights_report=None, gcode_file="benchy.gcode.3mf"):
    raw = {
        "gcode_state": state,
        "mc_percent": percent,
        "layer_num": 12,
        "total_layer_num": 100,
        "mc_remaining_time": 25,
        "nozzle_temper": 220,
        "bed_temper": 60,
        "gcode_file": gcode_file,
    }
    if lights_report is not None:
        raw["lights_report"] = lights_report
    return StatusSnapshot(ok=True, raw=raw, ams={"units": []})


class ScriptedStatus:
    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
        self.calls = 0

    def fetch(self, args):
        self.calls += 1
        return self._snapshots[min(self.calls - 1, len(self._snapshots) - 1)]


class FakeControlService:
    """Scripted stand-in for DeviceControlService in pilot tests."""

    def __init__(self, *, results=None, raises=None, gate=None, started=None):
        self._results = dict(results or {})
        self._raises = raises
        self._gate = gate
        self._started = started
        self.calls = []
        self.opened = []
        self._last_light = None

    def _run(self, action, *, default_msg, light_mode=None):
        self.calls.append((action, light_mode))
        if self._started is not None:
            self._started.set()
        if self._gate is not None:
            self._gate.wait(10)
        if self._raises is not None:
            raise self._raises
        if action in self._results:
            return self._results[action]
        return ControlResult(ok=True, action=action, message=default_msg, light_mode=light_mode)

    def pause(self, args, opened):
        self.opened.append(opened)
        return self._run("pause", default_msg="Pause command sent.")

    def resume(self, args, opened):
        self.opened.append(opened)
        return self._run("resume", default_msg="Resume command sent.")

    def stop(self, args, opened):
        self.opened.append(opened)
        return self._run("stop", default_msg="Stop command sent.")

    def toggle_chamber_light(self, args, snapshot=None):
        mode = next_chamber_light_mode(snapshot, self._last_light)
        res = self._run("light", default_msg=f"Chamber light {mode}: command sent.", light_mode=mode)
        if res.ok:
            self._last_light = mode
        return res


@pytest.fixture(autouse=True)
def _no_printer_network(monkeypatch):
    """These tests send stop/pause commands: fail before any socket or MQTT client connects."""

    def refuse(*_args, **_kwargs):
        raise AssertionError("TUI control tests must not open a network connection")

    real_connect = socket.socket.connect

    def loopback_only(sock, address):
        # On Windows asyncio builds its own self-pipe from a loopback TCP pair.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return real_connect(sock, address)
        return refuse()

    monkeypatch.setattr("socket.socket.connect", loopback_only)
    monkeypatch.setattr("socket.socket.connect_ex", refuse)
    monkeypatch.setattr("bambu_cli.protocols.mqtt.create_mqtt_client", refuse)


@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)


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


async def _settle(pilot):
    await pilot.pause()
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


def _notifications(app) -> list[tuple[str, str]]:
    return [(n.message, n.severity) for n in app._notifications]


def _footer_keys(app) -> set[str]:
    keys: set[str] = set()
    for _footer in app.screen.query(Footer):
        for active in app.screen.active_bindings.values():
            if active.binding.show:
                keys.add(active.binding.key)
    return keys


# ---------------------------------------------------------------------------
# Pure unit tests (no pilot)
# ---------------------------------------------------------------------------


def test_shared_payload_builders_match_protocol(monkeypatch):
    monkeypatch.setattr("bambu_cli.commands.device.get_sequence_id", lambda: "42")

    assert json.loads(build_pause_payload()) == {"print": {"sequence_id": "42", "command": "pause"}}
    assert json.loads(build_resume_payload()) == {"print": {"sequence_id": "42", "command": "resume"}}
    assert json.loads(build_stop_payload()) == {"print": {"sequence_id": "42", "command": "stop"}}
    assert json.loads(build_chamber_light_payload("on")) == {
        "system": {
            "sequence_id": "42",
            "command": "ledctrl",
            "led_node": "chamber_light",
            "led_mode": "on",
            "led_on_time": 500,
            "led_off_time": 500,
        }
    }
    assert json.loads(build_chamber_light_payload("off"))["system"]["led_mode"] == "off"


@pytest.mark.parametrize("state", ["RUNNING", "PREPARE", "SLICING", "INIT"])
def test_state_guards_allow_pause_and_stop_for_active_states(state):
    snap = _snap(state)
    assert pause_or_resume_action(snap) == ("pause", None)
    assert can_stop_job(snap) == (True, None)


def test_state_guards_allow_resume_and_stop_for_paused_state():
    snap = _snap("PAUSE")
    assert pause_or_resume_action(snap) == ("resume", None)
    assert can_stop_job(snap) == (True, None)


@pytest.mark.parametrize("state", ["IDLE", "FINISH", "FAILED", "STOP", "OFFLINE", "UNKNOWN"])
def test_state_guards_reject_inactive_states(state):
    snap = _snap(state)
    action, reason = pause_or_resume_action(snap)
    assert action is None and reason
    allowed, stop_reason = can_stop_job(snap)
    assert allowed is False and stop_reason


def test_state_guards_reject_missing_and_offline_snapshots():
    assert pause_or_resume_action(None)[0] is None
    assert can_stop_job(None)[0] is False
    offline = StatusSnapshot(ok=False, error="timeout")
    assert pause_or_resume_action(offline)[0] is None
    assert can_stop_job(offline)[0] is False


def test_chamber_light_mode_and_fallback_toggle():
    on_snap = _snap("RUNNING", lights_report=[{"node": "work_light", "mode": "off"}, {"node": "chamber_light", "mode": "on"}])
    off_snap = _snap("RUNNING", lights_report=[{"node": "chamber_light", "mode": "off"}])
    no_light_snap = _snap("RUNNING")

    assert chamber_light_mode(on_snap) == "on"
    assert chamber_light_mode(off_snap) == "off"
    assert chamber_light_mode(no_light_snap) is None
    assert chamber_light_mode(StatusSnapshot(ok=False, error="offline")) is None

    assert next_chamber_light_mode(on_snap, None) == "off"
    assert next_chamber_light_mode(off_snap, "on") == "on"
    # Session fallback when telemetry omits lights_report: on first, then off.
    assert next_chamber_light_mode(no_light_snap, None) == "on"
    assert next_chamber_light_mode(no_light_snap, "on") == "off"
    assert next_chamber_light_mode(no_light_snap, "off") == "on"


def test_device_control_service_reuses_held_mqtt_session_from_status_service(monkeypatch):
    monkeypatch.setattr("bambu_cli.commands.device.get_sequence_id", lambda: "7")

    class RecordingPrinter:
        def __init__(self):
            self.holds = 0
            self.releases = 0
            self.sent = []

        def hold_mqtt(self, **kwargs):
            self.holds += 1

        def release_mqtt(self):
            self.releases += 1

        def status(self, **kwargs):
            return {
                "gcode_state": "PAUSE" if self.sent and self.sent[-1]["print"]["command"] == "pause" else "RUNNING",
                "mc_percent": 20,
                "bed_temper": 60,
                "nozzle_temper": 220,
            }

        def send_command(self, payload):
            self.sent.append(json.loads(payload))
            return True

    printer = RecordingPrinter()
    ctx = MagicMock()
    ctx.printer.return_value = printer
    status_service = StatusService(ctx=ctx)
    control_service = DeviceControlService(status_service)

    running = status_service.fetch(_args())
    assert running.ok is True
    assert control_service.pause(_args(), running) == ControlResult(ok=True, action="pause", message="Pause command sent.")
    assert control_service.resume(_args(), status_service.fetch(_args())) == ControlResult(ok=True, action="resume", message="Resume command sent.")
    assert control_service.stop(_args(), running) == ControlResult(ok=True, action="stop", message="Stop command sent.")
    # Fallback light toggle: on first, then off.
    first_light = control_service.toggle_chamber_light(_args(), _snap("RUNNING"))
    second_light = control_service.toggle_chamber_light(_args(), _snap("RUNNING"))
    assert first_light == ControlResult(ok=True, action="light", message="Chamber light on: command sent.", light_mode="on")
    assert second_light == ControlResult(ok=True, action="light", message="Chamber light off: command sent.", light_mode="off")

    assert ctx.printer.call_count == 1
    assert printer.holds == 1
    assert printer.sent == [
        {"print": {"sequence_id": "7", "command": "pause"}},
        {"print": {"sequence_id": "7", "command": "resume"}},
        {"print": {"sequence_id": "7", "command": "stop"}},
        {
            "system": {
                "sequence_id": "7",
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "on",
                "led_on_time": 500,
                "led_off_time": 500,
            }
        },
        {
            "system": {
                "sequence_id": "7",
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": "off",
                "led_on_time": 500,
                "led_off_time": 500,
            }
        },
    ]
    status_service.close()
    assert printer.releases == 1


def test_device_control_service_captures_failures_without_raising():
    class FailingPrinter:
        def __init__(self, outcome, state="RUNNING"):
            self.outcome = outcome
            self.state = state

        def status(self, **kwargs):
            return dict(_snap(self.state).raw)

        def hold_mqtt(self, **kwargs):
            pass

        def release_mqtt(self):
            pass

        def send_command(self, payload):
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

    # send_command returning False
    ctx_false = MagicMock()
    ctx_false.printer.return_value = FailingPrinter(False)
    svc_false = DeviceControlService(StatusService(ctx=ctx_false))
    res = svc_false.pause(_args(), _snap("RUNNING"))
    assert res.ok is False
    assert "pause" in res.message.lower()
    # Failed light toggle must not flip session fallback.
    light_fail = svc_false.toggle_chamber_light(_args(), _snap("RUNNING"))
    assert light_fail.ok is False
    assert svc_false._last_light_mode is None

    # CommandUnconfirmed
    ctx_unconf = MagicMock()
    ctx_unconf.printer.return_value = FailingPrinter(CommandUnconfirmed("Not acknowledged in 5s."))
    svc_unconf = DeviceControlService(StatusService(ctx=ctx_unconf))
    res_unconf = svc_unconf.stop(_args(), _snap("RUNNING"))
    assert res_unconf.ok is False
    assert "Not acknowledged" in res_unconf.message

    # BambuError / generic Exception
    ctx_boom = MagicMock()
    ctx_boom.printer.return_value = FailingPrinter(BambuError("TLS pin mismatch"), "PAUSE")
    svc_boom = DeviceControlService(StatusService(ctx=ctx_boom))
    res_boom = svc_boom.resume(_args(), _snap("PAUSE"))
    assert res_boom.ok is False
    assert "TLS pin mismatch" in res_boom.message

    # Closed StatusService
    closed_status = StatusService(ctx=ctx_false)
    closed_status.close()
    svc_closed = DeviceControlService(closed_status)
    res_closed = svc_closed.pause(_args(), _snap("RUNNING"))
    assert res_closed.ok is False
    assert "closed" in res_closed.message.lower()


def test_tuideps_exposes_device_control_service():
    deps = TuiDeps()
    control = deps.get_control_service()
    assert isinstance(control, DeviceControlService)
    assert deps.get_control_service() is control
    assert control._status_provider is deps.get_status_provider()

    sentinel = object()
    injected = TuiDeps(control_service=sentinel)
    assert injected.get_control_service() is sentinel


# ---------------------------------------------------------------------------
# Pilot tests: DashboardScreen & MonitorScreen shortcuts + modal guards
# ---------------------------------------------------------------------------


async def test_dashboard_pause_and_resume_confirmation_and_refresh(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 35), _snap("PAUSE", 35), _snap("RUNNING", 36)])
    control = FakeControlService()
    app = PlateApp(_args(), TuiDeps(status_provider=provider, control_service=control, poll_interval=0.01))

    async with app.run_test() as pilot:
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert {"alt+p", "alt+x", "alt+l"} <= _footer_keys(app)

        # Press alt+p while RUNNING -> pause modal
        await pilot.press("alt+p")
        await _settle(pilot)
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.action_name == "pause"
        assert app.screen.focused is app.screen.query_one("#control-cancel")

        calls_before = provider.calls
        app.screen.query_one("#control-confirm", Button).press()
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert ("pause", None) in control.calls
        assert provider.calls > calls_before
        assert "Paused" in tree_text(app.screen.query_one("#topbar"))

        # Press alt+p while PAUSE -> resume modal
        await pilot.press("alt+p")
        await _settle(pilot)
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.action_name == "resume"

        calls_before = provider.calls
        app.screen.query_one("#control-confirm", Button).press()
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert ("resume", None) in control.calls
        assert provider.calls > calls_before
        assert "Printing" in tree_text(app.screen.query_one("#topbar"))


async def test_stop_modal_focuses_cancel_by_default_and_guards_accidental_enter(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 50), _snap("STOP", 50)])
    control = FakeControlService()
    app = PlateApp(_args(), TuiDeps(status_provider=provider, control_service=control, poll_interval=0.01))

    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("alt+x")
        await _settle(pilot)
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.action_name == "stop"
        # Cancel MUST be focused by default so accidental Enter cannot stop the print.
        assert app.screen.focused is app.screen.query_one("#control-cancel")

        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert control.calls == []

        # Escape also cancels without sending stop.
        await pilot.press("alt+x")
        await _settle(pilot)
        assert isinstance(app.screen, ControlConfirmModal)
        await pilot.press("escape")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert control.calls == []

        # Explicit confirm sends stop and refreshes status.
        await pilot.press("alt+x")
        await _settle(pilot)
        calls_before = provider.calls
        app.screen.query_one("#control-confirm", Button).press()
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert control.calls == [("stop", None)]
        assert provider.calls > calls_before


async def test_inactive_state_refuses_pause_and_stop_with_notice(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("IDLE", 0)])
    control = FakeControlService()
    app = PlateApp(_args(), TuiDeps(status_provider=provider, control_service=control, poll_interval=0.01))

    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("alt+p")
        await pilot.pause()
        assert isinstance(app.screen, DashboardScreen)
        await pilot.press("alt+x")
        await pilot.pause()
        assert isinstance(app.screen, DashboardScreen)
        assert control.calls == []
        notices = _notifications(app)
        assert any("No active or paused print" in msg and sev == "warning" for msg, sev in notices)


async def test_chamber_light_toggle_runs_without_modal_on_dashboard_and_monitor(tmp_path):
    _install_ready_settings(tmp_path)
    dash_provider = ScriptedStatus(
        [
            _snap("RUNNING", 20, lights_report=[{"node": "chamber_light", "mode": "off"}]),
            _snap("RUNNING", 21, lights_report=[{"node": "chamber_light", "mode": "on"}]),
        ]
    )
    mon_provider = ScriptedStatus([_snap("RUNNING", 25)])
    control = FakeControlService()
    deps = TuiDeps(
        status_provider=dash_provider,
        monitor_service=MonitorService(mon_provider),
        control_service=control,
        poll_interval=0.05,
    )
    app = PlateApp(_args(), deps)

    async with app.run_test() as pilot:
        await _settle(pilot)
        before_dash = dash_provider.calls
        await pilot.press("alt+l")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert control.calls[-1] == ("light", "on")
        assert dash_provider.calls > before_dash
        assert any("Chamber light on" in msg for msg, _sev in _notifications(app))

        # Switch to MonitorScreen and press alt+l (no lights_report -> uses session fallback -> off)
        await pilot.press("ctrl+w")
        await pilot.pause()
        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        while monitor.polls < 1:
            await pilot.pause()
        assert {"alt+p", "alt+x", "alt+l"} <= _footer_keys(app)
        hint_text = widget_text(monitor.query_one("#monitor-hint", Static))
        assert "Esc" in hint_text and "alt+p" in hint_text and "alt+x" in hint_text and "alt+l" in hint_text
        assert "nothing here can stop it" not in hint_text

        await pilot.press("alt+l")
        await pilot.pause()
        for _ in range(50):
            if len(control.calls) >= 2:
                break
            await pilot.pause()
        assert control.calls[-1] == ("light", "off")
        assert isinstance(app.screen, MonitorScreen)


async def test_monitor_pause_resume_stop_and_mqtt_failure_keeps_polling(tmp_path):
    _install_ready_settings(tmp_path)
    state = {"gcode_state": "RUNNING"}

    class DynamicStatus:
        def __init__(self):
            self.calls = 0

        def fetch(self, args):
            self.calls += 1
            return _snap(state["gcode_state"], 40)

    class StateTrackingControl(FakeControlService):
        def pause(self, args, opened):
            state["gcode_state"] = "PAUSE"
            return super().pause(args, opened)

        def resume(self, args, opened):
            state["gcode_state"] = "RUNNING"
            return super().resume(args, opened)

    mon_provider = DynamicStatus()
    control = StateTrackingControl(
        results={
            "stop": ControlResult(ok=False, action="stop", message="Not acknowledged within 5s."),
        }
    )
    deps = TuiDeps(
        status_provider=ScriptedStatus([_snap("RUNNING", 40)]),
        monitor_service=MonitorService(mon_provider),
        control_service=control,
        poll_interval=0.05,
    )
    app = PlateApp(_args(), deps)

    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("ctrl+w")
        await pilot.pause()
        monitor = app.screen
        assert isinstance(monitor, MonitorScreen)
        while monitor.polls < 1:
            await pilot.pause()

        # Pause on MonitorScreen -> badge transitions to Paused
        await pilot.press("alt+p")
        await pilot.pause()
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.action_name == "pause"
        app.screen.query_one("#control-confirm", Button).press()
        for _ in range(50):
            if app.screen is monitor and "Paused" in tree_text(monitor.query_one("#topbar")):
                break
            await pilot.pause()
        assert app.screen is monitor
        assert ("pause", None) in control.calls
        assert "Paused" in tree_text(monitor.query_one("#topbar"))

        # Resume on MonitorScreen -> badge transitions back to Printing
        await pilot.press("alt+p")
        await pilot.pause()
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.action_name == "resume"
        app.screen.query_one("#control-confirm", Button).press()
        for _ in range(50):
            if app.screen is monitor and "Printing" in tree_text(monitor.query_one("#topbar")):
                break
            await pilot.pause()
        assert app.screen is monitor
        assert ("resume", None) in control.calls
        assert "Printing" in tree_text(monitor.query_one("#topbar"))

        # Stop fails -> inline warning notification, monitor stays responsive and polling
        polls_before = monitor.polls
        await pilot.press("alt+x")
        await pilot.pause()
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.focused is app.screen.query_one("#control-cancel")
        app.screen.query_one("#control-confirm", Button).press()
        for _ in range(50):
            if app.screen is monitor and any("Not acknowledged" in msg for msg, _sev in _notifications(app)):
                break
            await pilot.pause()
        assert app.screen is monitor
        assert any("Not acknowledged" in msg and sev == "warning" for msg, sev in _notifications(app))
        # Polling continues normally after the failed control command.
        for _ in range(50):
            if monitor.polls > polls_before:
                break
            await pilot.pause()
        assert monitor.polls > polls_before


async def test_control_modal_disables_buttons_and_refuses_duplicate_submit(tmp_path):
    _install_ready_settings(tmp_path)
    gate = threading.Event()
    started = threading.Event()
    control = FakeControlService(gate=gate, started=started)
    provider = ScriptedStatus([_snap("RUNNING", 50)])
    app = PlateApp(_args(), TuiDeps(status_provider=provider, control_service=control, poll_interval=0.01))

    try:
        async with app.run_test() as pilot:
            await _settle(pilot)
            await pilot.press("alt+p")
            await _settle(pilot)
            modal = app.screen
            assert isinstance(modal, ControlConfirmModal)
            modal.query_one("#control-confirm", Button).press()
            while not started.is_set():
                await pilot.pause()

            assert modal.busy_with_job is True
            assert all(btn.disabled for btn in modal.query(Button))
            # Duplicate submit, cancel, and help are all refused while in flight.
            modal._submit()
            modal.action_cancel()
            await pilot.press("f1")
            await pilot.pause()
            assert app.screen is modal
            assert len(control.calls) == 1

            gate.set()
            await _settle(pilot)
            assert isinstance(app.screen, DashboardScreen)
    finally:
        gate.set()


async def test_control_modal_and_help_fit_80x24_without_scrolling(tmp_path):
    _install_ready_settings(tmp_path)
    provider = ScriptedStatus([_snap("RUNNING", 50, gcode_file="model [remix] very-long-job-name.gcode.3mf")])
    control = FakeControlService()
    app = PlateApp(_args(), TuiDeps(status_provider=provider, control_service=control, poll_interval=0.01))

    sections = {name: [key for key, _desc in rows] for name, rows in HELP_ROWS}
    assert {"alt+p", "alt+x", "alt+l"} <= set(sections["Dashboard"])

    async with app.run_test(size=_SMALL) as pilot:
        await _settle(pilot)
        await pilot.press("f1")
        await _settle(pilot)
        assert isinstance(app.screen, HelpScreen)
        assert app.screen.query_one("#help-body").max_scroll_y == 0
        await pilot.press("escape")
        await _settle(pilot)

        await pilot.press("alt+x")
        await _settle(pilot)
        modal = app.screen
        assert isinstance(modal, ControlConfirmModal)
        body = modal.query_one("#control-body")
        assert body.outer_size.width <= 80
        assert body.max_scroll_y == 0
        assert "model [remix]" in widget_text(modal.query_one("#control-detail", Static))
        await pilot.press("escape")
        await _settle(pilot)


# ---------------------------------------------------------------------------
# Re-check on confirm, and Cancel as the default
# ---------------------------------------------------------------------------


class LivePrinter:
    """In-memory held printer whose live report can change under an open dialog."""

    def __init__(self, state="RUNNING", percent=50, **raw):
        self.report = dict(_snap(state, percent).raw, **raw)
        self.fresh_reads = 0
        self.sent = []

    def hold_mqtt(self, **kwargs):
        pass

    def release_mqtt(self):
        pass

    def status(self, timeout=None, retries=2, *, require_complete=True, fresh=False):
        self.fresh_reads += fresh
        if isinstance(self.report, Exception):
            raise self.report
        return None if self.report is None else dict(self.report)

    def send_command(self, payload):
        self.sent.append(json.loads(payload)["print"]["command"])
        return True


def _live_app(printer):
    ctx = MagicMock()
    ctx.printer.return_value = printer
    return PlateApp(_args(), TuiDeps(status_provider=StatusService(ctx=ctx), poll_interval=0.01))


def _with(snap, **raw):
    return StatusSnapshot(ok=True, raw=dict(snap.raw, **raw))


@pytest.mark.parametrize(
    ("action", "opened", "fresh"),
    [
        ("pause", _snap("RUNNING", 40), _snap("RUNNING", 41)),
        ("resume", _snap("PAUSE", 40), _snap("PAUSE", 40)),
        ("stop", _snap("RUNNING", 40), _snap("PAUSE", 40)),
        # Counters may be left over from the previous job while preparing.
        ("stop", _snap("PREPARE", 100), _snap("RUNNING", 0)),
        # An id that is only now reported does not make it another job.
        ("stop", _with(_snap(), task_id="0"), _with(_snap(), task_id="77")),
    ],
)
def test_control_refusal_allows_the_same_job(action, opened, fresh):
    assert control_refusal(action, opened, fresh) is None


@pytest.mark.parametrize(
    ("action", "opened", "fresh", "expected"),
    [
        ("stop", _snap("RUNNING"), StatusSnapshot(ok=False, error="timeout"), "Could not re-check"),
        ("stop", _snap("RUNNING"), _snap("FINISH", 100), "No active or paused print"),
        ("pause", _snap("RUNNING"), _snap("PAUSE"), "already paused"),
        ("resume", _snap("PAUSE"), _snap("RUNNING"), "already running"),
        ("stop", _snap(gcode_file="a.3mf"), _snap(gcode_file="b.3mf"), "job changed"),
        ("stop", _snap(gcode_file=""), _snap(), "job changed"),
        # Same file, started again.
        ("stop", _snap("RUNNING", 50), _snap("RUNNING", 2), "job changed"),
        ("stop", _with(_snap(), layer_num=9), _with(_snap(), layer_num=1), "job changed"),
        ("stop", _snap("RUNNING", 50), _snap("PREPARE", 50), "job changed"),
        ("stop", _with(_snap(), task_id="1"), _with(_snap(), task_id="2"), "job changed"),
        ("stop", _with(_snap(), gcode_start_time="10"), _with(_snap(), gcode_start_time="20"), "job changed"),
    ],
)
def test_control_refusal_blocks_a_stale_confirmation(action, opened, fresh, expected):
    message = control_refusal(action, opened, fresh)
    assert message is not None
    assert expected in message
    assert f"The {action} command was not sent." in message


@pytest.mark.parametrize("screen", ["dashboard", "monitor"])
async def test_stop_dialog_left_open_cannot_stop_a_newer_job(tmp_path, screen):
    _install_ready_settings(tmp_path)
    printer = LivePrinter("RUNNING", 90, gcode_file="old.gcode.3mf")
    app = _live_app(printer)

    async with app.run_test() as pilot:
        await _settle(pilot)
        if screen == "monitor":
            await pilot.press("ctrl+w")
            await pilot.pause()
            while app.screen.polls < 1:
                await pilot.pause()
        parent = app.screen
        assert isinstance(parent, MonitorScreen if screen == "monitor" else DashboardScreen)
        await pilot.press("alt+x")
        await pilot.pause()
        modal = app.screen
        assert isinstance(modal, ControlConfirmModal)

        # The old job ends and another one starts while the dialog is open.
        printer.report = dict(_snap("RUNNING", 1, gcode_file="new.gcode.3mf").raw)
        modal.query_one("#control-confirm", Button).press()
        for _ in range(200):
            if app.screen is parent and "new" in tree_text(parent):
                break
            await pilot.pause()
        assert app.screen is parent
        assert printer.fresh_reads == 1
        assert printer.sent == []
        assert any("job changed" in msg and sev == "warning" for msg, sev in _notifications(app))

        # The refusal refreshed the screen, so stopping the new job on purpose works.
        await pilot.press("alt+x")
        await pilot.pause()
        assert "new" in widget_text(app.screen.query_one("#control-detail", Static))
        app.screen.query_one("#control-confirm", Button).press()
        for _ in range(200):
            if printer.sent and app.screen is parent:
                break
            await pilot.pause()
        assert printer.sent == ["stop"]


@pytest.mark.parametrize("report", [None, BambuError("connection lost")])
@pytest.mark.parametrize("action", ["pause", "resume", "stop"])
def test_unreadable_printer_on_confirm_sends_nothing(action, report):
    printer = LivePrinter()
    printer.report = report
    ctx = MagicMock()
    ctx.printer.return_value = printer
    service = DeviceControlService(StatusService(ctx=ctx))

    result = getattr(service, action)(_args(), _snap("PAUSE" if action == "resume" else "RUNNING"))

    assert result.ok is False
    assert printer.fresh_reads == 1
    assert printer.sent == []


@pytest.mark.parametrize(("state", "action"), [("RUNNING", "pause"), ("PAUSE", "resume")])
async def test_pause_and_resume_shortcut_then_enter_sends_nothing(tmp_path, state, action):
    _install_ready_settings(tmp_path)
    printer = LivePrinter(state)
    app = _live_app(printer)

    async with app.run_test() as pilot:
        await _settle(pilot)
        await pilot.press("alt+p")
        await _settle(pilot)
        assert isinstance(app.screen, ControlConfirmModal)
        assert app.screen.action_name == action
        assert app.screen.focused is app.screen.query_one("#control-cancel")
        await pilot.press("enter")
        await _settle(pilot)
        assert isinstance(app.screen, DashboardScreen)
        assert printer.sent == []

        await pilot.press("alt+p")
        await _settle(pilot)
        app.screen.query_one("#control-confirm", Button).press()
        await _settle(pilot)
        assert printer.sent == [action]
