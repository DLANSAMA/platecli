"""Textual pilot tests for the read-only dashboard (bambu_cli.tui).

Driven headlessly via ``PlateApp(...).run_test()`` with an injected ``TuiDeps``
carrying scripted fakes — no real MQTT, no sleeps. One case builds a real
``StatusService`` against the ``--sim`` transport to prove the end-to-end path.
These run headless on Linux/macOS/Windows CI (no PTY assumptions).
"""

from __future__ import annotations

import argparse

import pytest

pytest.importorskip("textual")

from bambu_cli import context as _context  # noqa: E402
from bambu_cli.context import RuntimeContext, Settings  # noqa: E402
from bambu_cli.tui.app import PlateApp  # noqa: E402
from bambu_cli.tui.deps import TuiDeps  # noqa: E402
from bambu_cli.tui.services import StatusService, StatusSnapshot  # noqa: E402
from tests.tui_text import tree_text  # noqa: E402

# A representative IDLE snapshot with a populated AMS, shaped like parse_ams output.
_IDLE_SNAPSHOT = StatusSnapshot(
    ok=True,
    raw={
        "gcode_state": "IDLE",
        "mc_percent": 0,
        "nozzle_temper": 25,
        "nozzle_target_temper": 0,
        "bed_temper": 25,
        "bed_target_temper": 0,
        "wifi_signal": "-42dBm",
    },
    ams={
        "active_tray": 0,
        "units": [
            {
                "id": 0,
                "humidity": 5,
                "temp": 26.0,
                "trays": [
                    {"slot": 0, "type": "PLA", "color": "F2F2F2", "remain": 90, "empty": False, "active": True},
                    {"slot": 1, "type": "PETG", "color": "0A0AC8", "remain": 60, "empty": False, "active": False},
                    {"slot": 2, "type": None, "color": None, "remain": None, "empty": True, "active": False},
                    {"slot": 3, "type": "TPU", "color": "000000", "remain": 45, "empty": False, "active": False},
                ],
            }
        ],
    },
)

class FakeStatusProvider:
    """Returns scripted snapshots; records how many fetches happened."""

    def __init__(self, snapshots):
        self._snapshots = list(snapshots)
        self.calls = 0

    def fetch(self, args):
        self.calls += 1
        idx = min(self.calls - 1, len(self._snapshots) - 1)
        return self._snapshots[idx]

def _args(**kwargs):
    base = {"cmd": "tui", "sim": False, "json": False, "verbose": False}
    base.update(kwargs)
    return argparse.Namespace(**base)

def _all_text(app):
    """Everything the dashboard shows: top bar, job panel, heaters, AMS.

    Textual 8's ``App.query`` does not descend into the active screen;
    walk the screen itself.
    """
    return tree_text(app.screen)

@pytest.fixture(autouse=True)
def _reset_context():
    saved = _context.get_current()
    yield
    _context.set_current(saved)

async def test_dashboard_renders_status_and_ams():
    provider = FakeStatusProvider([_IDLE_SNAPSHOT])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    # The state in words (never the raw firmware name), and every loaded tray.
    assert "Idle" in text
    assert "IDLE" not in text
    assert "PLA" in text
    assert "PETG" in text
    assert "TPU" in text
    assert provider.calls >= 1

async def test_r_key_triggers_a_refresh():
    provider = FakeStatusProvider([_IDLE_SNAPSHOT])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        before = provider.calls
        await pilot.press("ctrl+r")
        await pilot.pause()
    assert provider.calls > before

async def test_q_key_quits():
    provider = FakeStatusProvider([_IDLE_SNAPSHOT])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()
    # The app is no longer running after quit.
    assert app.is_running is False

async def test_unreachable_printer_renders_error_state():
    bad = StatusSnapshot(ok=False, error="Printer unreachable (timeout).")
    provider = FakeStatusProvider([bad])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    assert "unreachable" in text.lower()

async def test_dashboard_against_sim_transport():
    """End-to-end sim path: real StatusService + simulation-mode printer."""
    _context.set_current(
        RuntimeContext(
            settings=Settings.from_config(
                {
                    "printer_ip": "127.0.0.1",
                    "serial": "SIMSERIAL",
                    "access_code": "SIMCODE",
                }
            ),
            simulation=True,
        )
    )
    deps = TuiDeps(status_provider=StatusService())
    app = PlateApp(_args(sim=True), deps)
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    # The sim MQTT payload reports IDLE with a PLA/PETG/TPU AMS.
    assert "Idle" in text
    assert "Simulated" in text
    assert "PLA" in text

# --- printer-supplied text is data, never Rich markup ----------------------
#
# The job panel and the tray cards carry strings the *printer* chose: the name
# of the job it is running, the filament type in a tray. A ``str`` handed to a
# Static or a border title is markup-parsed, which both eats content
# ("model [remix].stl" renders as "model .stl") and can raise ``MarkupError``
# mid-render on a name shaped like a closing tag. Passing ``Text`` (or
# ``markup=False``) is what stops both.

def _bracketed_file_snapshot(name, key="gcode_file"):
    return StatusSnapshot(
        ok=True,
        raw={
            "gcode_state": "RUNNING",
            "mc_percent": 42,
            "nozzle_temper": 220,
            "bed_temper": 60,
            key: name,
        },
        ams={"units": []},
    )

def _tray_type_snapshot(ftype):
    return StatusSnapshot(
        ok=True,
        raw={"gcode_state": "IDLE", "mc_percent": 0},
        ams={
            "active_tray": 0,
            "units": [
                {
                    "id": 0,
                    "trays": [
                        {"slot": 0, "type": ftype, "color": "F2F2F2", "remain": 90, "empty": False, "active": True},
                    ],
                }
            ],
        },
    )

async def test_status_panel_renders_a_bracketed_filename_verbatim():
    """A "[remix]" tag in the running file's name must survive to the screen."""
    provider = FakeStatusProvider([_bracketed_file_snapshot("model [remix].stl")])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    assert "model [remix].stl" in text

async def test_status_panel_survives_a_markup_shaped_job_name():
    """A closing-tag shape must not blow the render up (MarkupError)."""
    provider = FakeStatusProvider([_bracketed_file_snapshot("a[/b]c", key="subtask_name")])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)  # raises rich.errors.MarkupError against a str title
    assert "a[/b]c" in text


async def test_a_markup_shaped_file_path_shows_its_last_part():
    """gcode_file is a path on the printer: the job is its last part, still verbatim."""
    provider = FakeStatusProvider([_bracketed_file_snapshot("/sdcard/x[/b]c [remix].gcode.3mf")])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    assert "b]c [remix]" in text

async def test_ams_panel_renders_a_bracketed_filament_type_verbatim():
    provider = FakeStatusProvider([_tray_type_snapshot("PLA [matte]")])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    assert "PLA [matte]" in text

async def test_ams_panel_survives_a_markup_shaped_filament_type():
    provider = FakeStatusProvider([_tray_type_snapshot("a[/b]c")])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        text = _all_text(app)
    assert "a[/b]c" in text

async def test_dashboard_timer_disarms_on_suspend_and_unmount():
    """A leaked interval would trip ResourceWarning-as-error in CI."""
    provider = FakeStatusProvider([_IDLE_SNAPSHOT])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        dash = app.screen
        assert dash._timer is not None
        dash.on_screen_suspend()
        assert dash._timer is None
        dash.on_screen_resume()
        assert dash._timer is not None
    assert dash._timer is None

async def test_quit_releases_the_status_provider():
    closed = []

    class ClosingProvider(FakeStatusProvider):
        def close(self):
            closed.append(True)

    provider = ClosingProvider([_IDLE_SNAPSHOT])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        await pilot.press("ctrl+q")
        await pilot.pause()
    assert closed


async def test_quit_does_not_stall_event_loop_during_slow_status_fetch():
    import asyncio
    import threading
    import time

    from bambu_cli.printer import BambuPrinter

    pushall_sent = threading.Event()

    class SilentMqttClient:
        def __init__(self):
            self.on_connect = None
            self.on_disconnect = None
            self.on_message = None
            self.on_publish = None

        def user_data_set(self, data):
            pass

        def connect(self, host, port, keepalive=10):
            if self.on_connect:
                self.on_connect(self, None, None, 0)

        def subscribe(self, topic):
            pass

        def publish(self, topic, payload, qos=0):
            pushall_sent.set()
            return None

        def loop_start(self):
            pass

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    printer = BambuPrinter(ip="192.168.1.9", serial="01S", access_code="code")
    printer.mqtt_timeout = 3.0
    printer.hold_mqtt(client_factory=lambda _p: SilentMqttClient())

    class _Ctx:
        def printer(self):
            return printer

    closed: list[bool] = []

    class TrackingStatusService(StatusService):
        def close(self) -> None:
            closed.append(True)
            super().close()

    provider = TrackingStatusService(ctx=_Ctx())
    app = PlateApp(_args(), TuiDeps(status_provider=provider))

    max_gap = 0.0
    measuring = False
    stop_heartbeat = False
    hb_started = asyncio.Event()

    async def heartbeat():
        nonlocal max_gap
        hb_started.set()
        last = time.perf_counter()
        while not stop_heartbeat:
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            if measuring:
                max_gap = max(max_gap, now - last)
            last = now

    async with app.run_test() as pilot:
        # Wait until the background dashboard worker is actively blocked in MqttSession.get_status.
        for _ in range(100):
            if pushall_sent.is_set():
                break
            await asyncio.sleep(0.01)
        assert pushall_sent.is_set()
        # Let initial dashboard mount/layout settle before measuring quit-time stalls.
        await pilot.pause()

        hb_task = asyncio.create_task(heartbeat())
        await hb_started.wait()
        await asyncio.sleep(0)

        t0 = time.perf_counter()
        measuring = True
        await pilot.press("ctrl+q")
        await pilot.pause()
        measuring = False
        quit_elapsed = time.perf_counter() - t0

        stop_heartbeat = True
        await hb_task

    assert app.is_running is False
    assert closed
    # A blocking quit would stall the loop for ~mqtt_timeout (3.0s); leave headroom for slow CI runners.
    assert max_gap < 0.75
    assert quit_elapsed < 1.5


def test_status_service_fetch_uses_zero_retries_while_printer_defaults_to_two():
    import inspect
    from unittest.mock import MagicMock

    from bambu_cli.printer import BambuPrinter
    from bambu_cli.protocols import mqtt_cmd
    from bambu_cli.protocols.mqtt_session import MqttSession

    assert inspect.signature(BambuPrinter.status).parameters["retries"].default == 2
    assert inspect.signature(mqtt_cmd.get_status).parameters["retries"].default == 2
    assert inspect.signature(MqttSession.get_status).parameters["retries"].default == 2

    recorded: list[int | None] = []

    class RecordingPrinter:
        def hold_mqtt(self, **kwargs):
            pass

        def release_mqtt(self):
            pass

        def status(self, timeout=None, retries=2, *, require_complete=True):
            recorded.append(retries)
            return {
                "gcode_state": "IDLE",
                "mc_percent": 0,
                "bed_temper": 25.0,
                "nozzle_temper": 25.0,
            }

    ctx = MagicMock()
    ctx.printer.return_value = RecordingPrinter()
    service = StatusService(ctx=ctx)
    snap = service.fetch(_args())
    service.close()

    assert snap.ok is True
    assert recorded == [0]


def test_status_service_fetch_fails_fast_on_connection_refused(monkeypatch):
    import time
    from unittest.mock import MagicMock

    from bambu_cli.printer import BambuPrinter
    from bambu_cli.protocols import mqtt as mqtt_mod

    attempts = 0

    class RefusingClient:
        on_connect = None
        on_disconnect = None
        on_message = None
        on_publish = None

        def user_data_set(self, data):
            pass

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    def fake_connect(_printer, _client):
        nonlocal attempts
        attempts += 1
        raise ConnectionRefusedError("Connection refused")

    monkeypatch.setattr(mqtt_mod, "create_mqtt_client", lambda _p: RefusingClient())
    monkeypatch.setattr(mqtt_mod, "_mqtt_connect", fake_connect)

    printer = BambuPrinter(ip="127.0.0.1", serial="SER123", access_code="12345678")
    ctx = MagicMock()
    ctx.printer.return_value = printer
    service = StatusService(ctx=ctx)
    try:
        t0 = time.perf_counter()
        snap = service.fetch(_args())
        elapsed = time.perf_counter() - t0
    finally:
        service.close()

    assert snap.ok is False
    assert attempts == 1
    assert elapsed < 0.05


async def test_ams_strip_rapid_shape_changes_no_duplicate_id_or_mount_race():
    """Rapidly switching AmsStrip between 0, 4, and 8 trays in a live pilot never races or duplicates widgets."""
    from bambu_cli.tui.services import AmsUnitView, AmsView, TrayView
    from bambu_cli.tui.widgets.ams_strip import AmsStrip, AmsUnitBox, TrayCard

    def _unit(unit_idx: int, prefix: str) -> AmsUnitView:
        return AmsUnitView(
            title=f"AMS {prefix}",
            detail="humidity 4 · 25 °C",
            trays=tuple(
                TrayView(
                    label=f"{prefix}{slot + 1}",
                    material="PLA",
                    swatch="#F2F2F2",
                    ink="#000000",
                    remain=80,
                    active=(unit_idx == 0 and slot == 0),
                    empty=False,
                )
                for slot in range(4)
            ),
        )

    view_0 = None
    view_4 = AmsView(units=(_unit(0, "A"),), external=None)
    view_8 = AmsView(units=(_unit(0, "A"), _unit(1, "B")), external=None)

    provider = FakeStatusProvider([_IDLE_SNAPSHOT])
    app = PlateApp(_args(), TuiDeps(status_provider=provider))
    async with app.run_test() as pilot:
        await pilot.pause()
        strip = app.screen.query_one("#ams-panel", AmsStrip)
        for view in (view_0, view_4, view_8, view_0, view_8, view_4, view_0, view_8):
            strip.show(view, reachable=True)
        await pilot.pause()
        await pilot.pause()

        assert len(strip.query(AmsUnitBox)) == 2
        assert len(strip.query(TrayCard)) == 8

        # Switch rapidly back to 0 trays, then 4 trays.
        strip.show(view_0, reachable=False)
        strip.show(view_4, reachable=True)
        strip.show(view_0, reachable=False)
        await pilot.pause()
        await pilot.pause()

        assert len(strip.query(AmsUnitBox)) == 0
        assert len(strip.query(TrayCard)) == 0
        assert "offline" in _all_text(app).lower()
