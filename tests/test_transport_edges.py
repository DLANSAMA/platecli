"""Edge paths in the FTPS transport and the SSRF layer that the main suites skip.

Roadmap section 3.1 sets per-module targets for ``protocols/ftps.py`` and
``netsafety.py``. These tests cover what was left: default-argument handling in
``ImplicitFTPS.connect``, cleanup when a socket or file will not close, the
non-TLS data-channel branch, the redirect handler's header rules, the HTTPS
handler's optional context, and the per-host throttle table's size cap. Nothing
here opens a socket.
"""

from __future__ import annotations

import ftplib
import ipaddress
import socket
import ssl
import types
import urllib.error
import urllib.request
from unittest.mock import Mock

import pytest
from bambu_cli.errors import BambuError

from bambu_cli import netsafety
from bambu_cli.protocols import ftps

_DER = b"\x30\x82edge-case-der"


# ---------------------------------------------------------------------------
# protocols/ftps.py
# ---------------------------------------------------------------------------
def test_sim_ftp_voidcmd_acknowledges():
    assert ftps._SimFtp().voidcmd("NOOP") == "200 OK"


class _FakeTlsSock:
    """A wrapped socket that records closes and can refuse to close."""

    def __init__(self, *, close_error=None, file=None):
        self.family = socket.AF_INET
        self.closed = False
        self._close_error = close_error
        self._file = file

    def getpeercert(self, binary_form=False):
        return _DER

    def makefile(self, mode, encoding=None):
        return self._file

    def close(self):
        self.closed = True
        if self._close_error:
            raise self._close_error


class _FakeContext:
    def __init__(self, tls):
        self._tls = tls
        self.check_hostname = None
        self.verify_mode = None

    def load_default_certs(self):
        pass

    def wrap_socket(self, sock, server_hostname=None):
        return self._tls


def _plain_printer():
    return types.SimpleNamespace(cert_fingerprint=None, insecure_tls=True)


def test_connect_keeps_preset_host_port_and_timeout_when_given_defaults():
    """host='', port<=0 and the -999 timeout sentinel mean 'keep what is set'."""
    seen = {}

    def create_connection(address, timeout):
        seen["address"] = address
        seen["timeout"] = timeout
        return _FakeTlsSock()

    tls = _FakeTlsSock(file=Mock())
    ftp = ftps.ImplicitFTPS()
    ftp.printer = _plain_printer()
    ftp.host = "printer.local"
    ftp.port = 990
    ftp.getresp = lambda: "220 hi"  # type: ignore[method-assign]

    welcome = ftp.connect("", 0, create_connection=create_connection, ssl_context_cls=lambda proto: _FakeContext(tls))

    assert welcome == "220 hi"
    assert seen["address"] == ("printer.local", 990)
    assert seen["timeout"] == ftp.timeout


def test_connect_failure_survives_files_and_sockets_that_will_not_close():
    """The handshake error is what the caller sees, not a secondary close error."""
    bad_file = Mock()
    bad_file.close.side_effect = OSError("file close failed")
    tls = _FakeTlsSock(close_error=OSError("socket close failed"), file=bad_file)

    ftp = ftps.ImplicitFTPS()
    ftp.printer = _plain_printer()

    def refuse_greeting():
        raise ftplib.error_temp("421 try later")

    ftp.getresp = refuse_greeting  # type: ignore[method-assign]

    with pytest.raises(ftplib.error_temp, match="421"):
        ftp.connect(
            "printer.local",
            990,
            5,
            create_connection=lambda address, timeout: _FakeTlsSock(),
            ssl_context_cls=lambda proto: _FakeContext(tls),
        )

    bad_file.close.assert_called_once()
    assert tls.closed is True


def _data_channel_client(printer):
    client = ftps.ImplicitFTPS.__new__(ftps.ImplicitFTPS)
    client._prot_p = True
    client.host = "printer.local"
    client.printer = printer
    client.sock = Mock(spec=ssl.SSLSocket)
    client.sock.session = None
    return client


def test_ntransfercmd_returns_the_raw_channel_when_the_session_is_not_protected(monkeypatch):
    client = _data_channel_client(_plain_printer())
    client._prot_p = False
    raw = Mock()
    monkeypatch.setattr(ftplib.FTP, "ntransfercmd", lambda self, cmd, rest=None: (raw, 7))

    conn, size = client.ntransfercmd("RETR x")

    assert conn is raw and size == 7
    client.sock.context.wrap_socket.assert_not_called()


def test_ntransfercmd_wrap_failure_closes_the_data_socket_and_reraises(monkeypatch):
    client = _data_channel_client(_plain_printer())
    raw = Mock()
    raw.close.side_effect = OSError("already detached")
    client.sock.context.wrap_socket.side_effect = ssl.SSLError("handshake failed")
    monkeypatch.setattr(ftplib.FTP, "ntransfercmd", lambda self, cmd, rest=None: (raw, 7))

    with pytest.raises(ssl.SSLError, match="handshake failed"):
        client.ntransfercmd("STOR x")

    raw.close.assert_called_once()


def test_ntransfercmd_pin_mismatch_reraises_even_if_the_socket_will_not_close(monkeypatch):
    client = _data_channel_client(types.SimpleNamespace(cert_fingerprint="ab" * 32, insecure_tls=False))
    wrapped = Mock()
    wrapped.getpeercert.return_value = _DER
    wrapped.close.side_effect = OSError("close failed")
    client.sock.context.wrap_socket.return_value = wrapped
    monkeypatch.setattr(ftplib.FTP, "ntransfercmd", lambda self, cmd, rest=None: (Mock(), 7))

    with pytest.raises(ssl.SSLError, match="fingerprint mismatch"):
        client.ntransfercmd("STOR x")

    wrapped.close.assert_called_once()


def test_connect_keyboard_interrupt_during_getresp_closes_file_and_socket():
    bad_file = Mock()
    tls = _FakeTlsSock(file=bad_file)
    raw_sock = _FakeTlsSock()

    ftp = ftps.ImplicitFTPS()
    ftp.printer = _plain_printer()
    ftp.getresp = Mock(side_effect=KeyboardInterrupt())  # type: ignore[method-assign]

    with pytest.raises(KeyboardInterrupt):
        ftp.connect(
            "printer.local",
            990,
            5,
            create_connection=lambda address, timeout: raw_sock,
            ssl_context_cls=lambda proto: _FakeContext(tls),
        )

    bad_file.close.assert_called_once()
    assert tls.closed is True


def test_create_raw_ftp_keyboard_interrupt_during_login_closes_ftp(monkeypatch):
    fake_file = Mock()
    tls = _FakeTlsSock(file=fake_file)

    class _FakeImplicitFTPS(ftps.ImplicitFTPS):
        def connect(self, host="", port=990, timeout=-999, source_address=None, **_kw):
            self.sock = tls
            self.file = fake_file
            return "220 ready"

        def login(self, user="", passwd="", acct=""):
            raise KeyboardInterrupt()

    monkeypatch.setattr(ftps, "_resolve_ip", lambda host: "10.0.0.2")
    monkeypatch.setattr(ftps, "ImplicitFTPS", _FakeImplicitFTPS)
    printer = types.SimpleNamespace(
        simulation_mode=False,
        ip="10.0.0.2",
        access_code="12345678",
        cert_fingerprint=None,
        insecure_tls=True,
    )

    with pytest.raises(KeyboardInterrupt):
        ftps._create_raw_ftp(printer, timeout=5)

    fake_file.close.assert_called_once()
    assert tls.closed is True


@pytest.mark.parametrize("raise_exc", [None, RuntimeError("boom"), KeyboardInterrupt()])
def test_monitor_status_tears_down_mqtt_before_stopping_progress(raise_exc, monkeypatch):
    import json
    import sys
    import threading

    from bambu_cli.protocols import mqtt_monitor

    events: list[str] = []
    progress_kwargs: list[dict] = []

    class _FakeProgress:
        def __init__(self, *a, **k):
            progress_kwargs.append(k)

        def start(self):
            events.append("progress.start")

        def add_task(self, *a, **k):
            return 1

        def update(self, *a, **k):
            pass

        def stop(self):
            events.append("progress.stop")

    class _FakeClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None
            self.userdata = None

        def user_data_set(self, data):
            self.userdata = data

        def subscribe(self, topic):
            pass

        def publish(self, topic, payload, qos=0):
            pass

        def loop_start(self):
            self.on_connect(self, self.userdata, None, 0)
            state = "FINISH" if raise_exc is None else "RUNNING"
            msg = types.SimpleNamespace(
                payload=json.dumps({"print": {"gcode_state": state, "mc_percent": 50}}).encode()
            )
            self.on_message(self, self.userdata, msg)

        def disconnect(self):
            events.append("client.disconnect")

        def loop_stop(self):
            events.append("client.loop_stop")

    real_event_cls = threading.Event
    event_calls = [0]

    class _InterruptWaitEvent(real_event_cls):
        def wait(self, timeout=None):
            if raise_exc is not None:
                raise raise_exc
            return super().wait(timeout)

    def _event_factory():
        event_calls[0] += 1
        if event_calls[0] == 1:
            return _InterruptWaitEvent()
        return real_event_cls()

    orig_teardown = mqtt_monitor._teardown_mqtt_client

    def _recording_teardown(client):
        events.append("teardown")
        orig_teardown(client)

    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("rich.progress.Progress", _FakeProgress)
    monkeypatch.setattr(mqtt_monitor, "_client_factory", lambda f: lambda printer, **_kw: _FakeClient())
    monkeypatch.setattr(mqtt_monitor, "_connect", lambda p, c: None)
    monkeypatch.setattr(mqtt_monitor, "_teardown_mqtt_client", _recording_teardown)
    monkeypatch.setattr(mqtt_monitor.threading, "Event", _event_factory)

    printer = types.SimpleNamespace(simulation_mode=False, serial="SN", mqtt_timeout=0.2)
    args = types.SimpleNamespace(json=False)

    if isinstance(raise_exc, RuntimeError):
        with pytest.raises(RuntimeError, match="boom"):
            mqtt_monitor.monitor_status(args, printer)
    elif raise_exc is not None:
        with pytest.raises(BambuError, match="may still be running"):
            mqtt_monitor.monitor_status(args, printer)
    else:
        mqtt_monitor.monitor_status(args, printer)

    assert "progress.start" in events
    assert "teardown" in events
    assert "progress.stop" in events
    assert events.index("teardown") < events.index("progress.stop")
    assert events.index("client.loop_stop") < events.index("progress.stop")
    assert progress_kwargs[-1]["console"].stderr is True


@pytest.mark.parametrize(
    "fault_mode",
    ["subscribe_exc", "publish_exc", "publish_rc"],
)
def test_monitor_status_on_connect_subscribe_or_publish_failure_does_not_hang(fault_mode, caplog):
    import threading
    from unittest.mock import patch

    from bambu_cli.constants import EXIT_NETWORK_ERROR
    from bambu_cli.errors import PrinterConnectionError
    from bambu_cli.protocols import mqtt_monitor

    class _FaultyClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None
            self.stopped = False

        def user_data_set(self, data):
            pass

        def subscribe(self, topic):
            if fault_mode == "subscribe_exc":
                raise RuntimeError("subscribe boom")

        def publish(self, topic, payload, qos=0):
            if fault_mode == "publish_exc":
                raise OSError("publish boom")
            if fault_mode == "publish_rc":
                return types.SimpleNamespace(rc=4)
            return types.SimpleNamespace(rc=0)

        def loop_start(self):
            self.on_connect(self, None, None, 0)

        def loop_stop(self):
            self.stopped = True

        def disconnect(self):
            pass

    client = _FaultyClient()
    printer = types.SimpleNamespace(simulation_mode=False, serial="SN", mqtt_timeout=5.0)
    args = types.SimpleNamespace(json=True)
    outcome: dict[str, object] = {}

    def target():
        try:
            with (
                patch.object(mqtt_monitor, "_client_factory", lambda f: lambda p, **_kw: client),
                patch.object(mqtt_monitor, "_connect", lambda p, c: None),
            ):
                mqtt_monitor.monitor_status(args, printer)
            outcome["result"] = "returned"
        except BaseException as exc:
            outcome["result"] = exc

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout=1.5)
    assert not worker.is_alive(), "monitor_status hung on on_connect subscribe/publish failure"
    err = outcome.get("result")
    assert isinstance(err, PrinterConnectionError)
    assert err.exit_code == EXIT_NETWORK_ERROR
    assert err.failed_step == "mqtt"
    assert client.stopped is True


def test_monitor_status_reconnect_pushall_failure_keeps_running_until_finish(monkeypatch, caplog):
    import json

    from bambu_cli.protocols import mqtt_monitor

    class _ReconnectClient:
        def __init__(self):
            self.on_connect = None
            self.on_message = None
            self.userdata = None
            self._pub_calls = 0

        def user_data_set(self, data):
            self.userdata = data

        def subscribe(self, topic):
            pass

        def publish(self, topic, payload, qos=0):
            self._pub_calls += 1
            if self._pub_calls == 1:
                return types.SimpleNamespace(rc=0)
            return types.SimpleNamespace(rc=4)

        def loop_start(self):
            # Initial connect succeeds.
            self.on_connect(self, self.userdata, None, 0)
            # Subsequent auto-reconnect pushall returns rc=4; monitor must keep running.
            self.on_connect(self, self.userdata, None, 0)
            msg = types.SimpleNamespace(
                payload=json.dumps({"print": {"gcode_state": "FINISH", "mc_percent": 100}}).encode()
            )
            self.on_message(self, self.userdata, msg)

        def loop_stop(self):
            pass

        def disconnect(self):
            pass

    client = _ReconnectClient()
    monkeypatch.setattr(mqtt_monitor, "_client_factory", lambda f: lambda printer, **_kw: client)
    monkeypatch.setattr(mqtt_monitor, "_connect", lambda p, c: None)
    printer = types.SimpleNamespace(simulation_mode=False, serial="SN", mqtt_timeout=0.5)

    with caplog.at_level("WARNING"):
        mqtt_monitor.monitor_status(types.SimpleNamespace(json=True), printer)

    assert client._pub_calls == 2
    assert "MQTT monitor publish returned rc=4" in caplog.text


def test_monitor_status_rich_import_error_on_message_error_and_progress_stop_error(monkeypatch, caplog):
    import json
    import sys

    from bambu_cli.protocols import mqtt_monitor

    class _FakeClient:
        def __init__(self, payloads):
            self.on_connect = None
            self.on_message = None
            self.userdata = None
            self._payloads = payloads

        def user_data_set(self, data):
            self.userdata = data

        def subscribe(self, topic):
            pass

        def publish(self, topic, payload, qos=0):
            return types.SimpleNamespace(rc=0)

        def loop_start(self):
            self.on_connect(self, self.userdata, None, 0)
            for p in self._payloads:
                msg = types.SimpleNamespace(payload=json.dumps({"print": p}).encode())
                self.on_message(self, self.userdata, msg)

        def disconnect(self):
            pass

        def loop_stop(self):
            pass

    # 1) Rich ImportError fallback (lines 183-184) + on_message exception (lines 209-210)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setitem(sys.modules, "rich.progress", None)
    monkeypatch.setattr(mqtt_monitor, "_connect", lambda p, c: None)

    orig_alerts = mqtt_monitor.decode_report_alerts
    alert_calls = [0]

    def flaky_alerts(p):
        alert_calls[0] += 1
        if alert_calls[0] == 1:
            raise RuntimeError("alert decode boom")
        return orig_alerts(p)

    monkeypatch.setattr(mqtt_monitor, "decode_report_alerts", flaky_alerts)
    client1 = _FakeClient(
        [
            {"gcode_state": "RUNNING", "mc_percent": 10},
            {"gcode_state": "FINISH", "mc_percent": 100},
        ]
    )
    monkeypatch.setattr(mqtt_monitor, "_client_factory", lambda f: lambda printer, **_kw: client1)
    printer = types.SimpleNamespace(simulation_mode=False, serial="SN", mqtt_timeout=0.5)
    with caplog.at_level("WARNING"):
        mqtt_monitor.monitor_status(types.SimpleNamespace(json=False), printer)
    assert "MQTT message handling error: alert decode boom" in caplog.text

    # 2) progress.stop() raising during finally teardown (lines 229-230)
    monkeypatch.undo()
    monkeypatch.setattr(mqtt_monitor, "START_GRACE_S", 0.05)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)

    class _StopFailsProgress:
        def __init__(self, *a, **k):
            pass

        def start(self):
            pass

        def add_task(self, *a, **k):
            return 1

        def update(self, *a, **k):
            pass

        def stop(self):
            raise RuntimeError("stop failed")

    monkeypatch.setattr("rich.progress.Progress", _StopFailsProgress)
    monkeypatch.setattr(mqtt_monitor, "_connect", lambda p, c: None)
    client2 = _FakeClient([{"gcode_state": "FINISH", "mc_percent": 100}])
    monkeypatch.setattr(mqtt_monitor, "_client_factory", lambda f: lambda printer, **_kw: client2)
    mqtt_monitor.monitor_status(types.SimpleNamespace(json=False), printer)


def test_mqtt_tls_missing_paho_v1_fallback_and_transient_ssl_error(monkeypatch):
    import sys

    from bambu_cli.protocols import mqtt_tls

    # __getattr__("mqtt") when paho.mqtt.client cannot be imported (lines 29-30)
    had_mqtt = "mqtt" in mqtt_tls.__dict__
    orig_mqtt = mqtt_tls.__dict__.get("mqtt")
    try:
        mqtt_tls.__dict__.pop("mqtt", None)
        with monkeypatch.context() as mp:
            mp.setitem(sys.modules, "paho.mqtt.client", None)
            mp.setitem(sys.modules, "paho.mqtt", None)
            assert mqtt_tls.mqtt is None
    finally:
        if had_mqtt:
            mqtt_tls.__dict__["mqtt"] = orig_mqtt
        else:
            mqtt_tls.__dict__.pop("mqtt", None)

    # _paho_client when globals()["mqtt"] is None triggers _require_mqtt() (lines 156-157)
    with monkeypatch.context() as mp:
        mp.setattr(mqtt_tls, "mqtt", None)
        real_client = mqtt_tls._paho_client("cid-test", reconnect=False)
        assert real_client is not None

    # _paho_client v1 fallback when CallbackAPIVersion is absent (lines 160-161)
    fake_client = Mock()
    v1_mod = types.SimpleNamespace(Client=Mock(return_value=fake_client))
    with monkeypatch.context() as mp:
        mp.setattr(mqtt_tls, "mqtt", v1_mod)
        assert mqtt_tls._paho_client("cid-v1", reconnect=True) is fake_client
        v1_mod.Client.assert_called_once_with("cid-v1", reconnect_on_failure=True)

    # _mqtt_connect re-raises transient SSLError when classify_tls_error returns None (line 212)
    bad_client = Mock()
    bad_client.connect.side_effect = ssl.SSLEOFError("EOF occurred")
    printer = types.SimpleNamespace(ip="192.0.2.1", mqtt_timeout=2.0, mqtt_port=8883)
    with pytest.raises(ssl.SSLEOFError):
        mqtt_tls._mqtt_connect(printer, bad_client)


# ---------------------------------------------------------------------------
# netsafety.py
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _clean_netsafety_state():
    netsafety._dns_cache.clear()
    netsafety._last_request_at.clear()
    yield
    netsafety._dns_cache.clear()
    netsafety._last_request_at.clear()


def test_allow_private_accepts_ipv6_loopback_and_unique_local():
    for text in ("::1", "fd00::1"):
        assert netsafety._is_safe_ip(ipaddress.ip_address(text), allow_private=True) is True
        assert netsafety._is_safe_ip(ipaddress.ip_address(text), allow_private=False) is False


def test_a_refused_address_is_reported_once_even_if_dns_returns_it_twice(monkeypatch):
    entry = (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))
    monkeypatch.setattr(netsafety.socket, "getaddrinfo", lambda *a, **k: [entry, entry])

    with pytest.raises(netsafety.BlockedAddressError) as excinfo:
        netsafety._get_safe_connection("loop.example", 443, 5, None)

    assert str(excinfo.value).count("127.0.0.1") == 1


class _ClosingRaises:
    def close(self):
        raise OSError("close failed")


def test_redirect_limit_error_is_not_masked_by_a_response_that_will_not_close():
    handler = netsafety.SafeHTTPRedirectHandler()
    req = urllib.request.Request("https://example.com/start")
    req._bambu_redirect_hops = netsafety.MAX_DOWNLOAD_REDIRECT_HOPS

    with pytest.raises(urllib.error.URLError, match="Too many redirects"):
        handler.redirect_request(req, _ClosingRaises(), 302, "Found", {}, "https://example.com/next")


def test_cross_host_redirect_drops_credentials_and_adds_no_user_agent_that_was_never_set():
    handler = netsafety.SafeHTTPRedirectHandler()
    req = urllib.request.Request("https://a.example/start", headers={"Authorization": "Bearer secret"})

    new_req = handler.redirect_request(req, None, 302, "Found", {}, "https://b.example/next")

    assert new_req is not None
    assert not new_req.has_header("Authorization")
    assert not new_req.has_header("User-agent")


class _RecordingHttpsHandler(netsafety.SafeHTTPSHandler):
    def do_open(self, http_class, req, **kwargs):
        self.seen = kwargs
        return None


def test_https_handler_passes_context_and_hostname_check_only_when_it_has_them():
    handler = _RecordingHttpsHandler()
    for attr in ("_context", "_check_hostname"):
        handler.__dict__.pop(attr, None)
    req = urllib.request.Request("https://example.com/")

    handler.https_open(req)
    assert handler.seen == {}

    ctx = ssl.create_default_context()
    handler._context = ctx
    handler.https_open(req)
    assert handler.seen == {"context": ctx}

    handler._check_hostname = True
    handler.https_open(req)
    assert handler.seen == {"context": ctx, "check_hostname": True}


def _fill_throttle_table(age_seconds):
    import time

    stamp = time.monotonic() - age_seconds
    netsafety._last_request_at.update({f"host{i}.example": stamp for i in range(1000)})


def test_throttle_table_drops_stale_hosts_when_it_reaches_the_cap():
    _fill_throttle_table(age_seconds=120)

    netsafety._throttle_host("fresh.example", sleep=lambda s: None)

    assert list(netsafety._last_request_at) == ["fresh.example"]


def test_throttle_table_is_cleared_when_every_host_is_recent():
    _fill_throttle_table(age_seconds=1)

    netsafety._throttle_host("fresh.example", sleep=lambda s: None)

    assert list(netsafety._last_request_at) == ["fresh.example"]
