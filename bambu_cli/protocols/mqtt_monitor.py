"""MQTT live status monitor (human progress bar or NDJSON events)."""

from __future__ import annotations

import json
import ssl
import sys
import threading
import time

from bambu_cli.constants import EXIT_NETWORK_ERROR
from bambu_cli.errors import PrinterConnectionError
from bambu_cli.fault_catalog import (
    decode_report_alerts,
    format_alert_line,
    format_mqtt_connect_error,
)
from bambu_cli.logging_utils import logger
from bambu_cli.protocols.mqtt_cmd import (
    TERMINAL_GCODE_STATES,
    _client_factory,
    _connect,
    _sleep,
    _teardown_mqtt_client,
    decode_report,
)
from bambu_cli.report_compat import normalize_report
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import get_sequence_id


def _coerce_int(value, default=0):
    """Coerce an MQTT report field to int, returning default on bool or invalid values."""
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _status_event(p, event):
    """Build a compact, agent-friendly status event from a raw MQTT print payload."""
    from bambu_cli.contracts import PrinterAlert, StatusEvent

    alerts = decode_report_alerts(p)
    contract_alerts = [
        PrinterAlert(
            code=alert.code,
            source=alert.source,
            severity=alert.severity,
            summary=alert.summary,
            hint=alert.hint,
            known=alert.known,
        )
        for alert in alerts
    ] or None
    return StatusEvent(
        event=event,
        command="status",
        gcode_state=str(p.get("gcode_state") or "UNKNOWN"),
        mc_percent=_coerce_int(p.get("mc_percent", 0)),
        alerts=contract_alerts,
    ).to_payload(
        layer_num=_coerce_int(p.get("layer_num", 0)),
        total_layer_num=_coerce_int(p.get("total_layer_num", 0)),
        mc_remaining_time=_coerce_int(p.get("mc_remaining_time", 0)),
        nozzle_temper=p.get("nozzle_temper"),
        nozzle_target_temper=p.get("nozzle_target_temper"),
        bed_temper=p.get("bed_temper"),
        bed_target_temper=p.get("bed_target_temper"),
        gcode_file=p.get("gcode_file", ""),
    )


def monitor_status(args, printer):
    """Subscribe to the printer's report topic and stream updates until a terminal state.

    ``printer`` is injected by the caller — this module must not reach up to
    ``bambu_cli.printer`` for an ambient one (see scripts/check_layers.py).
    """
    from bambu_cli.argutils import namespace_get as _namespace_get
    from bambu_cli.utils import emit_json_line

    json_mode = bool(_namespace_get(args, "json", False))
    logger.info("📡 Starting status monitor loop. Press Ctrl+C to stop.")
    if printer.simulation_mode:
        _sleep_fn = _sleep(None)
        for state, pct, event in (("PREPARE", 0, "update"), ("RUNNING", 50, "update"), ("FINISH", 100, "terminal")):
            if json_mode:
                emit_json_line(_status_event({"gcode_state": state, "mc_percent": pct}, event))
            else:
                logger.info(f"🤖 [SIM] Simulated status: State={state}, Progress={pct}%")
            if event != "terminal":
                _sleep_fn(0.5)
        if not json_mode:
            logger.info("🏁 Reached terminal state: FINISH")
        return

    terminal_states = TERMINAL_GCODE_STATES
    received_terminal = threading.Event()
    show_progress_bar = not json_mode and sys.stdout.isatty()
    # The monitor keeps paho's auto-reconnect: it runs for the length of a
    # print, and its only publish is a QoS-0 pushall, which paho never resends.
    client = _client_factory(None)(printer, reconnect=True)
    userdata: dict = {}
    client.user_data_set(userdata)

    # Set once the broker accepted us (or a report arrived, which proves it).
    connected = threading.Event()
    refused_rc: list = [None]
    setup_error: list[str | None] = [None]

    def on_connect(client, userdata, flags, rc, properties=None):
        if rc == 0:
            was_connected = connected.is_set()
            connected.set()
            try:
                client.subscribe(f"device/{printer.serial}/report")
                push = json.dumps({"pushing": {"sequence_id": get_sequence_id(), "command": "pushall"}})
                info = client.publish(f"device/{printer.serial}/request", push)
            except Exception as exc:
                logger.warning(display_safe(f"MQTT monitor subscribe/publish failed: {exc}"))
                if not was_connected:
                    setup_error[0] = f"Could not start MQTT status monitor: {exc}"
                    received_terminal.set()
                return
            pub_rc = getattr(info, "rc", 0)
            if isinstance(pub_rc, int) and not isinstance(pub_rc, bool) and pub_rc != 0:
                logger.warning(f"MQTT monitor publish returned rc={pub_rc}")
                if not was_connected:
                    setup_error[0] = f"Could not start MQTT status monitor (publish rc={pub_rc})."
                    received_terminal.set()
        else:
            logger.error(display_safe(format_mqtt_connect_error(rc)))
            refused_rc[0] = rc
            received_terminal.set()

    last_state = [None]
    last_pct = [None]
    last_alerts: list[tuple[tuple[str, str], ...] | None] = [None]
    merged: dict = {}

    def on_message(client, userdata, msg):
        connected.set()
        try:
            data = decode_report(msg)
            if data is None:
                return
            if isinstance(data.get("print"), dict):
                merged.update(normalize_report(data["print"]))
                p = merged
                state = p.get("gcode_state", "UNKNOWN")
                pct = _coerce_int(p.get("mc_percent", 0))
                alerts = decode_report_alerts(p)
                alert_key = tuple((alert.source, alert.code) for alert in alerts)

                progress_changed = state != last_state[0] or pct != last_pct[0]
                alerts_changed = alert_key != last_alerts[0]

                if progress_changed or alerts_changed:
                    if progress_changed:
                        if "progress" not in userdata and not show_progress_bar:
                            userdata["progress"] = None
                        if "progress" not in userdata:
                            try:  # pragma: no cover -- rich TTY progress UI
                                from rich.console import Console
                                from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

                                progress = Progress(
                                    TextColumn("[bold blue]Print Status"),
                                    BarColumn(),
                                    "[progress.percentage]{task.percentage:>3.1f}%",
                                    "•",
                                    TextColumn("{task.description}"),
                                    "•",
                                    TimeElapsedColumn(),
                                    console=Console(stderr=True),
                                    transient=True,
                                )
                                progress.start()
                                userdata["progress"] = progress
                                userdata["task_id"] = progress.add_task(
                                    display_safe(f"State: {state}"), total=100, completed=pct
                                )
                            except ImportError:
                                userdata["progress"] = None

                        if userdata.get("progress"):
                            userdata["progress"].update(
                                userdata["task_id"], completed=pct, description=display_safe(f"State: {state}")
                            )
                        elif not json_mode:
                            logger.info(display_safe(f"⏳ Status: State={state}, Progress={pct}%"))

                    if json_mode:
                        emit_json_line(_status_event(p, "update"))
                    elif alerts_changed and alerts:
                        for alert in alerts:
                            logger.warning(display_safe(f"⚠️  Alert: {format_alert_line(alert)}"))

                    last_state[0] = state
                    last_pct[0] = pct
                    last_alerts[0] = alert_key

                if state in terminal_states:
                    if json_mode:
                        emit_json_line(_status_event(p, "terminal"))
                    else:
                        logger.info(display_safe(f"🏁 Reached terminal state: {state}"))
                    received_terminal.set()
        except Exception as e:
            logger.warning(f"MQTT message handling error: {e}")

    client.on_connect = on_connect
    client.on_message = on_message

    # A broker that never answers CONNACK used to leave this loop waiting forever.
    connect_timeout = float(getattr(printer, "mqtt_timeout", None) or 5.0)
    try:
        try:
            _connect(printer, client)
        except (OSError, ssl.SSLError) as exc:
            raise PrinterConnectionError(
                f"Could not connect to the printer to monitor it: {exc}",
                exit_code=EXIT_NETWORK_ERROR,
                failed_step="mqtt",
            ) from exc
        client.loop_start()
        deadline = time.monotonic() + connect_timeout
        while not received_terminal.is_set():
            received_terminal.wait(1.0 if connected.is_set() else 0.1)
            if not connected.is_set() and not received_terminal.is_set() and time.monotonic() > deadline:
                raise PrinterConnectionError(
                    f"The printer did not accept the MQTT connection within {connect_timeout:g}s.",
                    exit_code=EXIT_NETWORK_ERROR,
                    failed_step="mqtt",
                )
    except KeyboardInterrupt:
        logger.info("\n🛑 Monitor loop stopped by user.")
    finally:
        _teardown_mqtt_client(client)
        if userdata.get("progress"):
            try:
                userdata["progress"].stop()
            except Exception:
                pass
    if refused_rc[0] is not None:
        # Exit 0 with no events here used to be indistinguishable from success.
        raise PrinterConnectionError(
            display_safe(format_mqtt_connect_error(refused_rc[0])),
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
        )
    if setup_error[0] is not None:
        raise PrinterConnectionError(
            display_safe(setup_error[0]),
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
        )
