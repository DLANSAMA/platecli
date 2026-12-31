"""Tests for MqttSession connection timeout retrying and broker failure handling."""

import json
import ssl
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli.errors import BambuError, CommandUnconfirmed, TLSError
from bambu_cli.protocols.mqtt_session import MqttSession, PrintAckCollector


def test_get_status_retries_on_connection_timeout():
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False

    session = MqttSession(printer)

    attempts = 0

    def mock_connect(client):
        nonlocal attempts
        attempts += 1
        # Never trigger on_connect to simulate timeout

    session._connect = mock_connect
    session._sleep = MagicMock()

    # timeout very short so test runs fast
    res = session.get_status(timeout=0.01, retries=2)
    assert res is None
    # 1 initial attempt + 2 retries = 3 attempts
    assert attempts == 3
    assert session._sleep.call_count == 2


def test_get_status_aborts_immediately_on_broker_failure():
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False

    session = MqttSession(printer)

    attempts = 0

    def mock_connect(client):
        nonlocal attempts
        attempts += 1
        # Trigger on_connect with rc=5 (bad auth)
        if client.on_connect:
            client.on_connect(client, None, None, 5)

    session._connect = mock_connect
    session._sleep = MagicMock()

    res = session.get_status(timeout=0.1, retries=2)
    assert res is None
    # Must NOT retry if broker explicitly rejected connection
    assert attempts == 1
    assert session._sleep.call_count == 0


def test_send_command_retries_on_connection_timeout():
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False

    session = MqttSession(printer)

    attempts = 0

    def mock_connect(client):
        nonlocal attempts
        attempts += 1
        # Never trigger on_connect to simulate connection timeout

    session._connect = mock_connect
    session._sleep = MagicMock()

    res = session.send_command('{"test": "payload"}', timeout=0.01, retries=2)
    assert res is False
    assert attempts == 3
    assert session._sleep.call_count == 2


def test_send_command_aborts_immediately_on_broker_failure():
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False

    session = MqttSession(printer)

    attempts = 0

    def mock_connect(client):
        nonlocal attempts
        attempts += 1
        if client.on_connect:
            client.on_connect(client, None, None, 5)

    session._connect = mock_connect
    session._sleep = MagicMock()

    res = session.send_command('{"test": "payload"}', timeout=0.1, retries=2)
    assert res is False
    assert attempts == 1
    assert session._sleep.call_count == 0


@pytest.mark.parametrize("failure_mode", ["connection_timeout", "status_timeout", "socket_error"])
def test_get_status_releases_op_lock_during_backoff_sleep(failure_mode):
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False

    in_backoff = threading.Event()
    release_backoff = threading.Event()
    sleep_delays: list[float] = []
    attempts = 0

    def fake_sleep(delay: float) -> None:
        sleep_delays.append(delay)
        in_backoff.set()
        assert release_backoff.wait(timeout=2.0)

    session = MqttSession(printer, sleep=fake_sleep)

    def mock_connect(client):
        nonlocal attempts
        attempts += 1
        if failure_mode == "socket_error":
            raise ConnectionRefusedError("refused")
        if failure_mode == "status_timeout":
            if client.on_connect:
                client.on_connect(client, None, None, 0)
        # connection_timeout: never invoke on_connect

    session._connect = mock_connect

    result: list[object] = []
    worker = threading.Thread(target=lambda: result.append(session.get_status(timeout=0.01, retries=2)))
    worker.start()

    assert in_backoff.wait(timeout=2.0)
    # While get_status is sleeping between attempts, another operation must be able
    # to acquire _op_lock immediately instead of waiting for all retries to finish.
    acquired = session._op_lock.acquire(blocking=False)
    try:
        assert acquired is True
    finally:
        if acquired:
            session._op_lock.release()

    concurrent_done = threading.Event()

    def concurrent_op() -> None:
        with session._op_scope():
            concurrent_done.set()

    other = threading.Thread(target=concurrent_op)
    other.start()
    assert concurrent_done.wait(timeout=1.0)
    other.join(timeout=1.0)

    release_backoff.set()
    worker.join(timeout=2.0)
    session.close()
    assert not worker.is_alive()
    assert result == [None]
    assert attempts == (1 if failure_mode == "status_timeout" else 3)
    assert sleep_delays == [1, 2]


def test_get_status_does_not_reacquire_lock_when_closed_during_backoff():
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False

    in_backoff = threading.Event()
    release_backoff = threading.Event()
    attempts = 0

    def fake_sleep(_delay: float) -> None:
        in_backoff.set()
        assert release_backoff.wait(timeout=2.0)

    session = MqttSession(printer, sleep=fake_sleep)

    def mock_connect(_client):
        nonlocal attempts
        attempts += 1
        raise ConnectionRefusedError("refused")

    session._connect = mock_connect

    result: list[object] = []
    worker = threading.Thread(target=lambda: result.append(session.get_status(timeout=0.01, retries=2)))
    worker.start()

    assert in_backoff.wait(timeout=2.0)
    session.close()
    release_backoff.set()
    worker.join(timeout=2.0)
    assert not worker.is_alive()
    assert result == [None]
    assert attempts == 1


def _make_printer():
    printer = MagicMock()
    printer.ip = "192.168.1.10"
    printer.access_code = "12345678"
    printer.serial = "SERIAL001"
    printer.cert_fingerprint = None
    printer.simulation_mode = False
    return printer


class _MinimalClient:
    """Fake paho client intentionally omitting user_data_set unless needed."""

    def __init__(self, *, loop_start_exc=None, publish_fn=None, subscribe_fn=None):
        self.on_connect = None
        self.on_disconnect = None
        self.on_message = None
        self.on_publish = None
        self.loop_start_exc = loop_start_exc
        self.publish_fn = publish_fn
        self.subscribe_fn = subscribe_fn
        self.disconnects = 0
        self.publishes = []

    def loop_start(self):
        if self.loop_start_exc is not None:
            raise self.loop_start_exc

    def loop_stop(self):
        return None

    def disconnect(self):
        self.disconnects += 1

    def subscribe(self, topic):
        if self.subscribe_fn is not None:
            return self.subscribe_fn(topic)
        return (0, 1)

    def publish(self, topic, payload, qos=0):
        self.publishes.append((topic, payload, qos))
        if self.publish_fn is not None:
            return self.publish_fn(self, topic, payload, qos)
        return SimpleNamespace(rc=0, mid=len(self.publishes))


def _deliver_msg(client, payload_dict):
    msg = SimpleNamespace(payload=json.dumps(payload_dict).encode("utf-8"))
    client.on_message(client, None, msg)


def test_ensure_connected_loop_start_failure_timeout_and_close_edges():
    printer = _make_printer()
    client = _MinimalClient(loop_start_exc=RuntimeError("loop thread failed"))
    session = MqttSession(printer, client_factory=lambda _p: client, sleep=lambda _s: None)
    session._connect = lambda _c: None
    try:
        assert session.ensure_connected(0.01) is False
    finally:
        session.close()

    # Already closed -> False immediately
    assert session.ensure_connected(0.01) is False

    # Closed while acquiring/holding _state_lock or right as connected_event fires
    class _ClosingOnConnectClient(_MinimalClient):
        pass

    c2 = _ClosingOnConnectClient()
    s2 = MqttSession(printer, client_factory=lambda _p: c2, sleep=lambda _s: None)

    def connect_then_close(c):
        c.on_connect(c, None, None, 0)
        s2.close()

    s2._connect = connect_then_close
    try:
        assert s2.ensure_connected(0.05) is False
    finally:
        s2.close()


def test_ensure_connected_closed_before_bind_returns_false():
    printer = _make_printer()

    class _CloseInUserData(_MinimalClient):
        def __init__(self, sess_ref):
            super().__init__()
            self._sess_ref = sess_ref

        def user_data_set(self, _data):
            self._sess_ref[0].close()

    ref: list[MqttSession] = []
    session = MqttSession(printer, client_factory=lambda _p: _CloseInUserData(ref))
    ref.append(session)
    try:
        assert session.ensure_connected(0.05) is False
    finally:
        session.close()


def test_send_print_command_connect_failed_rc_and_not_live_and_closed():
    printer = _make_printer()

    # Broker rejects with rc=5 -> connect_failed=True, connect_rc=5
    c_fail = _MinimalClient()
    s_fail = MqttSession(printer, client_factory=lambda _p: c_fail)
    s_fail._connect = lambda c: c.on_connect(c, None, None, 5)
    try:
        res = s_fail.send_print_command('{"print":{"command":"project_file"}}', timeout=0.05)
        assert res.accepted is False
        assert res.published is False
        assert res.connect_failed is True
        assert res.connect_rc == 5
    finally:
        s_fail.close()

    # Subscribe failure leaves _live=False even though connected_event fired -> not live branch
    c_sub_fail = _MinimalClient(subscribe_fn=lambda _t: (_ for _ in ()).throw(RuntimeError("sub err")))
    s_sub = MqttSession(printer, client_factory=lambda _p: c_sub_fail)
    s_sub._connect = lambda c: c.on_connect(c, None, None, 0)
    try:
        res = s_sub.send_print_command('{"print":{"command":"project_file"}}', timeout=0.05)
        assert res.accepted is False
        assert res.published is False
        assert res.connect_failed is False
    finally:
        s_sub.close()

    # Closed before call -> returns unaccepted/unpublished immediately
    assert s_sub.send_print_command('{"print":{"command":"project_file"}}', timeout=0.05).published is False


def test_send_print_command_closed_between_connect_and_collector_and_pre_publish_errors():
    printer = _make_printer()

    # Closed right after ensure_connected succeeds
    c_close = _MinimalClient()
    s_close = MqttSession(printer, client_factory=lambda _p: c_close)
    s_close._connect = lambda c: c.on_connect(c, None, None, 0)
    orig_ensure = s_close.ensure_connected

    def ensure_then_close(timeout):
        ok = orig_ensure(timeout)
        s_close._closed = True
        return ok

    s_close.ensure_connected = ensure_then_close  # type: ignore[method-assign]
    try:
        res = s_close.send_print_command('{"print":{"command":"project_file"}}', timeout=0.05)
        assert res.accepted is False
        assert res.published is False
    finally:
        s_close.close()

    # Pre-publish BambuError is re-raised directly
    s_bambu = MqttSession(printer, client_factory=lambda _p: _MinimalClient())
    s_bambu._connect = lambda _c: (_ for _ in ()).throw(BambuError("bad cfg", exit_code=5))
    try:
        with pytest.raises(BambuError, match="bad cfg"):
            s_bambu.send_print_command('{"print":{"command":"project_file"}}', timeout=0.05)
    finally:
        s_bambu.close()

    # Pre-publish SSLCertVerificationError is classified into TLSError and raised
    s_tls = MqttSession(printer, client_factory=lambda _p: _MinimalClient())
    s_tls._connect = lambda _c: (_ for _ in ()).throw(ssl.SSLCertVerificationError("self signed"))
    try:
        with pytest.raises(TLSError):
            s_tls.send_print_command('{"print":{"command":"project_file"}}', timeout=0.05)
    finally:
        s_tls.close()


def test_print_ack_collector_developer_on_and_on_message_exception_catch():
    printer = _make_printer()

    def pub_dev_on(client, _topic, _payload, _qos):
        # fun=3EC18FFF9CFF has bit 0x20000000 cleared -> developer_mode() is True
        _deliver_msg(client, {"print": {"fun": "3EC18FFF9CFF"}})
        _deliver_msg(client, {"print": {"command": "project_file", "result": "success"}})
        return SimpleNamespace(rc=0, mid=1)

    client = _MinimalClient(publish_fn=pub_dev_on)
    session = MqttSession(printer, client_factory=lambda _p: client)
    session._connect = lambda c: c.on_connect(c, None, None, 0)
    try:
        res = session.send_print_command('{"print":{"command":"project_file"}}', timeout=0.2)
        assert res.accepted is True
        assert res.ack_ok is True
        assert res.developer_on is True
        assert res.developer_off is False
    finally:
        session.close()

    # _on_message catches collector exceptions and logs warning
    bad_collector = MagicMock(spec=PrintAckCollector)
    bad_collector.handle_print_report.side_effect = RuntimeError("collector boom")
    session._print_ack_collector = bad_collector
    with patch("bambu_cli.protocols.mqtt_session.logger") as mock_logger:
        _deliver_msg(client, {"print": {"wifi_signal": "-50dBm"}})
    assert any("MQTT message handling error" in str(c) for c in mock_logger.warning.call_args_list)


def test_send_command_oserror_retry_exhaustion_and_post_issue_errors():
    printer = _make_printer()
    sleeps: list[float] = []
    attempts = 0

    def connect_oserror(_c):
        nonlocal attempts
        attempts += 1
        raise OSError("network unreachable")

    session = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=sleeps.append)
    session._connect = connect_oserror
    try:
        assert session.send_command('{"print":{"command":"pause"}}', timeout=0.01, retries=2) is False
        assert attempts == 3
        assert sleeps == [1, 2]
    finally:
        session.close()

    # OSError raised inside publish before _command_issued=True -> retries and returns False
    pub_sleeps: list[float] = []
    c_post = _MinimalClient(publish_fn=lambda *_a: (_ for _ in ()).throw(OSError("broken pipe")))
    s_post = MqttSession(printer, client_factory=lambda _p: c_post, sleep=pub_sleeps.append)
    s_post._connect = lambda c: c.on_connect(c, None, None, 0)
    try:
        assert s_post.send_command('{"print":{"command":"pause"}}', timeout=0.05, retries=2) is False
        assert pub_sleeps == [1, 2]
        assert len(c_post.publishes) == 3
    finally:
        s_post.close()

    # Post-issue timeout: publish() succeeds (rc=0, _command_issued=True) without on_publish -> CommandUnconfirmed
    timeout_sleeps: list[float] = []
    c_timeout = _MinimalClient()
    s_timeout = MqttSession(printer, client_factory=lambda _p: c_timeout, sleep=timeout_sleeps.append)
    s_timeout._connect = lambda c: c.on_connect(c, None, None, 0)
    try:
        with pytest.raises(CommandUnconfirmed):
            s_timeout.send_command('{"print":{"command":"pause"}}', timeout=0.01, retries=2)
        assert timeout_sleeps == []
        assert len(c_timeout.publishes) == 1
    finally:
        s_timeout.close()

    # Post-issue OSError during wait after publish() succeeds (_command_issued=True) -> CommandUnconfirmed
    wait_err_sleeps: list[float] = []
    c_wait_err = _MinimalClient()
    s_wait_err = MqttSession(printer, client_factory=lambda _p: c_wait_err, sleep=wait_err_sleeps.append)
    s_wait_err._connect = lambda c: c.on_connect(c, None, None, 0)

    def pub_then_break_wait(_client, _topic, _payload, _qos):
        s_wait_err._publish_event.wait = MagicMock(side_effect=OSError("socket reset"))  # type: ignore[method-assign]
        return SimpleNamespace(rc=0, mid=1)

    c_wait_err.publish_fn = pub_then_break_wait
    try:
        with pytest.raises(CommandUnconfirmed):
            s_wait_err.send_command('{"print":{"command":"pause"}}', timeout=0.05, retries=2)
        assert wait_err_sleeps == []
        assert len(c_wait_err.publishes) == 1
    finally:
        s_wait_err.close()

    # _publish_ok becoming True right after wait timeout still returns True
    c_late = _MinimalClient()
    s_late = MqttSession(printer, client_factory=lambda _p: c_late, sleep=lambda _s: None)
    s_late._connect = lambda c: c.on_connect(c, None, None, 0)

    class _FalseWaitSetOk:
        def wait(self, _timeout=None):
            s_late._publish_ok = True
            return False

        def set(self):
            return None

        def is_set(self):
            return False

    with patch("bambu_cli.protocols.mqtt_session.threading.Event", return_value=_FalseWaitSetOk()):
        # Ensure connected_event.wait also works cleanly by bypassing ensure_connected
        s_late.ensure_connected = lambda _t: True  # type: ignore[method-assign]
        s_late._client = c_late
        s_late._live = True
        try:
            assert s_late.send_command('{"print":{"command":"pause"}}', timeout=0.01, retries=0) is True
        finally:
            s_late.close()

    # _live drops right before _issue_pending -> not issued -> retries & returns False
    drop_sleeps: list[float] = []
    c_drop = _MinimalClient()
    s_drop = MqttSession(printer, client_factory=lambda _p: c_drop, sleep=drop_sleeps.append)

    def connect_then_clear_live(c):
        c.on_connect(c, None, None, 0)

    s_drop._connect = connect_then_clear_live
    s_drop._issue_pending = lambda: None  # type: ignore[method-assign]
    try:
        assert s_drop.send_command('{"print":{"command":"pause"}}', timeout=0.005, retries=1) is False
        assert drop_sleeps == [1]
    finally:
        s_drop.close()

    # Close during wait timeout sleep on line 547
    s_wait_close = MqttSession(
        printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s_wait_close.close()
    )
    s_wait_close._connect = lambda c: c.on_connect(c, None, None, 0)
    s_wait_close._issue_pending = lambda: None  # type: ignore[method-assign]
    try:
        assert s_wait_close.send_command('{"print":{"command":"pause"}}', timeout=0.005, retries=2) is False
    finally:
        s_wait_close.close()

    # Closed send_command returns False immediately
    assert s_drop.send_command('{"print":{"command":"pause"}}', timeout=0.01, retries=1) is False


def test_send_command_close_during_wait_and_backoff():
    printer = _make_printer()

    # Close while waiting on publish_event AFTER _command_issued=False -> returns False
    s1 = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s1.close())
    s1._connect = lambda c: c.on_connect(c, None, None, 0)
    # Force _issue_pending not to set _command_issued so publish_event.wait returns after close()
    s1._issue_pending = lambda: None  # type: ignore[method-assign]
    t1 = threading.Timer(0.01, s1.close)
    t1.start()
    try:
        assert s1.send_command('{"print":{"command":"pause"}}', timeout=1.0, retries=1) is False
    finally:
        t1.join(timeout=1.0)
        s1.close()

    # Close during OSError backoff sleep -> returns False without further attempts
    attempts = 0

    def fail_connect(_c):
        nonlocal attempts
        attempts += 1
        raise OSError("down")

    s2 = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s2.close())
    s2._connect = fail_connect
    try:
        assert s2.send_command('{"print":{"command":"pause"}}', timeout=0.01, retries=2) is False
        assert attempts == 1
    finally:
        s2.close()

    # Close during connection-timeout backoff sleep -> returns False
    s3 = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s3.close())
    s3._connect = lambda _c: None
    try:
        assert s3.send_command('{"print":{"command":"pause"}}', timeout=0.005, retries=2) is False
    finally:
        s3.close()


def test_get_version_retries_broker_failure_timeout_and_errors():
    printer = _make_printer()

    # Connection timeout retries and exhausts
    sleeps_conn: list[float] = []
    attempts_conn = 0
    s_conn = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=sleeps_conn.append)

    def no_connect(_c):
        nonlocal attempts_conn
        attempts_conn += 1

    s_conn._connect = no_connect
    try:
        assert s_conn.get_version(timeout=0.005, retries=2) is None
        assert attempts_conn == 3
        assert sleeps_conn == [1, 2]
    finally:
        s_conn.close()

    # Broker failure (rc=5) aborts immediately without retry
    attempts_rc = 0
    sleeps_rc: list[float] = []
    s_rc = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=sleeps_rc.append)

    def bad_rc(c):
        nonlocal attempts_rc
        attempts_rc += 1
        c.on_connect(c, None, None, 5)

    s_rc._connect = bad_rc
    try:
        assert s_rc.get_version(timeout=0.05, retries=2) is None
        assert attempts_rc == 1
        assert sleeps_rc == []
    finally:
        s_rc.close()

    # Version reply timeout retries, and OSError retries
    sleeps_ver: list[float] = []
    s_ver = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=sleeps_ver.append)
    s_ver._connect = lambda c: c.on_connect(c, None, None, 0)
    try:
        assert s_ver.get_version(timeout=0.005, retries=1) is None
        assert sleeps_ver == [1]
    finally:
        s_ver.close()

    sleeps_os: list[float] = []
    s_os = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=sleeps_os.append)
    s_os._connect = lambda _c: (_ for _ in ()).throw(OSError("reset"))
    try:
        assert s_os.get_version(timeout=0.01, retries=1) is None
        assert sleeps_os == [1]
    finally:
        s_os.close()

    # TLS verification error raises TLSError
    s_tls = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: None)
    s_tls._connect = lambda _c: (_ for _ in ()).throw(ssl.SSLCertVerificationError("bad cert"))
    try:
        with pytest.raises(TLSError):
            s_tls.get_version(timeout=0.01, retries=1)
    finally:
        s_tls.close()

    # Closed during backoff / before entry / after wait / during OSError
    s_closed = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s_closed.close())
    s_closed._connect = lambda _c: None
    try:
        assert s_closed.get_version(timeout=0.005, retries=2) is None
        assert s_closed.get_version(timeout=0.005, retries=1) is None
    finally:
        s_closed.close()

    # Close during version_event timeout sleep (line 589) & OSError sleep (line 598)
    s_ver_sleep_close = MqttSession(
        printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s_ver_sleep_close.close()
    )
    s_ver_sleep_close._connect = lambda c: c.on_connect(c, None, None, 0)
    try:
        assert s_ver_sleep_close.get_version(timeout=0.005, retries=1) is None
    finally:
        s_ver_sleep_close.close()

    s_os_sleep_close = MqttSession(
        printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: s_os_sleep_close.close()
    )
    s_os_sleep_close._connect = lambda _c: (_ for _ in ()).throw(OSError("err"))
    try:
        assert s_os_sleep_close.get_version(timeout=0.005, retries=1) is None
    finally:
        s_os_sleep_close.close()

    # Close set right inside get_version OSError handler (line 596)
    s_os_closed = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: None)

    def connect_close_and_raise(_c):
        s_os_closed.close()
        raise OSError("closed during connect")

    s_os_closed._connect = connect_close_and_raise
    try:
        assert s_os_closed.get_version(timeout=0.01, retries=1) is None
    finally:
        s_os_closed.close()

    # get_version with _client cleared before publish (579->582) & _close_event set after wait (587)
    s_ver_none = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: None)
    s_ver_none.ensure_connected = lambda _t: True  # type: ignore[method-assign]
    s_ver_none._client = None
    try:
        t_close = threading.Timer(0.005, s_ver_none.close)
        t_close.start()
        assert s_ver_none.get_version(timeout=0.05, retries=0) is None
        t_close.join(timeout=1.0)
    finally:
        s_ver_none.close()


def test_session_internal_edge_cases_and_get_status_close_paths():
    printer = _make_printer()
    session = MqttSession(printer, client_factory=lambda _p: _MinimalClient())
    try:
        # >64 non-command mids clears the tracking set
        for mid in range(1, 67):
            session._record_non_command_mid(SimpleNamespace(mid=mid))
        assert len(session._non_command_mids) == 1

        # _on_publish with non-int mid sets _publish_ok when command issued
        session._command_issued = True
        session._publish_ok = False
        session._on_publish(None, None, None)
        assert session._publish_ok is True

        # _on_disconnect clears _live
        session._live = True
        session._on_disconnect(None, None, 0)
        assert session._live is False

        # get_status when event fires but snapshot is incomplete -> retry/None
        session._connect = lambda c: c.on_connect(c, None, None, 0)
        session._sleep = lambda _s: None

        def partial_publish(_client, _topic, _payload, _qos):
            session._status_event.set()
            return SimpleNamespace(rc=0, mid=1)

        session._client_factory = lambda _p: _MinimalClient(publish_fn=partial_publish)
        assert session.get_status(timeout=0.01, retries=0) is None
    finally:
        session.close()

    # Closed helpers
    assert session._sleep_or_cancel(0.1) is True
    assert session._snapshot_or_arm(True) == (None, None)
    assert session.get_status(timeout=0.01, retries=1) is None

    # get_status returns complete snapshot when assembled right after final wait timeout (line 456)
    s_late_full = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: None)
    s_late_full._connect = lambda c: c.on_connect(c, None, None, 0)
    full_state = {"gcode_state": "IDLE", "mc_percent": 0, "bed_temper": 25, "nozzle_temper": 25}

    class _TimeoutThenPopulateEvent:
        def wait(self, _timeout=None):
            s_late_full._print_state.update(full_state)
            s_late_full._print_state_at = time.monotonic()
            return False

        def set(self):
            return None

    try:
        with patch.object(s_late_full, "_snapshot_or_arm", return_value=(None, _TimeoutThenPopulateEvent())):
            snap = s_late_full.get_status(timeout=0.01, retries=0)
        assert snap == full_state
    finally:
        s_late_full.close()

    # get_status returns None when closed right inside OSError handler (line 444)
    s_err_close = MqttSession(printer, client_factory=lambda _p: _MinimalClient(), sleep=lambda _s: None)

    def err_and_close(_c):
        s_err_close.close()
        raise OSError("boom")

    s_err_close._connect = err_and_close
    try:
        assert s_err_close.get_status(timeout=0.01, retries=1) is None
    finally:
        s_err_close.close()
