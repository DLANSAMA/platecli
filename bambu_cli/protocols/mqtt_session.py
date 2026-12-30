"""A long-lived MQTT client for one ``BambuPrinter``.

One-shot CLI commands still connect and tear down in ``mqtt_cmd``. The TUI
(and any other long-lived process) calls ``BambuPrinter.hold_mqtt()`` so
``status`` / ``send_command`` / ``get_version`` reuse a single TLS session
instead of opening a new one on every dashboard refresh.

Threading: operations are serialized on ``_op_lock``. paho callbacks run on
the network thread and only touch Events / the merged print dict — they never
take ``_op_lock``. Reconnect cannot re-issue a state-changing command: each
``send_command`` has a once-flag that survives ``on_connect`` firing again.
"""

from __future__ import annotations

import contextlib
import json
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any

from bambu_cli.errors import BambuError, PrinterStatusIncomplete
from bambu_cli.fault_catalog import format_mqtt_connect_error
from bambu_cli.logging_utils import logger
from bambu_cli.protocols.mqtt_cmd import _REQUIRED_STATUS_KEYS, _teardown_mqtt_client, decode_report, status_is_complete
from bambu_cli.report_compat import developer_mode, normalize_report
from bambu_cli.textsafe import display_safe
from bambu_cli.tlspin import classify_tls_error
from bambu_cli.utils import get_sequence_id

ClientFactory = Callable[[Any], Any]


@dataclass
class PrintCommandResult:
    """Outcome of an at-most-once ``project_file`` publish on a held session."""

    accepted: bool = False
    published: bool = False
    interrupted: bool = False
    connect_failed: bool = False
    connect_rc: Any = None
    reject_reason: str | None = None
    print_error: Any = None
    unrecognized_result: str | None = None
    developer_off: bool = False
    developer_on: bool = False
    ack_ok: bool = False
    error: Exception | None = None


class _PrintAckCollector:
    """Per-call collector inspecting ``print`` reports for ``project_file`` acks."""

    def __init__(self) -> None:
        self.print_error: Any = None
        self.reject_reason: str | None = None
        self.unrecognized_result: str | None = None
        self.command_accepted = threading.Event()
        self.wake = threading.Event()
        self.ack_seen = False
        self.ack_ok = False
        self.developer_off = False
        self.developer_on = False

    def handle_print_report(self, raw_print: dict[str, Any], normalized_print: dict[str, Any]) -> None:
        is_ack = raw_print.get("command") == "project_file"
        if is_ack:
            self.ack_seen = True
        should_wake = False
        mode = developer_mode(raw_print)
        if mode is True:
            self.developer_on = True
        elif mode is False and not self.ack_ok:
            self.developer_off = True
            should_wake = True
        pe = raw_print.get("print_error", 0)
        stale_snapshot = status_is_complete(normalized_print) and not self.ack_seen and not is_ack
        if pe and pe != 0 and not stale_snapshot:
            self.print_error = pe
            self.command_accepted.set()
            should_wake = True
        if is_ack:
            result = raw_print.get("result")
            if (
                result is None
                or result is True
                or (isinstance(result, str) and result.strip().lower() in ("", "success"))
            ):
                if not pe:
                    self.ack_ok = True
            elif result is False or isinstance(result, str):
                self.reject_reason = str(raw_print.get("reason") or result)
            else:
                self.unrecognized_result = repr(result)
            self.command_accepted.set()
            should_wake = True
        if should_wake:
            self.wake.set()


class MqttSession:
    """One paho client, reused until ``close()``."""

    def __init__(
        self,
        printer: Any,
        *,
        client_factory: ClientFactory | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._printer = printer
        self._client_factory = client_factory
        self._sleep = sleep
        self._op_lock = threading.RLock()
        self._state_lock = threading.RLock()
        self._client: Any = None
        self._live = False
        self._print_state: dict[str, Any] = {}
        self._awaiting_status = False
        self._awaiting_require_complete = True
        self._status_event = threading.Event()
        # Reports received since ``get_fresh_status`` asked; None when nobody is waiting.
        self._fresh_state: dict[str, Any] | None = None
        self._fresh_event = threading.Event()
        self._pending_payload: str | None = None
        self._pending_mid: int | None = None
        self._non_command_mids: set[int] = set()
        self._command_issued = False
        self._publishing_command = False
        self._publish_ok = False
        self._publish_event = threading.Event()
        self._version_modules: Any = None
        self._version_event = threading.Event()
        self._print_ack_collector: _PrintAckCollector | None = None
        self._connect_failed = False
        self._connect_rc: Any = None
        self._closed: bool = False
        self._close_event = threading.Event()
        self._connected_event = threading.Event()

    def _make_client(self) -> Any:
        if self._client_factory is not None:
            return self._client_factory(self._printer)
        from bambu_cli.protocols import mqtt as mqtt_mod

        return mqtt_mod.create_mqtt_client(self._printer)

    def _connect(self, client: Any) -> None:
        from bambu_cli.protocols import mqtt as mqtt_mod

        mqtt_mod._mqtt_connect(self._printer, client)

    def close(self) -> None:
        """Signal cancellation and tear down the client without blocking on ``_op_lock``.

        Safe to call twice or concurrently with an active status/command wait.
        """
        with self._state_lock:
            self._closed = True
            self._close_event.set()
            self._connected_event.set()
            self._status_event.set()
            self._fresh_event.set()
            self._publish_event.set()
            self._version_event.set()
            if self._print_ack_collector is not None:
                self._print_ack_collector.wake.set()
                self._print_ack_collector.command_accepted.set()
        if self._op_lock.acquire(blocking=False):
            try:
                self._reset_client()
            finally:
                self._op_lock.release()

    @contextlib.contextmanager
    def _op_scope(self) -> Iterator[None]:
        """Serialize one operation on ``_op_lock`` and tear down if closed."""
        with self._op_lock:
            try:
                yield
            finally:
                if self._close_event.is_set():
                    self._reset_client()
        # Close the micro-window where close() set _close_event and failed
        # acquire(blocking=False) right before _op_lock was released above.
        if self._close_event.is_set() and self._op_lock.acquire(blocking=False):
            try:
                self._reset_client()
            finally:
                self._op_lock.release()

    def _sleep_or_cancel(self, delay: float) -> bool:
        """Wait ``delay`` seconds unless closed; returns True when cancelled."""
        if self._close_event.is_set():
            return True
        if self._sleep is not None:
            self._sleep(delay)
            return self._close_event.is_set()
        return self._close_event.wait(delay)

    def _reset_client(self) -> None:
        client = self._client
        self._client = None
        self._live = False
        self._connect_failed = False
        self._connect_rc = None
        with self._state_lock:
            self._print_state = {}
            self._pending_mid = None
            self._non_command_mids.clear()
        if client is None:
            return
        _teardown_mqtt_client(client)

    def _bind_callbacks(self, client: Any) -> None:
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.on_publish = self._on_publish

    def _on_connect(
        self,
        client: Any,
        userdata: Any,
        flags: Any,
        rc: int,
        properties: Any = None,
    ) -> None:
        if rc == 0:
            try:
                client.subscribe(f"device/{self._printer.serial}/report")
            except Exception as exc:
                self._live = False
                logger.warning(f"MQTT session subscribe failed: {exc}")
            else:
                self._live = True
                self._connect_failed = False
                self._connect_rc = None
                self._issue_pending()
        else:
            self._live = False
            self._connect_failed = True
            self._connect_rc = rc
            logger.error(display_safe(format_mqtt_connect_error(rc)))
        self._connected_event.set()

    def _on_disconnect(
        self,
        client: Any,
        userdata: Any,
        rc: Any = None,
        properties: Any = None,
        *args: Any,
        **kwargs: Any,
    ) -> None:
        self._live = False

    def _on_message(self, client: Any, userdata: Any, msg: Any) -> None:
        data = decode_report(msg)
        if data is None:
            return
        info = data.get("info")
        if isinstance(info, dict) and info.get("command") == "get_version" and "module" in info:
            with self._state_lock:
                self._version_modules = info["module"]
                self._version_event.set()
        raw_print = data.get("print")
        if not isinstance(raw_print, dict):
            return
        print_data = normalize_report(raw_print)
        with self._state_lock:
            self._print_state.update(print_data)
            if self._fresh_state is not None:
                self._fresh_state.update(print_data)
                if status_is_complete(self._fresh_state):
                    self._fresh_event.set()
            complete = status_is_complete(self._print_state)
            if self._awaiting_status and (complete or not self._awaiting_require_complete):
                self._awaiting_status = False
                self._status_event.set()
            collector = self._print_ack_collector
        if collector is not None:
            try:
                collector.handle_print_report(raw_print, print_data)
            except Exception as exc:
                logger.warning(f"MQTT message handling error: {exc}")

    def _record_non_command_mid(self, info: Any) -> None:
        mid = getattr(info, "mid", None)
        if isinstance(mid, int) and not isinstance(mid, bool):
            with self._state_lock:
                if len(self._non_command_mids) > 64:
                    self._non_command_mids.clear()
                self._non_command_mids.add(mid)

    def _on_publish(
        self,
        client: Any,
        userdata: Any,
        mid: Any,
        reason_code: Any = None,
        properties: Any = None,
    ) -> None:
        with self._state_lock:
            if not (self._command_issued or self._publishing_command):
                return
            if isinstance(mid, int) and not isinstance(mid, bool):
                if mid in self._non_command_mids:
                    self._non_command_mids.discard(mid)
                    return
                if self._pending_mid is not None and mid != self._pending_mid:
                    return
            self._publish_ok = True
            self._publish_event.set()

    def _issue_pending(self) -> None:
        """Publish a queued command once. Called from the paho network thread or ``send_command``."""
        with self._state_lock:
            if (
                self._closed
                or not self._live
                or self._pending_payload is None
                or self._command_issued
                or self._publishing_command
                or self._publish_event.is_set()
                or self._client is None
            ):
                return
            self._publishing_command = True
            client = self._client
            payload = self._pending_payload
            topic = f"device/{self._printer.serial}/request"

        pub_exc: Exception | None = None
        info: Any = None
        try:
            info = client.publish(topic, payload, qos=1)
        except Exception as exc:
            pub_exc = exc

        with self._state_lock:
            self._publishing_command = False
            if pub_exc is not None:
                logger.debug(f"MQTT session publish failed: {pub_exc}")
                self._command_issued = False
                self._pending_mid = None
                self._publish_ok = False
                self._publish_event.set()
                return
            pub_rc = getattr(info, "rc", 0)
            if isinstance(pub_rc, int) and not isinstance(pub_rc, bool) and pub_rc != 0:
                logger.debug(f"MQTT session publish returned rc={pub_rc}")
                self._command_issued = False
                self._pending_mid = None
                self._publish_ok = False
                self._publish_event.set()
                return
            self._command_issued = True
            pub_mid = getattr(info, "mid", None)
            if isinstance(pub_mid, int) and not isinstance(pub_mid, bool):
                self._pending_mid = pub_mid

    def _publish_pushall(self) -> None:
        with self._state_lock:
            client = self._client
            if client is None:
                return
            push = json.dumps({"pushing": {"sequence_id": get_sequence_id(), "command": "pushall"}})
            info = client.publish(f"device/{self._printer.serial}/request", push)
            self._record_non_command_mid(info)

    def _snapshot(self) -> dict[str, Any]:
        with self._state_lock:
            return dict(self._print_state)

    def _ready_snapshot(self, require_complete: bool) -> dict[str, Any] | None:
        """Return merged state when it already satisfies the caller's contract."""
        snapshot = self._snapshot()
        if not snapshot:
            return None
        if require_complete and not status_is_complete(snapshot):
            return None
        return snapshot

    def _snapshot_or_arm(self, require_complete: bool) -> tuple[dict[str, Any] | None, threading.Event | None]:
        with self._state_lock:
            if self._closed or self._close_event.is_set():
                return None, None
            if self._print_state and (not require_complete or status_is_complete(self._print_state)):
                return dict(self._print_state), None
            self._awaiting_status = True
            self._awaiting_require_complete = require_complete
            self._status_event = threading.Event()
            return None, self._status_event

    def ensure_connected(self, timeout: float) -> bool:
        """Connect (or reconnect after a drop). Returns False on broker rc != 0."""
        if self._closed or self._close_event.is_set():
            return False
        if self._client is not None and self._live:
            return True
        self._reset_client()
        client = self._make_client()
        if hasattr(client, "user_data_set"):
            client.user_data_set({})
        closing = False
        with self._state_lock:
            if self._closed or self._close_event.is_set():
                closing = True
            else:
                self._connected_event = threading.Event()
                connected_event = self._connected_event
        if closing:
            _teardown_mqtt_client(client)
            return False
        self._bind_callbacks(client)
        self._client = client
        try:
            self._connect(client)
        except Exception:
            self._reset_client()
            raise
        try:
            client.loop_start()
        except Exception:
            pass
        # connect() may already have fired on_connect (tests); real paho fires
        # after loop_start. Wait so we never publish before the subscribe.
        if not connected_event.wait(timeout):
            return False
        if self._close_event.is_set():
            return False
        return self._live

    def get_status(
        self,
        timeout: float,
        retries: int = 2,
        *,
        require_complete: bool = True,
    ) -> dict[str, Any] | None:
        for attempt in range(retries + 1):
            if self._close_event.is_set():
                return None
            retry_delay: float | None = None
            with self._op_scope():
                if self._close_event.is_set():
                    return None
                try:
                    if not self.ensure_connected(timeout):
                        failed_broker = getattr(self, "_connect_failed", False)
                        self._reset_client()
                        if failed_broker or self._close_event.is_set():
                            return None
                        if attempt < retries:
                            logger.warning(f"MQTT connection timeout on attempt {attempt + 1}. Retrying...")
                            retry_delay = 2**attempt
                        else:
                            return None
                    else:
                        # Background reports may already have assembled a usable
                        # snapshot. Request a refresh, but do not block or raise
                        # if the printer stays silent on this pushall.
                        ready, event = self._snapshot_or_arm(require_complete)
                        if self._close_event.is_set():
                            return None
                        self._publish_pushall()
                        if ready is not None:
                            return ready
                        if event is not None and event.wait(timeout):
                            if self._close_event.is_set():
                                return None
                            ready = self._ready_snapshot(require_complete)
                            if ready is not None:
                                return ready
                        if self._close_event.is_set():
                            return None
                        if attempt < retries:
                            with self._state_lock:
                                saw_partial = bool(self._print_state)
                            if saw_partial:
                                logger.warning(
                                    f"Printer sent only partial status on attempt {attempt + 1}. "
                                    "Re-requesting full state..."
                                )
                            else:
                                logger.warning(f"MQTT status timeout on attempt {attempt + 1}. Retrying...")
                            retry_delay = 2**attempt
                except (OSError, ssl.SSLError) as exc:
                    self._reset_client()
                    tls_err = classify_tls_error(exc, transport="mqtt", during_connect=True)
                    if tls_err is not None:
                        raise tls_err from exc
                    if self._close_event.is_set():
                        return None
                    if attempt < retries:
                        logger.warning(f"MQTT status attempt {attempt + 1} failed: {exc}. Retrying...")
                        retry_delay = 2**attempt
                    else:
                        logger.error(f"MQTT status error: {exc}")
            if retry_delay is not None and (self._sleep_or_cancel(retry_delay) or self._close_event.is_set()):
                return None
        if self._close_event.is_set():
            return None
        partial = self._snapshot()
        if status_is_complete(partial):
            return partial
        if partial and require_complete:
            missing = [key for key in _REQUIRED_STATUS_KEYS if key not in partial]
            raise PrinterStatusIncomplete(
                "Printer returned only partial status updates, never a full snapshot "
                f"(missing {', '.join(missing)}). It may be busy mid-print; retry the command.",
                detail={"missing_keys": missing, "received_keys": sorted(partial)},
                next_command="plate status",
                failed_step="status",
            )
        return self._ready_snapshot(require_complete)

    def get_fresh_status(self, timeout: float) -> dict[str, Any] | None:
        """State the printer reported after this call, or None if it stays silent.

        ``get_status`` answers from the merged cache at once, which is right for
        a display but not for deciding whether a command is still safe to send.
        This waits until the reports received *since the call* cover every
        required key. One attempt: the caller must treat None as "unknown".
        """
        with self._op_scope():
            if self._close_event.is_set():
                return None
            try:
                if not self.ensure_connected(timeout):
                    self._reset_client()
                    return None
                with self._state_lock:
                    if self._closed:
                        return None
                    self._fresh_state = {}
                    self._fresh_event = threading.Event()
                    event = self._fresh_event
                self._publish_pushall()
                if not event.wait(timeout) or self._close_event.is_set():
                    return None
                return self._ready_snapshot(require_complete=True)
            except (OSError, ssl.SSLError) as exc:
                self._reset_client()
                tls_err = classify_tls_error(exc, transport="mqtt", during_connect=True)
                if tls_err is not None:
                    raise tls_err from exc
                raise
            finally:
                with self._state_lock:
                    self._fresh_state = None

    def send_command(self, payload: str, timeout: float, retries: int = 2) -> bool:
        """Publish ``payload`` once and wait for its PUBACK.

        Retries only cover attempts where nothing was published yet (no
        connection). Once the command has gone out, a missing acknowledgement
        raises ``CommandUnconfirmed`` instead of publishing it again: the
        printer may already have run it.
        """
        with self._op_scope():
            if self._close_event.is_set():
                return False
            with self._state_lock:
                self._pending_payload = payload
                self._pending_mid = None
                # Reset once per command, not per attempt: this is what stops a
                # retry (or a reconnect's on_connect) from re-issuing it.
                self._command_issued = False
            try:
                for attempt in range(retries + 1):
                    if self._close_event.is_set():
                        return False
                    try:
                        with self._state_lock:
                            if self._closed or self._close_event.is_set():
                                return False
                            self._publish_ok = False
                            self._publish_event = threading.Event()
                            publish_event = self._publish_event
                        if not self.ensure_connected(timeout):
                            failed_broker = getattr(self, "_connect_failed", False)
                            self._reset_client()
                            if failed_broker or self._close_event.is_set():
                                return False
                            if attempt < retries:
                                logger.warning(f"MQTT command connection timeout on attempt {attempt + 1}. Retrying...")
                                if self._sleep_or_cancel(2**attempt):
                                    return False
                                continue
                            return False
                        self._issue_pending()
                        if publish_event.wait(timeout):
                            if self._publish_ok:
                                return True
                            if self._close_event.is_set():
                                if self._command_issued:
                                    from bambu_cli.protocols.mqtt_cmd import _unconfirmed

                                    self._reset_client()
                                    raise _unconfirmed(timeout)
                                return False
                            if not self._command_issued:
                                self._reset_client()
                                if attempt < retries:
                                    logger.warning(f"MQTT command attempt {attempt + 1} failed. Retrying...")
                                    if self._sleep_or_cancel(2**attempt):
                                        return False
                                    continue
                                return False
                    except (OSError, ssl.SSLError) as exc:
                        self._reset_client()
                        tls_err = classify_tls_error(exc, transport="mqtt", during_connect=not self._command_issued)
                        if tls_err is not None:
                            raise tls_err from exc
                        if not self._command_issued:
                            if self._close_event.is_set():
                                return False
                            if attempt < retries:
                                logger.warning(f"MQTT command attempt {attempt + 1} failed: {exc}. Retrying...")
                                if self._sleep_or_cancel(2**attempt):
                                    return False
                                continue
                            logger.error(f"MQTT command error: {exc}")
                            return False
                    if self._command_issued:
                        # A PUBACK that landed just after the wait timed out still counts.
                        if self._publish_ok:
                            return True
                        from bambu_cli.protocols.mqtt_cmd import _unconfirmed

                        self._reset_client()
                        raise _unconfirmed(timeout)
                    if self._close_event.is_set():
                        return False
                    if attempt < retries:
                        logger.warning(f"MQTT command timeout on attempt {attempt + 1}. Retrying...")
                        if self._sleep_or_cancel(2**attempt):
                            return False
                return False
            finally:
                with self._state_lock:
                    self._pending_payload = None
                    self._pending_mid = None
                    self._command_issued = False

    def get_version(self, timeout: float, retries: int = 1) -> Any:
        request = json.dumps({"info": {"sequence_id": get_sequence_id(), "command": "get_version"}})
        with self._op_scope():
            for attempt in range(retries + 1):
                if self._close_event.is_set():
                    return None
                try:
                    with self._state_lock:
                        if self._closed or self._close_event.is_set():
                            return None
                        self._version_modules = None
                        self._version_event = threading.Event()
                        version_event = self._version_event
                    if not self.ensure_connected(timeout):
                        failed_broker = getattr(self, "_connect_failed", False)
                        self._reset_client()
                        if failed_broker or self._closed or self._close_event.is_set():
                            return None
                        if attempt < retries:
                            if self._sleep_or_cancel(2**attempt):
                                return None
                            continue
                        return None
                    with self._state_lock:
                        if self._client is not None:
                            info = self._client.publish(f"device/{self._printer.serial}/request", request)
                            self._record_non_command_mid(info)
                    if version_event.wait(timeout):
                        if self._close_event.is_set():
                            return None
                        with self._state_lock:
                            modules = self._version_modules
                        return modules
                    if self._close_event.is_set():
                        return None
                    if attempt < retries and self._sleep_or_cancel(2**attempt):
                        return None
                except (OSError, ssl.SSLError) as exc:
                    self._reset_client()
                    tls_err = classify_tls_error(exc, transport="mqtt", during_connect=True)
                    if tls_err is not None:
                        raise tls_err from exc
                    if self._close_event.is_set():
                        return None
                    if attempt < retries and self._sleep_or_cancel(2**attempt):
                        return None
            return None

    def send_print_command(self, payload: str, *, timeout: float) -> PrintCommandResult:
        """Publish ``payload`` with QoS 1 at most once on the held session and wait for ack.

        Reuses the live client or reconnects once via ``ensure_connected`` if the
        connection dropped before anything was published. Never retries after
        ``published`` becomes ``True``; if the wait times out or an error occurs
        after publishing, tears down the client via ``_reset_client()`` so paho's
        in-flight QoS-1 queue cannot resend ``project_file``.
        """
        from bambu_cli.protocols.mqtt_print import DEVELOPER_MODE_ACK_GRACE_S

        with self._op_scope():
            if self._close_event.is_set():
                return PrintCommandResult(accepted=False, published=False)
            collector = _PrintAckCollector()
            published = False
            try:
                if not self.ensure_connected(timeout):
                    failed_broker = getattr(self, "_connect_failed", False)
                    failed_rc = getattr(self, "_connect_rc", None)
                    self._reset_client()
                    return PrintCommandResult(
                        accepted=False,
                        published=False,
                        connect_failed=failed_broker,
                        connect_rc=failed_rc,
                    )
                client = self._client
                if client is None or not self._live:
                    self._reset_client()
                    return PrintCommandResult(accepted=False, published=False)

                with self._state_lock:
                    if self._closed or self._close_event.is_set():
                        return PrintCommandResult(accepted=False, published=False)
                    self._print_ack_collector = collector

                info = client.publish(
                    f"device/{self._printer.serial}/request",
                    payload,
                    qos=1,
                )
                self._record_non_command_mid(info)
                pub_rc = getattr(info, "rc", 0)
                if isinstance(pub_rc, int) and not isinstance(pub_rc, bool) and pub_rc != 0:
                    raise OSError(f"MQTT publish failed with rc={pub_rc}")
                published = True

                started = time.monotonic()
                accepted = collector.wake.wait(timeout)
                if (
                    accepted
                    and not self._close_event.is_set()
                    and collector.developer_off
                    and not collector.command_accepted.is_set()
                ):
                    remaining = max(0.0, timeout - (time.monotonic() - started))
                    collector.command_accepted.wait(min(DEVELOPER_MODE_ACK_GRACE_S, remaining))

                has_reply = bool(
                    collector.ack_ok
                    or collector.print_error
                    or collector.reject_reason is not None
                    or collector.unrecognized_result is not None
                    or collector.developer_off
                )
                if not has_reply:
                    interrupted = self._close_event.is_set()
                    self._reset_client()
                    return PrintCommandResult(
                        accepted=False,
                        published=True,
                        interrupted=interrupted,
                        developer_on=collector.developer_on,
                        developer_off=collector.developer_off,
                    )

                return PrintCommandResult(
                    accepted=True,
                    published=True,
                    reject_reason=collector.reject_reason,
                    print_error=collector.print_error,
                    unrecognized_result=collector.unrecognized_result,
                    developer_off=collector.developer_off,
                    developer_on=collector.developer_on,
                    ack_ok=collector.ack_ok,
                )
            except Exception as exc:
                self._reset_client()
                if not published:
                    if isinstance(exc, BambuError):
                        raise
                    tls_err = classify_tls_error(exc, transport="mqtt", during_connect=True)
                    if tls_err is not None:
                        raise tls_err from exc
                return PrintCommandResult(
                    accepted=False,
                    published=published,
                    developer_on=collector.developer_on,
                    developer_off=collector.developer_off,
                    error=exc,
                )
            finally:
                with self._state_lock:
                    self._print_ack_collector = None
