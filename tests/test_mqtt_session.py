"""Reusable MQTT session: one TLS client across status/send_command."""

from __future__ import annotations

import json
import time
from unittest.mock import MagicMock

import pytest

from bambu_cli.errors import PrinterStatusIncomplete
from bambu_cli.printer import BambuPrinter
from bambu_cli.protocols.mqtt import get_status, get_version, send_command
from bambu_cli.protocols.mqtt_session import MqttSession

_FULL = {
    "gcode_state": "IDLE",
    "mc_percent": 0,
    "bed_temper": 25.0,
    "nozzle_temper": 25.0,
}


class FakeBrokerClient:
    """In-memory paho stand-in: connect/publish drive the session callbacks."""

    def __init__(self, *, status_replies=None, version_reply=None, connect_rc=0, double_connect=False):
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None
        self.on_publish = None
        self.connects = 0
        self.disconnects = 0
        self.publishes: list[tuple] = []
        self.subscribes: list[str] = []
        self.loop_started = False
        self._connected = False
        self._status_replies = list(status_replies or [])
        self._status_repeat = None if status_replies else {"print": dict(_FULL)}
        self._version_reply = version_reply
        self._connect_rc = connect_rc
        self._double_connect = double_connect

    def user_data_set(self, data):
        pass

    def connect(self, host, port, keepalive=10):
        self.connects += 1
        self._connected = self._connect_rc == 0
        if self.on_connect:
            self.on_connect(self, None, None, self._connect_rc)
            if self._double_connect and self._connect_rc == 0:
                self.on_connect(self, None, None, 0)

    def subscribe(self, topic):
        self.subscribes.append(topic)

    def publish(self, topic, payload, qos=0):
        self.publishes.append((topic, payload, qos))
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            data = {}
        if isinstance(data, dict) and "pushing" in data:
            reply = self._status_replies.pop(0) if self._status_replies else self._status_repeat
            if reply is not None:
                self._deliver(reply)
        elif isinstance(data, dict) and isinstance(data.get("info"), dict) and self._version_reply is not None:
            self._deliver(self._version_reply)
        if self.on_publish:
            self.on_publish(self, None, 1)
        return MagicMock(rc=0)

    def _deliver(self, payload):
        if self.on_message is None:
            return
        msg = MagicMock()
        raw = payload if isinstance(payload, (bytes, bytearray)) else json.dumps(payload).encode()
        msg.payload = raw
        self.on_message(self, None, msg)

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_started = False

    def disconnect(self):
        self.disconnects += 1
        self._connected = False
        if self.on_disconnect:
            self.on_disconnect(self, None, 0)

    def force_drop(self):
        self._connected = False
        if self.on_disconnect:
            self.on_disconnect(self, None, 0)

    def is_connected(self):
        return self._connected


def _printer(**kwargs):
    return BambuPrinter(
        ip="192.168.1.9",
        serial="01S",
        access_code="code",
        **kwargs,
    )


def _held(printer, factory, sleep=lambda _s: None):
    session = MqttSession(printer, client_factory=factory, sleep=sleep)
    printer._mqtt_session = session
    return session


def test_hold_mqtt_is_noop_in_simulation():
    printer = _printer(simulation_mode=True)
    printer.hold_mqtt()
    assert printer.mqtt_held is False
    assert printer.status()["gcode_state"] == "IDLE"
    printer.release_mqtt()


def test_two_status_calls_reuse_one_client():
    clients = []

    def factory(_printer):
        client = FakeBrokerClient()
        clients.append(client)
        return client

    printer = _printer()
    _held(printer, factory)
    first = get_status(printer, timeout=1)
    second = get_status(printer, timeout=1)
    assert first["gcode_state"] == "IDLE"
    assert second["gcode_state"] == "IDLE"
    assert len(clients) == 1
    assert clients[0].connects == 1
    assert clients[0].disconnects == 0
    assert len([p for p in clients[0].publishes if "pushall" in str(p[1])]) == 2
    printer.release_mqtt()
    assert clients[0].disconnects == 1
    assert printer.mqtt_held is False


def test_drop_reconnects_on_next_status():
    clients = []

    def factory(_printer):
        client = FakeBrokerClient()
        clients.append(client)
        return client

    printer = _printer()
    _held(printer, factory)
    assert get_status(printer, timeout=1)["mc_percent"] == 0
    clients[0].force_drop()
    assert get_status(printer, timeout=1)["gcode_state"] == "IDLE"
    assert len(clients) == 2
    assert clients[0].disconnects >= 1
    printer.release_mqtt()


def test_send_command_on_connect_publishes_once():
    clients = []

    def factory(_printer):
        client = FakeBrokerClient(double_connect=True)
        clients.append(client)
        return client

    printer = _printer()
    _held(printer, factory)
    assert send_command(printer, '{"print":{"command":"pause"}}', timeout=1) is True
    command_publishes = [p for p in clients[0].publishes if p[2] == 1]
    assert len(command_publishes) == 1
    printer.release_mqtt()


def test_reconnect_after_command_does_not_republish():
    clients = []

    def factory(_printer):
        client = FakeBrokerClient()
        clients.append(client)
        return client

    printer = _printer()
    _held(printer, factory)
    assert send_command(printer, '{"print":{"command":"pause"}}', timeout=1) is True
    clients[0].force_drop()
    assert get_status(printer, timeout=1) is not None
    pause_publishes = [
        payload
        for _topic, payload, qos in clients[0].publishes + clients[1].publishes
        if qos == 1 and "pause" in str(payload)
    ]
    assert len(pause_publishes) == 1
    printer.release_mqtt()


def test_oneshot_status_still_disconnects():
    clients = []

    def factory(_printer):
        client = FakeBrokerClient()
        clients.append(client)
        return client

    printer = _printer()
    from unittest.mock import patch

    with patch("bambu_cli.protocols.mqtt.create_mqtt_client", side_effect=factory):
        result = get_status(printer, timeout=1)
    assert result["gcode_state"] == "IDLE"
    assert len(clients) == 1
    assert clients[0].disconnects == 1


def test_session_incomplete_raises():
    def factory(_printer):
        return FakeBrokerClient(status_replies=[{"print": {"wifi_signal": "-40dBm"}}] * 4)

    printer = _printer()
    _held(printer, factory)
    try:
        get_status(printer, timeout=0.01, retries=0)
        raise AssertionError("expected PrinterStatusIncomplete")
    except PrinterStatusIncomplete as exc:
        assert "missing" in str(exc).lower()
    printer.release_mqtt()


def test_session_returns_cached_complete_when_pushall_silent():
    """Background reports already filled state; a silent pushall must not raise."""

    def factory(_printer):
        return FakeBrokerClient(status_replies=[None])

    printer = _printer()
    session = _held(printer, factory)
    assert session.ensure_connected(1)
    session._print_state.update(_FULL)
    session._print_state_at = time.monotonic()
    result = get_status(printer, timeout=0.01, retries=0)
    assert result is not None
    assert result["gcode_state"] == "IDLE"
    assert result["mc_percent"] == 0
    printer.release_mqtt()


def test_session_second_status_uses_cache_if_pushall_times_out():
    def factory(_printer):
        return FakeBrokerClient(status_replies=[{"print": dict(_FULL)}, None, None])

    printer = _printer()
    _held(printer, factory)
    first = get_status(printer, timeout=0.01, retries=0)
    second = get_status(printer, timeout=0.01, retries=0)
    assert first is not None and first["gcode_state"] == "IDLE"
    assert second is not None and second["gcode_state"] == "IDLE"
    printer.release_mqtt()


def test_session_liveness_accepts_partial():
    def factory(_printer):
        return FakeBrokerClient(status_replies=[{"print": {"wifi_signal": "-40dBm"}}])

    printer = _printer()
    _held(printer, factory)
    result = get_status(printer, timeout=1, retries=0, require_complete=False)
    assert result == {"wifi_signal": "-40dBm"}
    printer.release_mqtt()


def test_session_get_version():
    def factory(_printer):
        return FakeBrokerClient(
            version_reply={"info": {"command": "get_version", "module": [{"name": "ota", "sw_ver": "1.0"}]}}
        )

    printer = _printer()
    _held(printer, factory)
    assert get_version(printer, timeout=1) == [{"name": "ota", "sw_ver": "1.0"}]
    printer.release_mqtt()


def test_session_get_version_timeout_returns_none():
    def factory(_printer):
        return FakeBrokerClient(version_reply=None)

    printer = _printer()
    _held(printer, factory)
    assert get_version(printer, timeout=0.01, retries=0) is None
    printer.release_mqtt()


def test_ready_snapshot_rejects_empty_and_incomplete():
    printer = _printer()
    session = _held(printer, lambda _p: FakeBrokerClient(status_replies=[None]))
    assert session.ensure_connected(1)
    assert session._ready_snapshot(require_complete=True) is None
    session._print_state.update({"wifi_signal": "-40dBm"})
    session._print_state_at = time.monotonic()
    assert session._ready_snapshot(require_complete=True) is None
    assert session._ready_snapshot(require_complete=False) == {"wifi_signal": "-40dBm"}
    printer.release_mqtt()


def test_connect_rc_failure_returns_none():
    def factory(_printer):
        return FakeBrokerClient(connect_rc=4)

    printer = _printer()
    _held(printer, factory)
    assert get_status(printer, timeout=1, retries=0) is None
    assert send_command(printer, "{}", timeout=1, retries=0) is False
    printer.release_mqtt()


def test_oserror_on_connect_retries_then_succeeds():
    calls = {"n": 0}

    def factory(_printer):
        calls["n"] += 1
        if calls["n"] == 1:

            class Boom:
                def user_data_set(self, data):
                    pass

                def connect(self, *args, **kwargs):
                    raise OSError("down")

                def loop_start(self):
                    pass

                def loop_stop(self):
                    pass

                def disconnect(self):
                    pass

            return Boom()
        return FakeBrokerClient()

    printer = _printer()
    _held(printer, factory)
    assert get_status(printer, timeout=1, retries=1)["gcode_state"] == "IDLE"
    assert calls["n"] == 2
    printer.release_mqtt()


def test_status_timeout_then_retry_succeeds():
    def factory(_printer):
        return FakeBrokerClient(status_replies=[None, {"print": dict(_FULL)}])

    printer = _printer()
    _held(printer, factory)
    result = get_status(printer, timeout=0.01, retries=1)
    assert result is not None
    assert result["gcode_state"] == "IDLE"
    printer.release_mqtt()


def test_hold_mqtt_and_release_are_idempotent():
    printer = _printer()
    created = []

    def factory(_printer):
        created.append(FakeBrokerClient())
        return created[-1]

    printer.hold_mqtt(client_factory=factory)
    printer.hold_mqtt(client_factory=factory)
    assert printer.mqtt_held is True
    get_status(printer, timeout=1)
    assert len(created) == 1
    printer.release_mqtt()
    printer.release_mqtt()
    assert printer.mqtt_held is False
    assert created[0].disconnects == 1


def test_subscribe_failure_in_on_connect_returns_false():
    class SubFailClient(FakeBrokerClient):
        def subscribe(self, topic):
            raise RuntimeError("subscribe failed")

    clients = []

    def factory(_printer):
        client = SubFailClient()
        clients.append(client)
        return client

    printer = _printer()
    session = _held(printer, factory)
    try:
        session._pending_payload = '{"print":{"command":"pause"}}'
        assert session.ensure_connected(1) is False
        assert session._live is False
        assert session._command_issued is False
        assert clients[0].publishes == []
    finally:
        printer.release_mqtt()


def test_send_command_ignores_unrelated_and_pushall_mids():
    import threading
    from types import SimpleNamespace

    class MidTrackingClient(FakeBrokerClient):
        def __init__(self):
            super().__init__()
            self._next_mid = 10
            self.command_published = threading.Event()

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            mid = self._next_mid
            self._next_mid += 1
            data = json.loads(payload)
            if isinstance(data, dict) and "pushing" in data:
                self._deliver({"print": dict(_FULL)})
                return SimpleNamespace(rc=0, mid=mid)
            self.command_published.set()
            return SimpleNamespace(rc=0, mid=mid)

    client = MidTrackingClient()
    printer = _printer()
    session = _held(printer, lambda _p: client)
    try:
        assert get_status(printer, timeout=1) is not None
        pushall_mid = 10

        result_holder = []

        def run_cmd():
            result_holder.append(send_command(printer, '{"print":{"command":"pause"}}', timeout=2, retries=0))

        t = threading.Thread(target=run_cmd)
        t.start()
        assert client.command_published.wait(timeout=1.0)
        # Wait briefly until _issue_pending records _pending_mid.
        deadline = threading.Event()
        while session._pending_mid is None:
            deadline.wait(0.005)
        cmd_mid = session._pending_mid

        # Unrelated pushall mid and another wrong integer mid must be ignored.
        client.on_publish(client, None, pushall_mid)
        assert session._publish_event.is_set() is False
        client.on_publish(client, None, cmd_mid + 99)
        assert session._publish_event.is_set() is False

        # Matching mid resolves send_command.
        client.on_publish(client, None, cmd_mid)
        t.join(timeout=1.0)
        assert not t.is_alive()
        assert result_holder == [True]
    finally:
        printer.release_mqtt()


def test_on_publish_ignored_when_no_command_issued():
    printer = _printer()
    session = _held(printer, lambda _p: FakeBrokerClient())
    try:
        assert session.ensure_connected(1)
        session._publish_ok = False
        session._publish_event.clear()
        session._on_publish(session._client, None, 1)
        assert session._publish_event.is_set() is False
        assert session._publish_ok is False
    finally:
        printer.release_mqtt()


class _PrintBrokerClient(FakeBrokerClient):
    """FakeBrokerClient that also scripts replies to ``project_file`` publishes."""

    def __init__(self, *, print_replies=None, publish_rc=0, publish_exc=None, delayed_replies=None, **kwargs):
        super().__init__(**kwargs)
        self._print_replies = list(print_replies or [])
        self._publish_rc = publish_rc
        self._publish_exc = publish_exc
        self._delayed_replies = list(delayed_replies or [])

    def publish(self, topic, payload, qos=0):
        try:
            data = json.loads(payload)
        except (TypeError, ValueError):
            data = {}
        is_print = (
            isinstance(data, dict)
            and isinstance(data.get("print"), dict)
            and (data["print"].get("command") == "project_file")
        )
        if not is_print:
            return super().publish(topic, payload, qos=qos)
        self.publishes.append((topic, payload, qos))
        if self._publish_exc is not None:
            raise self._publish_exc
        for reply in self._print_replies:
            self._deliver(reply)
        if self._delayed_replies:
            import threading

            def _send_delayed():
                for delay_s, reply in self._delayed_replies:
                    threading.Event().wait(delay_s)
                    self._deliver(reply)

            threading.Thread(target=_send_delayed, daemon=True).start()
        return MagicMock(rc=self._publish_rc, mid=42)


_PRINT_PAYLOAD = json.dumps({"print": {"sequence_id": "1", "command": "project_file", "file": "cube.3mf"}})


def test_send_print_command_reuses_held_session_with_qos_1():
    from bambu_cli.protocols import mqtt_print

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(
            print_replies=[{"print": {"command": "project_file", "result": "success"}}],
        )
        clients.append(client)
        return client

    printer = _printer()
    session = _held(printer, factory)
    try:
        assert get_status(printer, timeout=1) is not None
        mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.2)
        assert len(clients) == 1
        print_pubs = [p for p in clients[0].publishes if p[2] == 1 and "project_file" in str(p[1])]
        assert len(print_pubs) == 1
        assert print_pubs[0][0] == f"device/{printer.serial}/request"
        assert session._print_ack_collector is None
        # Subsequent status/get_version on same session still works with no stale collector state.
        assert get_status(printer, timeout=1) is not None
        assert len(clients) == 1
    finally:
        printer.release_mqtt()


def test_send_print_command_timeout_after_publish_aborts_unconfirmed_and_resets_client():
    import pytest

    from bambu_cli.constants import EXIT_TIMEOUT
    from bambu_cli.errors import BambuError
    from bambu_cli.protocols import mqtt_print

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(print_replies=[])
        clients.append(client)
        return client

    printer = _printer()
    session = _held(printer, factory)
    try:
        assert session.ensure_connected(1)
        with pytest.raises(BambuError) as caught:
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=-4.95)
        assert caught.value.exit_code == EXIT_TIMEOUT
        assert caught.value.extra["printed"] is None
        assert caught.value.extra["sent"] is True
        assert caught.value.extra["acknowledged"] is False
        # Client must be torn down so paho's in-flight QoS-1 queue cannot resend.
        assert session._client is None
        assert clients[0].disconnects == 1
        assert session._print_ack_collector is None
        # Published strictly once (never retried).
        assert len([p for p in clients[0].publishes if p[2] == 1]) == 1
    finally:
        printer.release_mqtt()


def test_send_print_command_socket_error_after_publish_aborts_unconfirmed_and_resets_client():
    from unittest.mock import patch

    import pytest

    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.errors import BambuError
    from bambu_cli.protocols import mqtt_print
    from bambu_cli.protocols.print_ack import PrintAckCollector

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(print_replies=[])
        clients.append(client)
        return client

    class _ErrorAfterPublishWake:
        def set(self):
            return None

        def is_set(self):
            return False

        def wait(self, _timeout=None):
            raise OSError("broken pipe")

    printer = _printer()
    session = _held(printer, factory)
    try:
        assert session.ensure_connected(1)
        real_col = PrintAckCollector()
        real_col.wake = _ErrorAfterPublishWake()  # type: ignore[assignment]
        with (
            patch("bambu_cli.protocols.mqtt_session.PrintAckCollector", return_value=real_col),
            pytest.raises(BambuError) as caught,
        ):
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.2)
        assert caught.value.exit_code == EXIT_NETWORK_ERROR
        assert caught.value.extra["printed"] is None
        assert caught.value.extra["sent"] is True
        assert caught.value.extra["acknowledged"] is False
        assert session._client is None
        assert clients[0].disconnects == 1
        assert len([p for p in clients[0].publishes if p[2] == 1]) == 1
    finally:
        printer.release_mqtt()


def test_send_print_command_developer_mode_off_waits_grace_then_aborts(monkeypatch):
    import pytest

    from bambu_cli.constants import EXIT_PRINTER_ERROR
    from bambu_cli.errors import BambuError
    from bambu_cli.protocols import mqtt_print

    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 0.05)

    def factory(_printer):
        # fun bit 0x20000000 => developer_mode(report) is False
        return _PrintBrokerClient(print_replies=[{"print": {"fun": f"{0x20000000:08x}"}}])

    printer = _printer()
    _held(printer, factory)
    try:
        with pytest.raises(BambuError) as caught:
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
        assert caught.value.exit_code == EXIT_PRINTER_ERROR
        assert caught.value.detail == {"cause": mqtt_print.DEVELOPER_MODE_OFF_CAUSE}
        assert caught.value.extra["printed"] is False
    finally:
        printer.release_mqtt()


def test_send_print_command_developer_mode_off_then_ack_within_grace_succeeds(monkeypatch):
    from bambu_cli.protocols import mqtt_print

    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 0.5)

    def factory(_printer):
        return _PrintBrokerClient(
            print_replies=[{"print": {"fun": f"{0x20000000:08x}"}}],
            delayed_replies=[(0.02, {"print": {"command": "project_file", "result": "success"}})],
        )

    printer = _printer()
    _held(printer, factory)
    try:
        mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
    finally:
        printer.release_mqtt()


def test_send_print_command_verify_failed_rejection_aborts_developer_mode_off():
    import pytest

    from bambu_cli.constants import EXIT_PRINTER_ERROR
    from bambu_cli.errors import BambuError
    from bambu_cli.protocols import mqtt_print

    def factory(_printer):
        return _PrintBrokerClient(
            print_replies=[
                {"print": {"command": "project_file", "result": "FAIL", "reason": "mqtt message verify failed"}}
            ]
        )

    printer = _printer()
    _held(printer, factory)
    try:
        with pytest.raises(BambuError) as caught:
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
        assert caught.value.exit_code == EXIT_PRINTER_ERROR
        assert caught.value.detail == {"cause": mqtt_print.DEVELOPER_MODE_OFF_CAUSE}
    finally:
        printer.release_mqtt()


def test_send_print_command_filters_stale_snapshot_print_error():
    from bambu_cli.protocols import mqtt_print

    stale_complete = dict(_FULL, print_error=0x0500C010)

    def factory(_printer):
        return _PrintBrokerClient(
            print_replies=[
                {"print": stale_complete},
                {"print": {"command": "project_file", "result": "success"}},
            ]
        )

    printer = _printer()
    _held(printer, factory)
    try:
        # Stale print_error in complete pre-ack snapshot must be ignored; success ack wins.
        mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
    finally:
        printer.release_mqtt()


def test_send_print_command_reconnects_cleanly_if_dropped_before_publish():
    from bambu_cli.protocols import mqtt_print

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(
            print_replies=[{"print": {"command": "project_file", "result": "success"}}],
        )
        clients.append(client)
        return client

    printer = _printer()
    _held(printer, factory)
    try:
        assert get_status(printer, timeout=1) is not None
        # Simulate connection drop during a long FTPS upload before project_file is published.
        clients[0].force_drop()
        mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
        assert len(clients) == 2
        assert len([p for p in clients[0].publishes if p[2] == 1]) == 0
        assert len([p for p in clients[1].publishes if p[2] == 1]) == 1
    finally:
        printer.release_mqtt()


def test_close_cancels_inflight_get_status_without_waiting_for_retries():
    import threading
    import time

    pushall_sent = threading.Event()
    sleeps: list[float] = []

    class SilentClient(FakeBrokerClient):
        def __init__(self):
            super().__init__(status_replies=[None, None, None])

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            pushall_sent.set()
            return MagicMock(rc=0)

    client = SilentClient()
    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: client, sleep=sleeps.append)
    printer._mqtt_session = session

    result_holder: list[object] = []
    worker_elapsed: list[float] = []

    def run_status():
        t0 = time.perf_counter()
        result_holder.append(session.get_status(timeout=5.0, retries=2))
        worker_elapsed.append(time.perf_counter() - t0)

    t = threading.Thread(target=run_status)
    t.start()
    assert pushall_sent.wait(timeout=1.0)

    close_t0 = time.perf_counter()
    session.close()
    close_dt = time.perf_counter() - close_t0

    t.join(timeout=1.0)
    assert not t.is_alive()
    assert close_dt < 0.2
    assert worker_elapsed[0] < 0.2
    assert result_holder == [None]
    assert sleeps == []
    assert client.disconnects == 1


def test_close_does_not_raise_incomplete_when_partial_status_received():
    import threading
    import time

    partial_delivered = threading.Event()

    class PartialThenSilentClient(FakeBrokerClient):
        def __init__(self):
            super().__init__(status_replies=[None])

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            self._deliver({"print": {"wifi_signal": "-40dBm"}})
            partial_delivered.set()
            return MagicMock(rc=0)

    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: PartialThenSilentClient())
    printer._mqtt_session = session

    result_holder: list[object] = []

    def run_status():
        result_holder.append(session.get_status(timeout=5.0, retries=2))

    t = threading.Thread(target=run_status)
    t.start()
    assert partial_delivered.wait(timeout=1.0)
    t0 = time.perf_counter()
    session.close()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert time.perf_counter() - t0 < 0.2
    assert result_holder == [None]


def test_close_preserves_command_unconfirmed_when_command_already_issued():
    import threading
    import time
    from types import SimpleNamespace

    from bambu_cli.errors import CommandUnconfirmed

    published = threading.Event()

    class SilentCommandClient(FakeBrokerClient):
        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            published.set()
            return SimpleNamespace(rc=0, mid=42)

    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: SilentCommandClient())
    printer._mqtt_session = session

    errors: list[BaseException] = []

    def run_cmd():
        try:
            session.send_command('{"print":{"command":"pause"}}', timeout=5.0, retries=2)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=run_cmd)
    t.start()
    assert published.wait(timeout=1.0)
    t0 = time.perf_counter()
    session.close()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert time.perf_counter() - t0 < 0.2
    assert len(errors) == 1
    assert isinstance(errors[0], CommandUnconfirmed)


def test_close_cancels_inflight_get_version():
    import threading
    import time

    published = threading.Event()

    class SilentVersionClient(FakeBrokerClient):
        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            published.set()
            return MagicMock(rc=0)

    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: SilentVersionClient())
    printer._mqtt_session = session

    result_holder: list[object] = []

    def run_ver():
        result_holder.append(session.get_version(timeout=5.0, retries=2))

    t = threading.Thread(target=run_ver)
    t.start()
    assert published.wait(timeout=1.0)
    t0 = time.perf_counter()
    session.close()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert time.perf_counter() - t0 < 0.2
    assert result_holder == [None]


def test_close_cancels_inflight_send_print_command_preserving_unconfirmed():
    import threading
    import time

    published = threading.Event()

    class SilentPrintClient(_PrintBrokerClient):
        def publish(self, topic, payload, qos=0):
            res = super().publish(topic, payload, qos=qos)
            if qos == 1:
                published.set()
            return res

    client = SilentPrintClient(print_replies=[])
    printer = _printer()
    session = MqttSession(printer, client_factory=lambda _p: client)
    printer._mqtt_session = session

    result_holder: list[object] = []

    def run_print():
        result_holder.append(session.send_print_command(_PRINT_PAYLOAD, timeout=5.0))

    t = threading.Thread(target=run_print)
    t.start()
    assert published.wait(timeout=1.0)
    t0 = time.perf_counter()
    session.close()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert time.perf_counter() - t0 < 0.2
    assert len(result_holder) == 1
    res = result_holder[0]
    assert res.accepted is False
    assert res.published is True
    assert res.interrupted is True
    assert client.disconnects == 1


def test_close_interrupting_print_raises_command_unconfirmed_without_dev_mode_hint():
    import threading

    from bambu_cli.constants import EXIT_TIMEOUT
    from bambu_cli.errors import CommandUnconfirmed
    from bambu_cli.protocols import mqtt_print

    published = threading.Event()

    class SilentPrintClient(_PrintBrokerClient):
        def publish(self, topic, payload, qos=0):
            res = super().publish(topic, payload, qos=qos)
            if qos == 1:
                published.set()
            return res

    printer = _printer()
    session = _held(printer, lambda _p: SilentPrintClient(print_replies=[]))
    errors: list[BaseException] = []

    def run_print():
        try:
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=5.0)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t = threading.Thread(target=run_print)
    t.start()
    assert published.wait(timeout=1.0)
    session.close()
    t.join(timeout=1.0)
    assert not t.is_alive()
    assert len(errors) == 1
    exc = errors[0]
    assert isinstance(exc, CommandUnconfirmed)
    assert exc.exit_code == EXIT_TIMEOUT
    assert exc.extra["sent"] is True
    assert exc.extra["acknowledged"] is False
    assert "wait for its answer was interrupted" in str(exc)
    assert "Developer Mode" not in str(exc)


def test_synchronous_on_publish_inside_publish_does_not_miss_pending_or_non_command_mid():
    import threading
    from types import SimpleNamespace

    pub_threads: list[threading.Thread] = []

    class ConcurrentOnPublishClient(FakeBrokerClient):
        def __init__(self):
            super().__init__()
            self._next_mid = 10

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            mid = self._next_mid
            self._next_mid += 1
            data = json.loads(payload)
            if isinstance(data, dict) and "pushing" in data:
                self._deliver({"print": dict(_FULL)})
            # Fire on_publish from another thread while publish() is still inside _state_lock;
            # the lock must serialize _on_publish until _pending_mid / _non_command_mids is recorded.
            if self.on_publish:
                t = threading.Thread(target=self.on_publish, args=(self, None, mid))
                t.start()
                pub_threads.append(t)
                threading.Event().wait(0.01)
            return SimpleNamespace(rc=0, mid=mid)

    client = ConcurrentOnPublishClient()
    printer = _printer()
    session = _held(printer, lambda _p: client)
    try:
        # 1st command sets _pending_mid = 10
        assert session.send_command('{"print":{"command":"pause"}}', timeout=1.0, retries=0) is True
        # 2nd command gets mid = 11; background _on_publish(11) must wait for _pending_mid=11
        assert session.send_command('{"print":{"command":"resume"}}', timeout=1.0, retries=0) is True
        assert session._pending_mid is None
        # _publish_pushall while _command_issued is True: background _on_publish(12) must see 12 in _non_command_mids
        session._command_issued = True
        session._publish_event.clear()
        session._publish_ok = False
        session._publish_pushall()
        for t in pub_threads:
            t.join(timeout=1.0)
        assert session._publish_ok is False
        assert session._non_command_mids == set()
    finally:
        for t in pub_threads:
            t.join(timeout=1.0)
        printer.release_mqtt()


def test_send_print_command_timeout_boundary_honors_developer_off_and_print_error():
    import threading
    from unittest.mock import patch

    from bambu_cli.protocols.print_ack import PrintAckCollector

    for reply, expected_attr, expected_val in (
        ({"print": {"fun": f"{0x20000000:08x}"}}, "developer_off", True),
        ({"print": {"command": "project_file", "print_error": 1234}}, "print_error", 1234),
        ({"print": {"command": "project_file", "result": "fail", "reason": "bad"}}, "reject_reason", "bad"),
    ):
        client = _PrintBrokerClient(print_replies=[reply])
        printer = _printer()
        session = _held(printer, lambda _p, c=client: c)
        try:
            assert session.ensure_connected(1.0)
            orig_event_cls = threading.Event

            class _FalseWaitWake:
                def __init__(self, event_cls=orig_event_cls):
                    self._inner = event_cls()

                def set(self):
                    self._inner.set()

                def is_set(self):
                    return self._inner.is_set()

                def wait(self, _timeout=None):
                    return False

            with patch("bambu_cli.protocols.mqtt_session.PrintAckCollector") as mock_col_cls:
                real_col = PrintAckCollector()
                real_col.wake = _FalseWaitWake()  # type: ignore[assignment]
                mock_col_cls.return_value = real_col
                res = session.send_print_command(_PRINT_PAYLOAD, timeout=0.1)

            assert res.accepted is True
            assert res.published is True
            assert getattr(res, expected_attr) == expected_val
        finally:
            printer.release_mqtt()


def test_send_command_unconfirmed_resets_client():
    from types import SimpleNamespace

    import pytest

    from bambu_cli.errors import CommandUnconfirmed

    class SilentCommandClient(FakeBrokerClient):
        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            return SimpleNamespace(rc=0, mid=77)

    clients: list[SilentCommandClient] = []

    def factory(_printer):
        c = SilentCommandClient()
        clients.append(c)
        return c

    printer = _printer()
    session = _held(printer, factory)
    try:
        with pytest.raises(CommandUnconfirmed):
            session.send_command('{"print":{"command":"pause"}}', timeout=0.01, retries=0)
        assert session._client is None
        assert session._live is False
        assert len(clients) == 1
        assert clients[0].disconnects == 1
    finally:
        printer.release_mqtt()


def test_send_print_command_nonzero_rc_reports_published_false():
    import pytest

    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.errors import BambuError, CommandUnconfirmed
    from bambu_cli.protocols import mqtt_print

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(publish_rc=4)
        clients.append(client)
        return client

    printer = _printer()
    session = _held(printer, factory)
    try:
        res = session.send_print_command(_PRINT_PAYLOAD, timeout=0.1)
        assert res.accepted is False
        assert res.published is False
        assert res.error is not None
        assert "rc=4" in str(res.error)
        assert session._client is None
        assert clients[0].disconnects == 1

        # Through execute_print_command, rc != 0 must report printed=False (not CommandUnconfirmed).
        with pytest.raises(BambuError) as caught:
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.1)
        assert not isinstance(caught.value, CommandUnconfirmed)
        assert caught.value.exit_code == EXIT_NETWORK_ERROR
        assert caught.value.extra["printed"] is False
    finally:
        printer.release_mqtt()


def test_send_print_command_publish_exception_reports_published_false():
    import pytest

    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.errors import BambuError, CommandUnconfirmed
    from bambu_cli.protocols import mqtt_print

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(publish_exc=OSError("broken pipe"))
        clients.append(client)
        return client

    printer = _printer()
    session = _held(printer, factory)
    try:
        res = session.send_print_command(_PRINT_PAYLOAD, timeout=0.1)
        assert res.accepted is False
        assert res.published is False
        assert isinstance(res.error, OSError)
        assert "broken pipe" in str(res.error)
        assert session._client is None
        assert clients[0].disconnects == 1

        # Through execute_print_command, publish() raising must report printed=False (not CommandUnconfirmed).
        with pytest.raises(BambuError) as caught:
            mqtt_print.execute_print_command(printer, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.1)
        assert not isinstance(caught.value, CommandUnconfirmed)
        assert caught.value.exit_code == EXIT_NETWORK_ERROR
        assert caught.value.extra["printed"] is False
        assert "sent" not in caught.value.extra
    finally:
        printer.release_mqtt()


def test_issue_pending_rc_nonzero_and_exception_retry_cleanly():
    from types import SimpleNamespace

    import pytest

    from bambu_cli.errors import CommandUnconfirmed

    # 1) rc != 0 on attempt 0 (even if a broken client fires on_publish synchronously) retries and succeeds on attempt 1.
    clients: list[FakeBrokerClient] = []
    sleeps: list[float] = []

    class _RcFailThenOkClient(FakeBrokerClient):
        def __init__(self, fail_rc: bool, sync_ack_anyway: bool = False):
            super().__init__()
            self._fail_rc = fail_rc
            self._sync_ack_anyway = sync_ack_anyway

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            if self._fail_rc:
                if self._sync_ack_anyway and self.on_publish:
                    self.on_publish(self, None, 1)
                return SimpleNamespace(rc=4, mid=1)
            if self.on_publish:
                self.on_publish(self, None, 2)
            return SimpleNamespace(rc=0, mid=2)

    attempt_idx = {"n": 0}

    def factory_rc(_printer):
        idx = attempt_idx["n"]
        attempt_idx["n"] += 1
        c = _RcFailThenOkClient(fail_rc=(idx == 0), sync_ack_anyway=True)
        clients.append(c)
        return c

    printer = _printer()
    session = _held(printer, factory_rc, sleep=sleeps.append)
    try:
        assert session.send_command('{"print":{"command":"pause"}}', timeout=0.5, retries=1) is True
        assert len(clients) == 2
        assert len(clients[0].publishes) == 1  # must not double-publish in same attempt
        assert len(clients[1].publishes) == 1
        assert clients[0].disconnects == 1
        assert sleeps == [1]
    finally:
        printer.release_mqtt()

    # 2) rc != 0 on all attempts returns False (never CommandUnconfirmed).
    always_rc_clients: list[FakeBrokerClient] = []
    sleeps_all_rc: list[float] = []
    printer2 = _printer()
    session2 = _held(
        printer2,
        lambda _p: always_rc_clients.append(_RcFailThenOkClient(fail_rc=True)) or always_rc_clients[-1],
        sleep=sleeps_all_rc.append,
    )
    try:
        assert session2.send_command('{"print":{"command":"pause"}}', timeout=0.5, retries=1) is False
        assert len(always_rc_clients) == 2
        assert sleeps_all_rc == [1]
        assert session2._command_issued is False
    finally:
        printer2.release_mqtt()

    # 3) Exception raised by publish() inside on_connect does not crash network thread, retries, and succeeds.
    exc_clients: list[FakeBrokerClient] = []
    sleeps_exc: list[float] = []

    class _ExcThenOkClient(FakeBrokerClient):
        def __init__(self, should_raise: bool):
            super().__init__()
            self._should_raise = should_raise

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            if self._should_raise:
                raise OSError("broken pipe")
            if self.on_publish:
                self.on_publish(self, None, 3)
            return SimpleNamespace(rc=0, mid=3)

    exc_idx = {"n": 0}

    def factory_exc(_printer):
        idx = exc_idx["n"]
        exc_idx["n"] += 1
        c = _ExcThenOkClient(should_raise=(idx == 0))
        exc_clients.append(c)
        return c

    printer3 = _printer()
    session3 = _held(printer3, factory_exc, sleep=sleeps_exc.append)
    try:
        assert session3.send_command('{"print":{"command":"pause"}}', timeout=0.5, retries=1) is True
        assert len(exc_clients) == 2
        assert len(exc_clients[0].publishes) == 1
        assert exc_clients[0].disconnects == 1
        assert sleeps_exc == [1]
    finally:
        printer3.release_mqtt()

    # 4) Already-connected client whose publish() raises on every attempt returns False without CommandUnconfirmed.
    printer4 = _printer()
    session4 = _held(printer4, lambda _p: _ExcThenOkClient(should_raise=True), sleep=lambda _s: None)
    try:
        assert session4.ensure_connected(0.5) is True
        res = session4.send_command('{"print":{"command":"pause"}}', timeout=0.5, retries=1)
        assert res is False
    finally:
        printer4.release_mqtt()

    # 5) close() during publish-failure retry sleep cancels immediately and returns False.
    printer5 = _printer()
    session5 = _held(
        printer5,
        lambda _p: _RcFailThenOkClient(fail_rc=True),
        sleep=lambda _s: session5.close(),
    )
    try:
        assert session5.send_command('{"print":{"command":"pause"}}', timeout=0.5, retries=2) is False
    finally:
        printer5.release_mqtt()

    # 6) OSError raised AFTER _command_issued=True (during wait) still raises CommandUnconfirmed.
    from unittest.mock import patch

    class _SilentClient(FakeBrokerClient):
        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            return SimpleNamespace(rc=0, mid=11)

    printer6 = _printer()
    session6 = _held(printer6, lambda _p: _SilentClient())
    try:
        assert session6.ensure_connected(0.5) is True

        class _ErrorWaitEvent:
            def is_set(self):
                return False

            def set(self):
                return None

            def wait(self, _timeout=None):
                raise OSError("socket dead")

        with (
            patch("bambu_cli.protocols.mqtt_session.threading.Event", return_value=_ErrorWaitEvent()),
            pytest.raises(CommandUnconfirmed),
        ):
            session6.send_command('{"print":{"command":"pause"}}', timeout=0.5, retries=1)
    finally:
        printer6.release_mqtt()


def test_get_version_guards_version_modules_under_state_lock():
    import threading
    from types import SimpleNamespace

    printer = _printer()
    client = FakeBrokerClient(version_reply=None)
    session = _held(printer, lambda _p: client)
    try:
        assert session.ensure_connected(0.5) is True
        # Hold _state_lock while _on_message runs on a worker thread: _version_modules
        # must not be mutated until _state_lock is released.
        entered = threading.Event()

        def deliver_in_thread():
            entered.set()
            msg = SimpleNamespace(
                payload=json.dumps({"info": {"command": "get_version", "module": [{"name": "ota"}]}}).encode()
            )
            session._on_message(client, None, msg)

        with session._state_lock:
            t = threading.Thread(target=deliver_in_thread)
            t.start()
            assert entered.wait(timeout=1.0)
            threading.Event().wait(0.02)
            assert session._version_modules is None
            assert session._version_event.is_set() is False
        t.join(timeout=1.0)
        assert session._version_modules == [{"name": "ota"}]
        assert session._version_event.is_set() is True

        # Now verify full get_version path returns modules cleanly under lock.
        class _VersionClient(FakeBrokerClient):
            def __init__(self):
                super().__init__(
                    version_reply={"info": {"command": "get_version", "module": [{"name": "mc", "sw_ver": "2.0"}]}}
                )

        session2 = _held(_printer(), lambda _p: _VersionClient())
        try:
            assert session2.get_version(timeout=0.5, retries=0) == [{"name": "mc", "sw_ver": "2.0"}]
        finally:
            session2.close()
    finally:
        printer.release_mqtt()


def test_ensure_connected_close_race_tears_down_paho_client_without_resource_warning():
    import gc
    import importlib
    import sys

    # 1) Fake client close race inside user_data_set -> teardown called before returning False.
    created_fakes: list[FakeBrokerClient] = []

    class _RaceCloseFake(FakeBrokerClient):
        def __init__(self, sess_ref):
            super().__init__()
            self._sess_ref = sess_ref

        def user_data_set(self, data):
            self._sess_ref[0].close()

    ref: list[MqttSession] = []
    printer = _printer()
    session = _held(printer, lambda _p: created_fakes.append(_RaceCloseFake(ref)) or created_fakes[-1])
    ref.append(session)
    try:
        assert session.ensure_connected(0.2) is False
        assert len(created_fakes) == 1
        assert created_fakes[0].disconnects == 1
    finally:
        printer.release_mqtt()

    # 2) Real paho client close race -> socketpair cleaned up via _teardown_mqtt_client, no ResourceWarning.
    is_paho = lambda name: name == "paho" or name.startswith("paho.")  # noqa: E731
    stub = {name: sys.modules.pop(name) for name in list(sys.modules) if is_paho(name)}
    try:
        real_paho = importlib.import_module("paho.mqtt.client")
    finally:
        for name in [name for name in sys.modules if is_paho(name)]:
            del sys.modules[name]
        sys.modules.update(stub)

    paho_ref: list[MqttSession] = []

    def real_factory(_printer):
        client = real_paho.Client(real_paho.CallbackAPIVersion.VERSION2, client_id="race-test")
        orig_uds = client.user_data_set

        def _uds_and_close(data):
            orig_uds(data)
            paho_ref[0].close()

        client.user_data_set = _uds_and_close  # type: ignore[method-assign]
        return client

    s_real = MqttSession(_printer(), client_factory=real_factory)
    paho_ref.append(s_real)
    try:
        assert s_real.ensure_connected(0.2) is False
        gc.collect()
    finally:
        s_real.close()
        gc.collect()


def test_print_ack_collector_result_types_and_deferred_wake():
    import pytest

    from bambu_cli.constants import EXIT_PRINTER_ERROR
    from bambu_cli.errors import BambuError
    from bambu_cli.protocols import mqtt_print
    from bambu_cli.protocols.print_ack import PrintAckCollector

    # 1) result=False is an explicit rejection; unknown non-string non-bool values (-1, 0, {})
    #    route to unconfirmed (neither ack_ok nor reject_reason, and NOT printed=False).
    col_false = PrintAckCollector()
    col_false.handle_print_report({"command": "project_file", "result": False}, {})
    assert col_false.ack_ok is False
    assert col_false.reject_reason == "False"
    assert col_false.command_accepted.is_set() is True
    assert col_false.wake.is_set() is True

    # Reason field still takes precedence on explicit rejection.
    col_reason = PrintAckCollector()
    col_reason.handle_print_report({"command": "project_file", "result": False, "reason": "busy"}, {})
    assert col_reason.ack_ok is False
    assert col_reason.reject_reason == "busy"

    # Unknown non-string non-bool values set neither ack_ok nor reject_reason,
    # and record unrecognized_result as repr(result).
    for unknown_result in (-1, 0, {}):
        col_unk = PrintAckCollector()
        col_unk.handle_print_report({"command": "project_file", "result": unknown_result}, {})
        assert col_unk.ack_ok is False
        assert col_unk.reject_reason is None
        assert col_unk.unrecognized_result == repr(unknown_result)
        assert col_unk.command_accepted.is_set() is True
        assert col_unk.wake.is_set() is True

    # End-to-end: result=False rejects with EXIT_PRINTER_ERROR and printed=False.
    printer_false = _printer()
    _held(
        printer_false,
        lambda _p: _PrintBrokerClient(print_replies=[{"print": {"command": "project_file", "result": False}}]),
    )
    try:
        with pytest.raises(BambuError) as caught:
            mqtt_print.execute_print_command(printer_false, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
        assert caught.value.exit_code == EXIT_PRINTER_ERROR
        assert caught.value.extra["printed"] is False
    finally:
        printer_false.release_mqtt()

    # End-to-end: unknown non-string results (-1, 0, {}) abort fail-safely via _abort_unconfirmed
    # (printed=None, sent=True, acknowledged=False, EXIT_PRINTER_ERROR) with "unrecognized result"
    # rather than falsely reporting a timeout ("within ...s" / EXIT_TIMEOUT).
    from bambu_cli.errors import CommandUnconfirmed, PrinterError

    for unknown_result in (-1, 0, {}):
        printer_unk = _printer()
        session_unk = _held(
            printer_unk,
            lambda _p, ur=unknown_result: _PrintBrokerClient(
                print_replies=[{"print": {"command": "project_file", "result": ur}}]
            ),
        )
        try:
            res_unk = session_unk.send_print_command(_PRINT_PAYLOAD, timeout=0.5)
            assert res_unk.accepted is True
            assert res_unk.published is True
            assert res_unk.ack_ok is False
            assert res_unk.reject_reason is None
            assert res_unk.unrecognized_result == repr(unknown_result)

            with pytest.raises(PrinterError) as caught_unk:
                mqtt_print.execute_print_command(printer_unk, _PRINT_PAYLOAD, "cube.3mf", command_timeout=0.5)
            assert not isinstance(caught_unk.value, CommandUnconfirmed)
            assert caught_unk.value.exit_code == EXIT_PRINTER_ERROR
            assert caught_unk.value.extra["printed"] is None
            assert caught_unk.value.extra["sent"] is True
            assert caught_unk.value.extra["acknowledged"] is False
            assert f"unrecognized result {unknown_result!r}" in str(caught_unk.value)
            assert "within" not in str(caught_unk.value)
        finally:
            printer_unk.release_mqtt()

    # 2) Valid non-rejecting result values: None, True, "", "success".
    for ok_result in (None, True, "", "   ", "success", "SUCCESS"):
        col_ok = PrintAckCollector()
        col_ok.handle_print_report({"command": "project_file", "result": ok_result}, {})
        assert col_ok.ack_ok is True
        assert col_ok.reject_reason is None

    # 3) developer_off + ack_ok in the SAME message: wake.set() must fire AFTER ack_ok and command_accepted.
    col_same = PrintAckCollector()
    observed_at_wake: list[tuple[bool, bool]] = []
    orig_wake_set = col_same.wake.set

    def checked_wake_set():
        observed_at_wake.append((col_same.ack_ok, col_same.command_accepted.is_set()))
        orig_wake_set()

    col_same.wake.set = checked_wake_set  # type: ignore[method-assign]
    col_same.handle_print_report(
        {"fun": f"{0x20000000:08x}", "command": "project_file", "result": "success"},
        {},
    )
    assert observed_at_wake == [(True, True)]

    # 4) developer_off + print_error in the SAME message: wake.set() fires AFTER print_error and command_accepted.
    col_err = PrintAckCollector()
    observed_err_wake: list[tuple[object, bool]] = []
    orig_err_wake = col_err.wake.set

    def checked_err_wake():
        observed_err_wake.append((col_err.print_error, col_err.command_accepted.is_set()))
        orig_err_wake()

    col_err.wake.set = checked_err_wake  # type: ignore[method-assign]
    col_err.handle_print_report({"fun": f"{0x20000000:08x}", "print_error": 1234}, {})
    assert observed_err_wake == [(1234, True)]


def test_session_close_race_and_disconnect_edge_branches():
    import contextlib
    import threading
    from unittest.mock import patch

    # 1) get_status closed while waiting to acquire _op_lock (hits post-op_scope close check).
    printer1 = _printer()
    s1 = _held(printer1, lambda _p: FakeBrokerClient())
    res1: list[object] = []
    with s1._op_lock:
        t1 = threading.Thread(target=lambda: res1.append(s1.get_status(timeout=0.5, retries=0)))
        t1.start()
        threading.Event().wait(0.02)
        s1.close()
    t1.join(timeout=1.0)
    assert res1 == [None]

    # 2) get_status closed inside _snapshot_or_arm (post-_snapshot_or_arm close check).
    printer2 = _printer()
    s2 = _held(printer2, lambda _p: FakeBrokerClient())
    orig_arm = s2._snapshot_or_arm

    def arm_and_close(require_complete):
        out = orig_arm(require_complete)
        s2.close()
        return out

    s2._snapshot_or_arm = arm_and_close  # type: ignore[method-assign]
    try:
        assert s2.get_status(timeout=0.5, retries=0) is None
    finally:
        s2.close()

    # 3) get_status event.wait returns False while _close_event is set.
    printer3 = _printer()
    s3 = _held(printer3, lambda _p: FakeBrokerClient(status_replies=[None]))

    class _CloseOnWaitFalseEvent:
        def set(self):
            return None

        def wait(self, _timeout=None):
            s3.close()
            return False

    try:
        with patch.object(s3, "_snapshot_or_arm", return_value=(None, _CloseOnWaitFalseEvent())):
            assert s3.get_status(timeout=0.5, retries=0) is None
    finally:
        s3.close()

    # 4) get_status closed right as final _op_scope exits -> returns None instead of PrinterStatusIncomplete.
    printer4 = _printer()
    s4 = _held(printer4, lambda _p: FakeBrokerClient(status_replies=[{"print": {"wifi_signal": "-40dBm"}}]))
    orig_op_scope = s4._op_scope

    @contextlib.contextmanager
    def close_on_exit_op_scope():
        with orig_op_scope():
            try:
                yield
            finally:
                s4.close()

    s4._op_scope = close_on_exit_op_scope  # type: ignore[method-assign]
    try:
        assert s4.get_status(timeout=0.01, retries=0, require_complete=True) is None
    finally:
        s4.close()

    # 5) send_command close races right at loop entry and inside _state_lock.
    class _LockHook:
        def __init__(self, real_lock, on_enter=None, on_exit=None):
            self._lock = real_lock
            self._on_enter = on_enter
            self._on_exit = on_exit
            self._enters = 0
            self._exits = 0

        def __enter__(self):
            self._enters += 1
            self._lock.acquire()
            if self._on_enter is not None:
                self._on_enter(self._enters)
            return self

        def __exit__(self, exc_type, exc, tb):
            self._exits += 1
            try:
                if self._on_exit is not None:
                    self._on_exit(self._exits)
            finally:
                self._lock.release()

    # 5a) close after 1st _state_lock exit in send_command -> hits loop-top _close_event check.
    s5a = _held(_printer(), lambda _p: FakeBrokerClient())
    real_lock_5a = s5a._state_lock
    s5a._state_lock = _LockHook(  # type: ignore[assignment]
        real_lock_5a,
        on_exit=lambda n: s5a._close_event.set() if n == 1 else None,
    )
    try:
        assert s5a.send_command('{"print":{"command":"pause"}}', timeout=0.1, retries=0) is False
    finally:
        s5a._state_lock = real_lock_5a
        s5a.close()

    # 5b) close on 2nd _state_lock enter in send_command -> hits inner _state_lock _closed check.
    s5b = _held(_printer(), lambda _p: FakeBrokerClient())
    real_lock_5b = s5b._state_lock
    s5b._state_lock = _LockHook(  # type: ignore[assignment]
        real_lock_5b,
        on_enter=lambda n: s5b._close_event.set() if n == 2 else None,
    )
    try:
        assert s5b.send_command('{"print":{"command":"pause"}}', timeout=0.1, retries=0) is False
    finally:
        s5b._state_lock = real_lock_5b
        s5b.close()

    # 6) send_command OSError during connect when _close_event is set.
    s6 = _held(_printer(), lambda _p: FakeBrokerClient())

    def connect_close_and_raise(_c):
        s6.close()
        raise OSError("closed during connect")

    s6._connect = connect_close_and_raise  # type: ignore[method-assign]
    try:
        assert s6.send_command('{"print":{"command":"pause"}}', timeout=0.1, retries=1) is False
    finally:
        s6.close()

    # 7) send_command publish_event.wait returns False with _close_event set and not _command_issued.
    s7 = _held(_printer(), lambda _p: FakeBrokerClient())
    s7.ensure_connected = lambda _t: True  # type: ignore[method-assign]
    s7._client = FakeBrokerClient()
    s7._live = True
    s7._issue_pending = lambda: None  # type: ignore[method-assign]
    orig_event_cls = threading.Event

    class _CloseOnWaitFalse:
        def __init__(self):
            self._inner = orig_event_cls()

        def set(self):
            self._inner.set()

        def is_set(self):
            return self._inner.is_set()

        def wait(self, _timeout=None):
            s7._close_event.set()
            return False

    try:
        with patch("bambu_cli.protocols.mqtt_session.threading.Event", _CloseOnWaitFalse):
            assert s7.send_command('{"print":{"command":"pause"}}', timeout=0.1, retries=1) is False
    finally:
        s7.close()

    # 8) get_version close inside _state_lock check (on 1st _state_lock enter).
    s8 = _held(_printer(), lambda _p: FakeBrokerClient())
    real_lock_8 = s8._state_lock
    s8._state_lock = _LockHook(  # type: ignore[assignment]
        real_lock_8,
        on_enter=lambda n: s8._close_event.set() if n == 1 else None,
    )
    try:
        assert s8.get_version(timeout=0.1, retries=0) is None
    finally:
        s8._state_lock = real_lock_8
        s8.close()

    # 9) get_version version_event.wait returns False with _close_event set.
    s9 = _held(_printer(), lambda _p: FakeBrokerClient())
    s9.ensure_connected = lambda _t: True  # type: ignore[method-assign]
    s9._client = FakeBrokerClient()
    s9._live = True

    class _VersionCloseOnWaitFalse:
        def __init__(self):
            self._inner = orig_event_cls()

        def set(self):
            self._inner.set()

        def is_set(self):
            return self._inner.is_set()

        def wait(self, _timeout=None):
            s9._close_event.set()
            return False

    try:
        with patch("bambu_cli.protocols.mqtt_session.threading.Event", _VersionCloseOnWaitFalse):
            assert s9.get_version(timeout=0.1, retries=1) is None
    finally:
        s9.close()

    # 10) send_print_command when client drops immediately after ensure_connected returns True.
    drop_clients: list[_PrintBrokerClient] = []
    s10 = _held(
        _printer(),
        lambda _p: drop_clients.append(_PrintBrokerClient()) or drop_clients[-1],
    )
    orig_ensure = s10.ensure_connected

    def ensure_then_drop(timeout):
        ok = orig_ensure(timeout)
        drop_clients[-1].force_drop()
        return ok

    s10.ensure_connected = ensure_then_drop  # type: ignore[method-assign]
    try:
        res10 = s10.send_print_command(_PRINT_PAYLOAD, timeout=0.2)
        assert res10.accepted is False
        assert res10.published is False
        assert s10._client is None
        assert drop_clients[0].disconnects == 1
    finally:
        s10.close()


def test_issue_pending_and_on_publish_no_lock_inversion_deadlock():
    """Two-thread lock-order inversion regression: _issue_pending + _on_publish never deadlock."""
    import threading
    from types import SimpleNamespace

    publish_entered = threading.Event()
    on_publish_holding_mutex = threading.Event()

    class _MutexOrderedPahoClient(FakeBrokerClient):
        def __init__(self):
            super().__init__()
            self._out_message_mutex = threading.Lock()

        def publish(self, topic, payload, qos=0):
            self.publishes.append((topic, payload, qos))
            publish_entered.set()
            assert on_publish_holding_mutex.wait(timeout=2.0), "callback thread did not acquire _out_message_mutex"
            with self._out_message_mutex:
                return SimpleNamespace(rc=0, mid=99)

    client = _MutexOrderedPahoClient()
    printer = _printer()
    session = _held(printer, lambda _p: client)
    try:
        assert session.ensure_connected(1.0) is True
        cmd_results: list[bool] = []
        cmd_errors: list[BaseException] = []

        def run_send():
            try:
                cmd_results.append(session.send_command('{"print":{"command":"pause"}}', timeout=2.0, retries=0))
            except BaseException as exc:  # pragma: no cover - defensive
                cmd_errors.append(exc)

        def run_on_publish():
            assert publish_entered.wait(timeout=2.0), "publish() was never entered"
            with client._out_message_mutex:
                on_publish_holding_mutex.set()
                session._on_publish(client, None, 99)

        t_send = threading.Thread(target=run_send, daemon=True)
        t_pub = threading.Thread(target=run_on_publish, daemon=True)
        t_send.start()
        t_pub.start()
        t_send.join(timeout=2.0)
        t_pub.join(timeout=2.0)

        assert not t_send.is_alive(), "send_command deadlocked with _on_publish"
        assert not t_pub.is_alive(), "_on_publish deadlocked with _issue_pending"
        assert cmd_errors == []
        assert cmd_results == [True]
    finally:
        printer.release_mqtt()


def test_fresh_status_waits_for_a_new_report_instead_of_the_cache():
    running = {"print": dict(_FULL, gcode_state="RUNNING", subtask_name="old")}
    changed = {"print": dict(_FULL, gcode_state="RUNNING", subtask_name="new")}
    client = FakeBrokerClient(status_replies=[running, None, changed])
    printer = _printer()
    _held(printer, lambda _p: client)
    try:
        assert printer.status(timeout=1)["subtask_name"] == "old"
        # The printer stays silent: the cache still answers a display read, never a fresh one.
        assert printer.status(timeout=0.01, retries=0, fresh=True) is None
        assert printer.status(timeout=1, fresh=True)["subtask_name"] == "new"
        assert client.connects == 1
    finally:
        printer.release_mqtt()


def test_fresh_status_does_not_accept_a_partial_report():
    full = {"print": dict(_FULL)}
    client = FakeBrokerClient(status_replies=[full, {"print": {"bed_temper": 61}}])
    printer = _printer()
    _held(printer, lambda _p: client)
    try:
        assert printer.status(timeout=1) is not None
        assert printer.status(timeout=0.01, fresh=True) is None
    finally:
        printer.release_mqtt()


def test_fresh_status_fails_closed_when_disconnected_or_closed():
    printer = _printer()
    _held(printer, lambda _p: FakeBrokerClient(connect_rc=4))
    assert printer.status(timeout=0.01, fresh=True) is None
    printer.release_mqtt()

    class Down(FakeBrokerClient):
        def connect(self, host, port, keepalive=10):
            raise OSError("down")

    printer = _printer()
    session = _held(printer, lambda _p: Down())
    with pytest.raises(OSError, match="down"):
        printer.status(timeout=0.01, fresh=True)
    printer.release_mqtt()
    assert session.get_fresh_status(0.01) is None
