"""Tests for MqttSession connection timeout retrying and broker failure handling."""

import threading
from unittest.mock import MagicMock

import pytest

from bambu_cli.protocols.mqtt_session import MqttSession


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

