"""Hardening tests for unique MQTT print client IDs and QoS-1 print publish."""

from __future__ import annotations

import threading
import types

from bambu_cli.protocols import mqtt_print, mqtt_tls
from tests.bambu_test_base import _test_printer


def test_execute_print_command_generates_unique_bounded_client_ids(monkeypatch):
    captured_ids: list[str] = []

    class _FakePrintClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None

        def connect(self, *_args, **_kwargs):
            pass

        def subscribe(self, _topic):
            pass

        def publish(self, _topic, _payload, qos=0):
            pass

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            msg = types.SimpleNamespace(payload=b'{"print": {"command": "project_file"}}')
            self.on_message(self, None, msg)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    monkeypatch.setattr(mqtt_print, "_connect", lambda client, printer: None)
    printer = _test_printer(simulation_mode=False)

    def _factory(_printer, client_id=""):
        captured_ids.append(client_id)
        return _FakePrintClient()

    mqtt_print.execute_print_command(printer, '{"print": {}}', "cube.3mf", client_factory=_factory)
    mqtt_print.execute_print_command(printer, '{"print": {}}', "cube.3mf", client_factory=_factory)

    assert len(captured_ids) == 2
    assert captured_ids[0] != captured_ids[1]
    for cid in captured_ids:
        assert cid.startswith("bambu_print-")
        assert len(cid) <= 23


def test_execute_print_command_publishes_with_qos_1(monkeypatch):
    published: list[tuple[str, str, int]] = []

    class _FakePrintClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None

        def connect(self, *_args, **_kwargs):
            pass

        def subscribe(self, _topic):
            pass

        def publish(self, topic, payload, qos=0):
            published.append((topic, payload, qos))

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            msg = types.SimpleNamespace(payload=b'{"print": {"command": "project_file"}}')
            self.on_message(self, None, msg)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    monkeypatch.setattr(mqtt_print, "_connect", lambda client, printer: None)

    printer = _test_printer(simulation_mode=False)
    payload = '{"print": {"command": "project_file"}}'
    fake_client = _FakePrintClient()

    mqtt_print.execute_print_command(
        printer,
        payload,
        "cube.3mf",
        client_factory=lambda _printer, _client_id="": fake_client,
    )

    assert published == [(f"device/{printer.serial}/request", payload, 1)]


def test_sim_mqtt_client_publish_accepts_qos_and_invokes_on_publish():
    client = mqtt_tls._SimMqttClient()
    events: list[tuple[object, object, int]] = []
    client.on_publish = lambda c, userdata, mid: events.append((c, userdata, mid))

    client.publish("device/x/request", "{}", qos=1)

    assert events == [(client, None, 1)]


def test_oneshot_print_rejects_non_string_failure_results_and_defers_wake_until_ack(monkeypatch):
    import json
    from unittest.mock import patch

    import pytest

    from bambu_cli.constants import EXIT_PRINTER_ERROR
    from bambu_cli.errors import BambuError, CommandUnconfirmed, PrinterError

    class _ReplyClient:
        def __init__(self, messages):
            self.on_connect = None
            self.on_message = None
            self._messages = messages

        def subscribe(self, _topic):
            pass

        def publish(self, _topic, _payload, qos=0):
            return types.SimpleNamespace(rc=0, mid=1)

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            for payload in self._messages:
                raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.on_message(self, None, types.SimpleNamespace(payload=raw))

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    monkeypatch.setattr(mqtt_print, "_connect", lambda _p, _c: None)

    # 1a) result=False must explicitly reject (printed=False).
    printer = _test_printer(simulation_mode=False)
    client = _ReplyClient([{"print": {"command": "project_file", "result": False}}])
    with pytest.raises(BambuError) as caught:
        mqtt_print.execute_print_command(
            printer,
            '{"print": {"command": "project_file"}}',
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="", c=client: c,
        )
    assert not isinstance(caught.value, CommandUnconfirmed)
    assert caught.value.exit_code == EXIT_PRINTER_ERROR
    assert caught.value.extra["printed"] is False
    assert "False" in str(caught.value)

    # 1b) Unknown non-string non-bool results (-1, 0, {}) must abort via _abort_unconfirmed
    #     with EXIT_PRINTER_ERROR and printed=None ("unrecognized result", never "within" / timeout),
    #     never ack_ok and never printed=False.
    for unknown_result in (-1, 0, {}):
        printer_u = _test_printer(simulation_mode=False)
        client_u = _ReplyClient([{"print": {"command": "project_file", "result": unknown_result}}])
        with pytest.raises(PrinterError) as caught_u:
            mqtt_print.execute_print_command(
                printer_u,
                '{"print": {"command": "project_file"}}',
                "cube.3mf",
                command_timeout=0.5,
                client_factory=lambda _p, _cid="", c=client_u: c,
            )
        assert not isinstance(caught_u.value, CommandUnconfirmed)
        assert caught_u.value.exit_code == EXIT_PRINTER_ERROR
        assert caught_u.value.extra["printed"] is None
        assert caught_u.value.extra["sent"] is True
        assert caught_u.value.extra["acknowledged"] is False
        assert f"unrecognized result {unknown_result!r}" in str(caught_u.value)
        assert "within" not in str(caught_u.value)

    # 2) Valid non-rejecting result values (None, True, "", "success") succeed.
    for ok_result in (None, True, "", "success"):
        printer = _test_printer(simulation_mode=False)
        client = _ReplyClient([{"print": {"command": "project_file", "result": ok_result}}])
        mqtt_print.execute_print_command(
            printer,
            '{"print": {"command": "project_file"}}',
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="", c=client: c,
        )

    # 3) developer_off + project_file ack in the SAME message: wake.set() must fire AFTER ack_ok & command_accepted.
    printer = _test_printer(simulation_mode=False)
    monkeypatch.setattr(mqtt_print, "DEVELOPER_MODE_ACK_GRACE_S", 0.0)
    wake_events: list[tuple[bool, bool]] = []
    real_event_cls = threading.Event
    created_events: list[object] = []

    class _CheckingEvent:
        def __init__(self):
            self._inner = real_event_cls()
            self._idx = len(created_events)
            created_events.append(self)

        def set(self):
            if self._idx == 1 and created_events[0].is_set():
                # command_accepted (idx 0) was already set before wake (idx 1) fired.
                wake_events.append((True, True))
            elif self._idx == 1:
                wake_events.append((False, False))
            self._inner.set()

        def is_set(self):
            return self._inner.is_set()

        def wait(self, timeout=None):
            return self._inner.wait(timeout)

    same_msg_client = _ReplyClient(
        [{"print": {"fun": f"{0x20000000:08x}", "command": "project_file", "result": "success"}}]
    )
    with patch("bambu_cli.protocols.print_ack.threading.Event", _CheckingEvent):
        mqtt_print.execute_print_command(
            printer,
            '{"print": {"command": "project_file"}}',
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="": same_msg_client,
        )
    assert wake_events == [(True, True)]

    # 4) developer_off + print_error in the SAME message: reports print_error, not developer_mode_off.
    printer_pe = _test_printer(simulation_mode=False)
    pe_client = _ReplyClient([{"print": {"fun": f"{0x20000000:08x}", "print_error": 1234}}])
    with pytest.raises(BambuError) as caught_pe:
        mqtt_print.execute_print_command(
            printer_pe,
            '{"print": {"command": "project_file"}}',
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="": pe_client,
        )
    assert caught_pe.value.exit_code == EXIT_PRINTER_ERROR
    assert caught_pe.value.extra.get("printer_error_code") == 1234


def test_execute_print_command_dry_run_and_session_and_oneshot_error_edges(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    import pytest

    from bambu_cli.constants import EXIT_NETWORK_ERROR, EXIT_TIMEOUT
    from bambu_cli.errors import BambuError, CommandUnconfirmed, TLSError
    from bambu_cli.protocols.mqtt_session import MqttSession

    # 1) dry_run: FTP succeeds, printer.status() raises -> lines 190-191 & 214.
    printer_dry = _test_printer(simulation_mode=False)
    mock_ftp = MagicMock()
    mock_ftp.nlst.return_value = ["/model/cube.3mf"]

    @contextmanager
    def _ftp_ctx(timeout=None):
        yield mock_ftp

    printer_dry.get_ftp_client = _ftp_ctx  # type: ignore[method-assign]
    printer_dry.storage_layout = lambda ftp=None: "/model/"  # type: ignore[method-assign]
    printer_dry.status = MagicMock(side_effect=OSError("mqtt down"))  # type: ignore[method-assign]

    with pytest.raises(BambuError) as caught_dry:
        mqtt_print.execute_print_command(printer_dry, "{}", "cube.3mf", dry_run=True)
    assert caught_dry.value.exit_code == EXIT_NETWORK_ERROR
    assert "Dry run failed: mqtt down" in str(caught_dry.value)

    # 2) Held session connect_failed (rc=5) -> line 262.
    class _Rc5Client:
        def __init__(self):
            self.on_connect = None
            self.on_disconnect = None
            self.on_message = None
            self.on_publish = None

        def user_data_set(self, _d):
            pass

        def loop_start(self):
            pass

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    printer_rc5 = _test_printer(simulation_mode=False)
    session_rc5 = MqttSession(printer_rc5, client_factory=lambda _p: _Rc5Client())
    session_rc5._connect = lambda c: c.on_connect(c, None, None, 5)  # type: ignore[method-assign]
    printer_rc5._mqtt_session = session_rc5
    try:
        with pytest.raises(BambuError) as caught_rc5:
            mqtt_print.execute_print_command(printer_rc5, "{}", "cube.3mf", command_timeout=0.1)
        assert caught_rc5.value.exit_code == EXIT_NETWORK_ERROR
        assert "Failed to connect to printer" in str(caught_rc5.value)
    finally:
        printer_rc5.release_mqtt()

    # 3) Held session ensure_connected times out (connect_failed=False, published=False) -> line 283.
    printer_to = _test_printer(simulation_mode=False)
    session_to = MqttSession(printer_to, client_factory=lambda _p: _Rc5Client())
    session_to._connect = lambda _c: None  # type: ignore[method-assign]
    printer_to._mqtt_session = session_to
    try:
        with pytest.raises(BambuError) as caught_to:
            mqtt_print.execute_print_command(printer_to, "{}", "cube.3mf", command_timeout=-4.95)
        assert caught_to.value.exit_code == EXIT_TIMEOUT
        assert "Timed out waiting for printer" in str(caught_to.value)
    finally:
        printer_to.release_mqtt()

    # 4) One-shot on_message exception is caught & logged (lines 372-373), then ack succeeds.
    class _ErrMsgThenAckClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None

        def subscribe(self, _t):
            pass

        def publish(self, _t, _p, qos=0):
            return types.SimpleNamespace(rc=0, mid=1)

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            # Passing a message without .payload triggers AttributeError inside decode_report or
            # monkeypatching decode_report to raise RuntimeError hits the try/except in on_message.
            self.on_message(self, None, types.SimpleNamespace(payload=b'{"print": {}}'))
            self.on_message(self, None, types.SimpleNamespace(payload=b'{"print": {"command": "project_file"}}'))

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    monkeypatch.setattr(mqtt_print, "_connect", lambda _p, _c: None)
    calls = {"n": 0}
    orig_decode = mqtt_print.decode_report

    def flaky_decode(msg):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("boom in decode")
        return orig_decode(msg)

    monkeypatch.setattr(mqtt_print, "decode_report", flaky_decode)
    printer_msg_err = _test_printer(simulation_mode=False)
    mqtt_print.execute_print_command(
        printer_msg_err,
        '{"print": {"command": "project_file"}}',
        "cube.3mf",
        command_timeout=0.5,
        client_factory=lambda _p, _cid="": _ErrMsgThenAckClient(),
    )

    # 5) One-shot BambuError raised during _connect is re-raised directly (line 387).
    monkeypatch.setattr(mqtt_print, "decode_report", orig_decode)
    monkeypatch.setattr(
        mqtt_print,
        "_connect",
        lambda _p, _c: (_ for _ in ()).throw(TLSError("bad pin", transport="mqtt", reason="pin_mismatch")),
    )
    printer_tls = _test_printer(simulation_mode=False)
    with pytest.raises(TLSError, match="bad pin"):
        mqtt_print.execute_print_command(
            printer_tls,
            "{}",
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="": _ErrMsgThenAckClient(),
        )

    # 6) One-shot publish_error[0] after published[0]=True calls _abort_unconfirmed (line 407).
    monkeypatch.setattr(mqtt_print, "_connect", lambda _p, _c: None)

    class _ReconnectSubFailClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None
            self._subs = 0

        def subscribe(self, _t):
            self._subs += 1
            if self._subs > 1:
                raise OSError("reconnect subscribe failed")

        def publish(self, _t, _p, qos=0):
            return types.SimpleNamespace(rc=0, mid=1)

        def loop_start(self):
            self.on_connect(self, None, None, 0)
            # Second on_connect after published[0] is True fails inside subscribe -> sets publish_error[0]
            self.on_connect(self, None, None, 0)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    printer_reconn_err = _test_printer(simulation_mode=False)
    with pytest.raises(BambuError) as caught_reconn:
        mqtt_print.execute_print_command(
            printer_reconn_err,
            "{}",
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="": _ReconnectSubFailClient(),
        )
    assert not isinstance(caught_reconn.value, CommandUnconfirmed)
    assert caught_reconn.value.exit_code == EXIT_NETWORK_ERROR
    assert caught_reconn.value.extra["printed"] is None
    assert caught_reconn.value.extra["sent"] is True

    # 7) One-shot publish_error[0] when published[0]=False aborts with printed=False (line 415).
    class _RcFailClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None

        def subscribe(self, _t):
            pass

        def publish(self, _t, _p, qos=0):
            return types.SimpleNamespace(rc=4)

        def loop_start(self):
            self.on_connect(self, None, None, 0)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    printer_rc_fail = _test_printer(simulation_mode=False)
    with pytest.raises(BambuError) as caught_rc_fail:
        mqtt_print.execute_print_command(
            printer_rc_fail,
            "{}",
            "cube.3mf",
            command_timeout=0.5,
            client_factory=lambda _p, _cid="": _RcFailClient(),
        )
    assert caught_rc_fail.value.exit_code == EXIT_NETWORK_ERROR
    assert caught_rc_fail.value.extra["printed"] is False
    assert "rc=4" in str(caught_rc_fail.value)
