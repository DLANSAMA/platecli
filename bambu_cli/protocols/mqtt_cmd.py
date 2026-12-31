"""MQTT command and status request/response."""

from __future__ import annotations

import json
import ssl
import threading
from collections.abc import Iterable

from bambu_cli.argutils import build_next_command, format_plate_command
from bambu_cli.context import get_current
from bambu_cli.errors import PrinterStatusIncomplete
from bambu_cli.fault_catalog import format_mqtt_connect_error
from bambu_cli.logging_utils import logger
from bambu_cli.report_compat import normalize_report
from bambu_cli.textsafe import display_safe
from bambu_cli.tlspin import classify_tls_error
from bambu_cli.utils import get_sequence_id

_REQUIRED_STATUS_KEYS = ("gcode_state", "mc_percent", "bed_temper", "nozzle_temper")
TERMINAL_GCODE_STATES = frozenset({"FINISH", "FAILED", "STOP", "IDLE"})

#: States in which a new print may be started. Anything else, including a state
#: this version does not know, means "busy".
READY_GCODE_STATES = TERMINAL_GCODE_STATES


def decode_report(msg):
    """Parse an MQTT payload into a dict, or None for anything else.

    Runs on paho's network thread, where an escaping exception kills the loop
    for good (a held session then never recovers). Besides malformed JSON this
    covers what a spoofed or broken report can make ``json.loads`` raise: a
    RecursionError for deeply nested arrays and a ValueError for an integer
    past the digit limit. Non-object JSON (``5``, ``[1]``) is not a report.
    """
    try:
        data = json.loads(msg.payload.decode("utf-8"))
    except (ValueError, RecursionError, AttributeError, TypeError) as exc:
        logger.debug(f"MQTT decode error: {type(exc).__name__}")
        return None
    if not isinstance(data, dict):
        return None
    if _nested_deeper_than(data, _MAX_REPORT_DEPTH):
        # json.loads accepts a few thousand levels; the recursive walks that
        # redact and emit JSON do not. Real reports are about six deep.
        logger.debug("MQTT report dropped: nested too deeply")
        return None
    return data


_MAX_REPORT_DEPTH = 32


def _nested_deeper_than(value, limit):
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict):
            children: Iterable[object] = item.values()
        elif isinstance(item, list):
            children = item
        else:
            continue
        if depth > limit:
            return True
        stack.extend((child, depth + 1) for child in children)
    return False


def _client_factory(client_factory):
    if client_factory is not None:
        return client_factory
    from bambu_cli.protocols import mqtt as mqtt_mod

    return mqtt_mod.create_mqtt_client


def _connect(printer, client):
    from bambu_cli.protocols import mqtt as mqtt_mod

    return mqtt_mod._mqtt_connect(printer, client)


def _sleep(sleep):
    if sleep is not None:
        return sleep
    from bambu_cli.protocols import mqtt as mqtt_mod

    return mqtt_mod.time.sleep


def _teardown_mqtt_client(client):
    """Drop the connection, then stop the paho loop. Safe if connect/loop never started.

    The order matters. ``loop_stop()`` joins paho's network thread, and that thread
    only exits once its send queue and its list of unacknowledged QoS 1 publishes are
    empty, or the connection is gone. Stopping the loop first therefore blocks forever
    when the printer applied a command but never acknowledged it: the caller's own wait
    expires, teardown hangs, and nothing is printed or returned, although the printer
    has already acted. ``disconnect()`` first ends the connection, so the thread exits.
    """
    try:
        client.disconnect()
    except Exception:
        pass
    try:
        client.loop_stop()
    except Exception:
        pass


def send_command(
    printer,
    payload,
    timeout=None,
    retries=2,
    *,
    client_factory=None,
    sleep=None,
):
    """Send a command to the printer with retries.

    ``client_factory`` and ``sleep`` default to create_mqtt_client / time.sleep;
    tests inject fakes instead of patching module globals.
    """
    _factory = _client_factory(client_factory)
    _sleep_fn = _sleep(sleep)
    if timeout is None:
        timeout = printer.mqtt_timeout

    if printer.simulation_mode:
        logger.info(f"🤖 [SIM] Sending command: {payload}")
        return True

    session = getattr(printer, "_mqtt_session", None)
    if session is not None:
        return session.send_command(payload, timeout, retries)

    # Shared by every attempt: once the payload has been handed to a client it
    # may already have reached the printer, so no later attempt publishes it
    # again. Retrying is only safe while nothing has gone out yet.
    published = [False]
    for attempt in range(retries + 1):
        client = _factory(printer)
        client.user_data_set({})
        publish_done = threading.Event()
        success = [False]
        publish_failed = [False]
        publish_error: list[Exception | None] = [None]

        def on_connect(
            client,
            userdata,
            flags,
            rc,
            properties=None,
            published=published,
            publish_done=publish_done,
            publish_failed=publish_failed,
            publish_error=publish_error,
        ):
            if rc == 0:
                if not published[0]:
                    try:
                        info = client.publish(f"device/{printer.serial}/request", payload, qos=1)
                    except Exception as exc:
                        logger.debug(f"MQTT publish failed: {exc}")
                        publish_error[0] = exc
                        publish_failed[0] = True
                        publish_done.set()
                        return
                    pub_rc = getattr(info, "rc", 0)
                    if isinstance(pub_rc, int) and not isinstance(pub_rc, bool) and pub_rc != 0:
                        logger.debug(f"MQTT publish returned rc={pub_rc}")
                        publish_error[0] = OSError(f"MQTT publish failed with rc={pub_rc}")
                        publish_failed[0] = True
                        publish_done.set()
                        return
                    published[0] = True
            else:
                logger.error(display_safe(format_mqtt_connect_error(rc)))
                publish_done.set()

        def on_publish(
            client, userdata, mid, reason_code=None, properties=None, success=success, publish_done=publish_done
        ):
            success[0] = True
            publish_done.set()

        client.on_connect = on_connect
        client.on_publish = on_publish

        acked = False
        error: Exception | None = None
        try:
            _connect(printer, client)
            client.loop_start()
            acked = publish_done.wait(timeout)
        except KeyboardInterrupt:
            # Nothing may be re-sent, and "cancelled" would be untrue: the
            # command has already been handed to the connection.
            if published[0]:
                raise _unconfirmed(timeout, interrupted=True) from None
            raise
        except (OSError, ssl.SSLError) as e:
            tls_err = classify_tls_error(e, transport="mqtt", during_connect=not published[0])
            if tls_err is not None:
                raise tls_err from e
            error = e
        finally:
            # Decide only after the network thread is stopped, so a publish
            # racing the timeout is still seen below.
            _teardown_mqtt_client(client)
        # Re-check after teardown: a PUBACK (or a refusal) that landed while the
        # loop was being stopped still counts; the expired wait() result alone
        # reported an acknowledged command as unacknowledged.
        if not publish_failed[0] and (acked or publish_done.is_set()):
            return success[0]
        if published[0]:
            raise _unconfirmed(timeout)
        if error is None:
            error = publish_error[0]
        if attempt < retries:
            if error is not None:
                logger.warning(f"MQTT command attempt {attempt + 1} failed: {error}. Retrying...")
            else:
                logger.warning(f"MQTT command timeout on attempt {attempt + 1}. Retrying...")
            _sleep_fn(2**attempt)
        elif error is not None:
            logger.error(f"MQTT command error: {error}")

    return False


def _unconfirmed(timeout, *, interrupted=False):
    """The error for a command that went out without an acknowledgement."""
    from bambu_cli.errors import CommandUnconfirmed

    next_command = build_next_command(["status", "--json"], ctx=get_current())
    status_cmd = format_plate_command(next_command, include_json=False)
    why = (
        "but you interrupted the wait for the printer's answer"
        if interrupted
        else f"but the printer did not acknowledge it within {timeout:g}s"
    )
    error = CommandUnconfirmed(
        f"The command was sent, {why}. It may already have run; check `{status_cmd}` before sending it again.",
        extra={"sent": True, "acknowledged": False},
        next_command=next_command,
    )
    error.interrupted = interrupted
    return error


def status_is_complete(data):
    """True when ``data`` is a full snapshot rather than an incremental delta."""
    return isinstance(data, dict) and all(key in data for key in _REQUIRED_STATUS_KEYS)


def get_status(printer, timeout=None, retries=2, *, require_complete=True, fresh=False):
    """Get printer status via MQTT with retries.

    Report-topic messages are merged into one accumulated state (later values
    win) and we keep waiting — re-issuing ``pushall`` on each retry — until every
    key in ``_REQUIRED_STATUS_KEYS`` is present, so callers never receive a
    delta dressed up as a snapshot.

    ``require_complete=False`` returns the first payload that arrives, for
    callers using the reply only as a liveness probe (print ``--dry-run``, and
    ``doctor`` when a full snapshot never arrives). With the default, a connection that yields nothing but
    deltas raises ``PrinterStatusIncomplete`` rather than returning a partial;
    a connection that yields nothing at all still returns ``None``.

    A held session normally answers from its merged cache. ``fresh=True`` makes
    it wait, once, for a complete state reported after this call (``None`` if
    none arrives). Without a held session every call is already fresh.
    """
    if timeout is None:
        timeout = printer.mqtt_timeout

    if printer.simulation_mode:
        logger.info("🤖 [SIM] Fetching simulated printer status...")
        return {
            "gcode_state": "IDLE",
            "mc_percent": 0,
            "hw_ver": "P1P-SIM",
            "sw_ver": "01.XX.XX.XX",
            "bed_temper": 25,
            "bed_target_temper": 0,
            "nozzle_temper": 25,
            "nozzle_target_temper": 0,
            "cooling_fan_speed": 0,
            "wifi_signal": "-42dBm",
            "ams": {
                "tray_now": "0",
                "ams": [
                    {
                        "id": "0",
                        "humidity": "5",
                        "temp": "26.0",
                        "tray": [
                            {"id": "0", "tray_type": "PLA", "tray_color": "F2F2F2FF", "remain": 90},
                            {"id": "1", "tray_type": "PETG", "tray_color": "0A0AC8FF", "remain": 60},
                            {"id": "2"},
                            {"id": "3", "tray_type": "TPU", "tray_color": "000000FF", "remain": 45},
                        ],
                    }
                ],
            },
        }

    session = getattr(printer, "_mqtt_session", None)
    if session is not None:
        if fresh:
            return session.get_fresh_status(timeout)
        return session.get_status(timeout, retries, require_complete=require_complete)

    merged: dict = {}
    merged_lock = threading.Lock()
    _factory = _client_factory(None)
    _sleep_fn = _sleep(None)

    for attempt in range(retries + 1):
        status_received = threading.Event()
        connect_failed = [False]
        client = _factory(printer)
        client.user_data_set({})

        def on_connect(
            client,
            userdata,
            flags,
            rc,
            properties=None,
            connect_failed=connect_failed,
            status_received=status_received,
        ):
            if rc == 0:
                try:
                    client.subscribe(f"device/{printer.serial}/report")
                    push = json.dumps({"pushing": {"sequence_id": get_sequence_id(), "command": "pushall"}})
                    client.publish(f"device/{printer.serial}/request", push)
                except Exception as exc:
                    logger.debug(f"MQTT status setup error: {exc}")
            else:
                logger.error(display_safe(format_mqtt_connect_error(rc)))
                connect_failed[0] = True
                status_received.set()

        def on_message(client, userdata, msg, status_received=status_received):
            data = decode_report(msg)
            if data is None or not isinstance(data.get("print"), dict):
                return
            report = normalize_report(data["print"])
            if not report:
                return
            with merged_lock:
                merged.update(report)
                complete = status_is_complete(merged)
                has_data = bool(merged)
            if complete or (not require_complete and has_data):
                status_received.set()

        client.on_connect = on_connect
        client.on_message = on_message

        error: Exception | None = None
        try:
            _connect(printer, client)
            client.loop_start()
            status_received.wait(timeout)
        except (OSError, ssl.SSLError) as e:
            tls_err = classify_tls_error(e, transport="mqtt", during_connect=True)
            if tls_err is not None:
                raise tls_err from e
            error = e
        finally:
            _teardown_mqtt_client(client)

        if connect_failed[0]:
            return None
        with merged_lock:
            snapshot = dict(merged)
        if snapshot and (not require_complete or status_is_complete(snapshot)):
            return snapshot
        if attempt < retries:
            if error is not None:
                logger.warning(f"MQTT status attempt {attempt + 1} failed: {error}. Retrying...")
            elif snapshot:
                logger.warning(
                    f"Printer sent only partial status on attempt {attempt + 1}. Re-requesting full state..."
                )
            else:
                logger.warning(f"MQTT status timeout on attempt {attempt + 1}. Retrying...")
            _sleep_fn(2**attempt)
        elif error is not None:
            logger.error(f"MQTT status error: {error}")

    with merged_lock:
        partial = dict(merged)
    if partial and require_complete and not status_is_complete(partial):
        missing = [key for key in _REQUIRED_STATUS_KEYS if key not in partial]
        raise PrinterStatusIncomplete(
            "Printer returned only partial status updates, never a full snapshot "
            f"(missing {', '.join(missing)}). It may be busy mid-print; retry the command.",
            detail={"missing_keys": missing, "received_keys": sorted(partial)},
            next_command=["status", "--json"],
        )
    return None


def get_version(printer, timeout=5, retries=1):
    """Fetch printer module versions via the MQTT get_version command."""
    if printer.simulation_mode:
        return [{"name": "ota", "sw_ver": "01.00.00.00", "hw_ver": "P1P-SIM"}]

    session = getattr(printer, "_mqtt_session", None)
    if session is not None:
        return session.get_version(timeout, retries)

    _factory = _client_factory(None)
    _sleep_fn = _sleep(None)

    for attempt in range(retries + 1):
        result = {"modules": None}
        received = threading.Event()
        client = _factory(printer)
        client.user_data_set({})

        def on_connect(client, userdata, flags, rc, properties=None, received=received):
            if rc == 0:
                try:
                    client.subscribe(f"device/{printer.serial}/report")
                    client.publish(
                        f"device/{printer.serial}/request",
                        json.dumps({"info": {"sequence_id": get_sequence_id(), "command": "get_version"}}),
                    )
                except Exception as exc:
                    logger.debug(f"MQTT get_version setup error: {exc}")
            else:
                logger.error(display_safe(format_mqtt_connect_error(rc)))
                received.set()

        def on_message(client, userdata, msg, result=result, received=received):
            data = decode_report(msg)
            if data is None:
                return
            info = data.get("info")
            if isinstance(info, dict) and info.get("command") == "get_version" and "module" in info:
                result["modules"] = info["module"]
                received.set()

        client.on_connect = on_connect
        client.on_message = on_message

        got_reply = False
        try:
            _connect(printer, client)
            client.loop_start()
            got_reply = received.wait(timeout)
        except (OSError, ssl.SSLError) as e:
            tls_err = classify_tls_error(e, transport="mqtt", during_connect=True)
            if tls_err is not None:
                raise tls_err from e
        finally:
            _teardown_mqtt_client(client)

        if got_reply or received.is_set():
            return result["modules"]
        if attempt < retries:
            _sleep_fn(2**attempt)

    return None
