"""Reusable MQTT session: one TLS client across status/send_command."""

from __future__ import annotations

import json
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
        is_print = isinstance(data, dict) and isinstance(data.get("print"), dict) and (
            data["print"].get("command") == "project_file"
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
    import pytest
    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.errors import BambuError
    from bambu_cli.protocols import mqtt_print

    clients: list[_PrintBrokerClient] = []

    def factory(_printer):
        client = _PrintBrokerClient(publish_exc=OSError("broken pipe"))
        clients.append(client)
        return client

    printer = _printer()
    session = _held(printer, factory)
    try:
        assert session.ensure_connected(1)
        with pytest.raises(BambuError) as caught:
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
    assert client.disconnects == 1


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
