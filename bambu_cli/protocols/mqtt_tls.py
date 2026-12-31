"""MQTT TLS client construction and connect.

Pinning uses :class:`PinningSSLContext` — a real ``ssl.SSLContext`` subclass
whose ``wrap_socket`` completes the handshake and calls
``verify_cert_fingerprint``. paho 2.x wraps with
``do_handshake_on_connect=False`` and then calls ``do_handshake()`` itself;
we handshake and pin inside ``wrap_socket`` so a later ``do_handshake`` is a
no-op and the pin is a straight ``tlspin`` call.
"""

from __future__ import annotations

import secrets
import socket
import ssl
from typing import TYPE_CHECKING, Any

from bambu_cli.logging_utils import logger
from bambu_cli.utils import _resolve_ip

if TYPE_CHECKING:
    mqtt: Any


def __getattr__(name: str) -> Any:
    if name == "mqtt":
        try:
            import paho.mqtt.client as paho_mqtt
        except ImportError:
            paho_mqtt = None
        globals()["mqtt"] = paho_mqtt
        return paho_mqtt
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _require_mqtt():
    """Ensure paho-mqtt is importable; abort with config exit if missing."""
    if globals().get("mqtt") is not None:
        return
    try:
        import paho.mqtt.client as paho_mqtt

        globals()["mqtt"] = paho_mqtt
    except ImportError:
        logger.error(
            "Missing dependency: paho-mqtt. Reinstall the package "
            "(e.g. `uv pip install -e .` from a source checkout, or `pip install platecli`)."
        )
        from bambu_cli.constants import EXIT_CONFIG_ERROR
        from bambu_cli.errors import abort

        abort("", exit_code=EXIT_CONFIG_ERROR)


class PinningSSLContext(ssl.SSLContext):
    """TLS client context that pins the peer cert after handshake."""

    expected_fingerprint: str

    def wrap_socket(self, sock, *args, **kwargs):
        kwargs = dict(kwargs)
        kwargs["do_handshake_on_connect"] = False
        tls_sock = super().wrap_socket(sock, *args, **kwargs)
        try:
            tls_sock.do_handshake()
            from bambu_cli.tlspin import verify_cert_fingerprint

            verify_cert_fingerprint(tls_sock.getpeercert(binary_form=True), self.expected_fingerprint)
            return tls_sock
        except Exception:
            try:
                tls_sock.close()
            except Exception:
                pass
            raise


def pinning_ssl_context(expected_fingerprint: str) -> PinningSSLContext:
    ctx = PinningSSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    ctx.expected_fingerprint = expected_fingerprint
    return ctx


class _SimMqttClient:
    """Small MQTT stand-in for --sim without importing test-only mocks."""

    def __init__(self):
        self.on_connect = None
        self.on_message = None
        self.on_publish = None

    def username_pw_set(self, username, password):
        pass

    def tls_set(self, *args, **kwargs):
        pass

    def tls_insecure_set(self, *args, **kwargs):
        pass

    def connect(self, host, port, keepalive=10):
        if self.on_connect:
            self.on_connect(self, None, None, 0)

    def subscribe(self, topic):
        pass

    def publish(self, topic, payload, qos=0):
        if self.on_publish:
            self.on_publish(self, None, 1)

    def loop_start(self):
        pass

    def loop_stop(self):
        pass

    def disconnect(self):
        pass

    def socket(self):
        return None


def probe_cert_fingerprint(host, port=990, timeout=5):
    """Open a TLS connection purely to read the server cert's SHA-256 fingerprint."""
    from bambu_cli.tlspin import fingerprint_sha256

    resolved = _resolve_ip(host, timeout=timeout)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((resolved, port), timeout) as raw, ctx.wrap_socket(raw, server_hostname=host) as tls:
        return fingerprint_sha256(tls.getpeercert(binary_form=True))


def _paho_client(client_id="", *, reconnect=False):
    """A paho client that, by default, never reconnects on its own.

    paho keeps an unacknowledged QoS-1 PUBLISH and resends it (DUP set) when
    its network loop reconnects after a drop, so a command that reached the
    printer just before the connection died would run twice. Command callers
    own reconnection: one-shot commands retry with a fresh client only while
    nothing was published, and ``MqttSession.ensure_connected`` builds a new
    client (with an empty in-flight queue) after a drop. ``reconnect=True`` is
    for the status monitor, which publishes only an idempotent QoS-0 pushall.

    The client ID is never empty: paho's fallback for a broker that rejects an
    empty ID is a reconnect, which ``reconnect=False`` also switches off.
    """
    client_id = client_id or f"plate-{secrets.token_hex(8)}"
    mqtt_mod = globals().get("mqtt")
    if mqtt_mod is None:
        _require_mqtt()
        mqtt_mod = globals()["mqtt"]
    try:
        return mqtt_mod.Client(mqtt_mod.CallbackAPIVersion.VERSION2, client_id, reconnect_on_failure=reconnect)
    except AttributeError:
        return mqtt_mod.Client(client_id, reconnect_on_failure=reconnect)


def create_mqtt_client(printer, client_id="", *, reconnect=False):
    if printer.simulation_mode:
        return _SimMqttClient()

    _require_mqtt()
    client = _paho_client(client_id, reconnect=reconnect)
    client.username_pw_set("bblp", printer.access_code)

    # A configured pin wins over insecure_tls: the user named the exact
    # certificate to trust, and FTPS already enforces it in that case.
    if printer.cert_fingerprint:
        client.tls_set_context(pinning_ssl_context(printer.cert_fingerprint))
        client.tls_insecure_set(True)
    elif printer.insecure_tls:
        client.tls_set(cert_reqs=ssl.CERT_NONE)
        client.tls_insecure_set(True)
    else:
        client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
    return client


def _mqtt_port(printer):
    """Configured MQTTS port, or 8883 when unset / unusable."""
    raw = getattr(printer, "mqtt_port", 8883)
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        return 8883
    try:
        port = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 8883
    if port < 1 or port > 65535:
        return 8883
    return port


def _mqtt_connect(printer, client):
    resolved_ip = _resolve_ip(printer.ip)
    timeout = printer.mqtt_timeout
    if hasattr(client, "_connect_timeout"):
        client._connect_timeout = timeout
    try:
        client.connect(resolved_ip, _mqtt_port(printer), keepalive=10)
    except ssl.SSLError as exc:
        from bambu_cli.tlspin import classify_tls_error

        tls_err = classify_tls_error(exc, transport="mqtt", during_connect=True)
        if tls_err is not None:
            raise tls_err from exc
        raise
