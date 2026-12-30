"""MQTT print-start: publish project_file and wait for ack / error."""

from __future__ import annotations

import secrets
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, NoReturn

from bambu_cli.argutils import build_next_command, format_plate_command
from bambu_cli.config import get_command_timeout, get_network_timeout
from bambu_cli.context import get_current
from bambu_cli.errors import BambuError, PrinterStatusIncomplete, abort
from bambu_cli.fault_catalog import decode_print_error, format_mqtt_connect_error
from bambu_cli.logging_utils import logger
from bambu_cli.protocols.mqtt_cmd import (
    READY_GCODE_STATES,
    _client_factory,
    _connect,
    _teardown_mqtt_client,
    decode_report,
)
from bambu_cli.protocols.print_ack import PrintAckCollector
from bambu_cli.report_compat import normalize_report
from bambu_cli.textsafe import display_safe

#: Shown when the printer's authorization control blocks the print start.
#: ``interactive`` reuses it when its pre-print status read says the same thing
#: before anything is uploaded.
_DEVELOPER_MODE_OFF_INSTRUCTIONS = (
    "Developer Mode is off. Bambu's authorization control blocks print starts "
    "from LAN tools until it is on: on the printer's screen, turn on LAN Only Mode in the network (WLAN) "
    "settings, then Developer Mode below it."
)
DEVELOPER_MODE_OFF_MESSAGE = f"The printer refused the print: {_DEVELOPER_MODE_OFF_INSTRUCTIONS}"
#: Same cause, worded for a check that runs before anything is sent.
DEVELOPER_MODE_OFF_BEFORE_SEND_MESSAGE = f"Not starting the print: {_DEVELOPER_MODE_OFF_INSTRUCTIONS}"
DEVELOPER_MODE_OFF_CAUSE = "developer_mode_off"
#: How long to keep waiting for the print-start ack after a report says
#: Developer Mode is off. A printer that accepted the command can send that
#: report a few milliseconds before its success ack; one that ignores unsigned
#: commands sends nothing more.
DEVELOPER_MODE_ACK_GRACE_S = 2.0
_DEVELOPER_MODE_TIMEOUT_HINT = (
    " If Developer Mode is off, the printer ignores print starts from LAN tools without answering: "
    "run plate status to check."
)


def _printer_error_hex(code: object) -> str | None:
    """Render a printer error code as the hex form Bambu documents (e.g. 0x0500C010)."""
    if isinstance(code, bool) or not isinstance(code, int):
        return None
    return f"0x{code & 0xFFFFFFFF:08X}"


def abort_developer_mode_off(basename=None, *, before_send=False):
    """Fail a print start because Developer Mode is off (exit 4, ``detail.cause``).

    ``before_send=True`` is for a check that ran before anything was sent, so the
    message does not claim the printer refused anything.
    """
    from bambu_cli.constants import EXIT_PRINTER_ERROR
    from bambu_cli.utils import record_error_detail

    message = DEVELOPER_MODE_OFF_BEFORE_SEND_MESSAGE if before_send else DEVELOPER_MODE_OFF_MESSAGE
    logger.error(message)
    fields: dict = {"printed": False}
    if basename:
        fields["file"] = basename
    detail = {"cause": DEVELOPER_MODE_OFF_CAUSE}
    record_error_detail("print", EXIT_PRINTER_ERROR, message, failed_step="print", detail=dict(detail), **fields)
    # The exception carries everything: the CLI builds the --json envelope and
    # the job summary from the raised error, not from the recorded detail.
    abort(
        message,
        exit_code=EXIT_PRINTER_ERROR,
        failed_step="print",
        detail=detail,
        extra=fields,
        logged=True,
    )


def _abort_unconfirmed(basename, detail, exit_code, *, developer_mode_hint=False):
    """The print command went out but its acknowledgement never came.

    The printer may well be printing, so the outcome is unknown, not "not
    printed": an agent reading ``printed: false`` would retry and start a second
    print. Report ``printed: null`` with ``sent: true`` and point at status.
    """
    from bambu_cli.constants import EXIT_TIMEOUT
    from bambu_cli.errors import CommandUnconfirmed
    from bambu_cli.utils import record_error_detail

    next_command = build_next_command(["status", "--json"], ctx=get_current())
    status_cmd = format_plate_command(next_command, include_json=False)
    message = (
        f"The print command for {basename} was sent, but the printer did not acknowledge it {detail}. "
        f"It may already be printing; check `{status_cmd}` before printing again."
    )
    if developer_mode_hint:
        message += _DEVELOPER_MODE_TIMEOUT_HINT
    logger.error(message)
    fields = {"file": basename, "printed": None, "sent": True, "acknowledged": False}
    record_error_detail("print", exit_code, message, failed_step="print", next_command=next_command, **fields)
    # The exception carries the fields too: the CLI builds the --json envelope
    # and the job summary from the raised error, not from the recorded detail.
    if exit_code == EXIT_TIMEOUT:
        raise CommandUnconfirmed(
            message,
            exit_code=exit_code,
            failed_step="print",
            next_command=next_command,
            extra=fields,
            logged=True,
        )
    abort(message, exit_code=exit_code, failed_step="print", next_command=next_command, extra=fields, logged=True)


def _abort_print_error(
    basename: str,
    message: str,
    exit_code: int,
    *,
    failed_step: str = "print",
    log_message: str | None = None,
    already_logged: bool = False,
    **extra: Any,
) -> NoReturn:
    """Log a print failure once, record legacy detail, and raise a structured error."""
    from bambu_cli.utils import record_error_detail

    if not already_logged:
        logger.error(log_message if log_message is not None else message)
    fields: dict[str, Any] = {"file": basename, "printed": False, **extra}
    record_error_detail("print", exit_code, message, failed_step=failed_step, **fields)
    # The exception carries everything: the CLI builds the --json envelope and
    # the job summary from the raised error, not from the recorded detail.
    abort(
        message,
        exit_code=exit_code,
        failed_step=failed_step,
        extra=fields,
        logged=True,
    )


#: ``detail.cause`` when a start is refused because the printer is not ready.
PRINTER_BUSY_CAUSE = "printer_busy"
PRINTER_STATE_UNKNOWN_CAUSE = "printer_state_unknown"


def _read_fresh_status(printer, attempts: int = 2) -> tuple[dict | None, str | None]:
    """A complete status reported after this call, or ``(None, why)``."""
    why = None
    for _ in range(attempts):
        try:
            data = printer.status(retries=0, fresh=True)
        except PrinterStatusIncomplete as exc:
            why = str(exc)
            continue
        if isinstance(data, dict) and data:
            return data, None
    return None, why


def ensure_ready_to_print(printer, basename: str) -> dict[str, Any]:
    """Refuse a print start unless the printer says, now, that it is not working.

    What the firmware does with a ``project_file`` that arrives mid-print is not
    documented, so platecli never finds out: an unreadable, incomplete or unknown
    state counts as busy. Returns the status it read.
    """
    from bambu_cli.constants import EXIT_NETWORK_ERROR, EXIT_PRINTER_ERROR

    data, why = _read_fresh_status(printer)
    next_command = build_next_command(["status", "--json"], ctx=get_current())
    fields: dict[str, Any] = {"file": basename, "printed": False, "sent": False}
    if data is None:
        abort(
            f"Not starting {basename}: could not read the printer's current state, so it may be busy. "
            "Nothing was sent." + (f" ({display_safe(why)})" if why else ""),
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="print",
            detail={"cause": PRINTER_STATE_UNKNOWN_CAUSE},
            next_command=next_command,
            extra=fields,
        )
    state = str(data.get("gcode_state") or "").strip().upper()
    if state in READY_GCODE_STATES:
        return data
    current = str(data.get("gcode_file") or data.get("subtask_name") or "").strip()
    working_on = f" ({current})" if current else ""
    abort(
        display_safe(
            f"Not starting {basename}: the printer is busy, its state is {state or 'unknown'}{working_on}. "
            "Nothing was sent. Wait for it to finish, or stop it first."
        ),
        exit_code=EXIT_PRINTER_ERROR,
        failed_step="print",
        detail={"cause": PRINTER_BUSY_CAUSE, "gcode_state": state or None, "current_file": current or None},
        next_command=next_command,
        extra=fields,
    )


def execute_print_command(
    printer,
    payload,
    basename,
    dry_run=False,
    *,
    command_timeout=None,
    network_timeout: float | None = None,
    client_factory=None,
    baseline_error: Any = None,
):
    """Send the print payload via MQTT and monitor for errors.

    ``baseline_error`` is the ``print_error`` the printer reported before the
    start (see ``ensure_ready_to_print``), so a leftover fault is not taken for
    this print's outcome.

    ``command_timeout``, ``network_timeout``, and ``client_factory`` are
    injectable; defaults are get_command_timeout() / get_network_timeout() /
    create_mqtt_client.
    """
    from bambu_cli.constants import (
        BAMBU_ERROR_FILE_NOT_FOUND,
        EXIT_FILE_ERROR,
        EXIT_NETWORK_ERROR,
        EXIT_PRINTER_ERROR,
        EXIT_TIMEOUT,
    )

    _factory = _client_factory(client_factory)

    if dry_run:
        net_timeout = get_network_timeout() if network_timeout is None else network_timeout
        logger.info(f"🔍 Dry Run: Checking if {basename} exists on printer...")

        def _check_ftp_file():
            try:
                with printer.get_ftp_client(timeout=net_timeout) as ftp:
                    model_dir = printer.storage_layout(ftp=ftp)
                    return model_dir, ftp.nlst(model_dir), None
            except Exception as exc:
                return None, None, exc

        def _check_mqtt_status():
            try:
                return printer.status(timeout=net_timeout, require_complete=False), None
            except Exception as exc:
                return None, exc

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                ftp_future = pool.submit(_check_ftp_file)
                mqtt_future = pool.submit(_check_mqtt_status)
                model_dir, files, ftp_err = ftp_future.result()
                mqtt_status, mqtt_err = mqtt_future.result()

            if ftp_err is not None:
                raise ftp_err
            if files is not None and (basename in files or f"{model_dir}{basename}" in files):
                logger.info(f"   ✅ File {basename} found on printer.")
            else:
                _abort_print_error(
                    basename,
                    f"File {basename} was not found on printer. Upload it first.",
                    EXIT_FILE_ERROR,
                    failed_step="dry_run",
                    log_message=f"   ❌ File {basename} NOT found on printer. Upload it first.",
                )
            logger.info("   ✅ Printer reachable via MQTT (status check)...")
            if mqtt_err is not None:
                raise mqtt_err
            if mqtt_status:
                logger.info("   ✅ MQTT connection verified.")
            else:
                message = "MQTT connection failed."
                _abort_print_error(
                    basename,
                    message,
                    EXIT_NETWORK_ERROR,
                    failed_step="dry_run",
                    log_message=f"   ❌ {message}",
                )
            return
        except BambuError:
            raise
        except Exception as e:
            _abort_print_error(
                basename,
                f"Dry run failed: {e}",
                EXIT_NETWORK_ERROR,
                failed_step="dry_run",
            )

    if printer.simulation_mode:
        from bambu_cli.protocols.ftps import _SIM_FTP_FILES

        if basename not in _SIM_FTP_FILES:
            _abort_print_error(
                basename,
                f"File {basename} not found on simulated printer. Upload it first.",
                EXIT_FILE_ERROR,
            )
        logger.info(f"🤖 [SIM] Print started: {basename}")
        return

    base_timeout = command_timeout if command_timeout is not None else get_command_timeout()
    print_ack_timeout = base_timeout + 5

    connect_rc: list[Any] = [None]
    publish_error: list[Exception | None] = [None]
    session = getattr(printer, "_mqtt_session", None)
    if session is not None and client_factory is None:
        result = session.send_print_command(payload, timeout=print_ack_timeout, baseline_error=baseline_error)
        if result.error is not None:
            if result.published:
                _abort_unconfirmed(basename, f"({result.error})", EXIT_NETWORK_ERROR)
            _abort_print_error(basename, f"Error: {result.error}", EXIT_NETWORK_ERROR)
        if result.connect_failed:
            _abort_print_error(
                basename,
                display_safe(
                    f"Failed to connect to printer to start print for {basename}: "
                    f"{format_mqtt_connect_error(result.connect_rc)}"
                ),
                EXIT_NETWORK_ERROR,
            )
        if not result.accepted:
            if result.published:
                detail = (
                    "because the wait for its answer was interrupted"
                    if result.interrupted
                    else f"within {print_ack_timeout:g}s"
                )
                _abort_unconfirmed(
                    basename,
                    detail,
                    EXIT_TIMEOUT,
                    developer_mode_hint=(not result.developer_on) and (not result.interrupted),
                )
            _abort_print_error(
                basename,
                f"Timed out waiting for printer to acknowledge print start for {basename}",
                EXIT_TIMEOUT,
            )
        print_error = [result.print_error]
        reject_reason: list[str | None] = [result.reject_reason]
        unrecognized_result: list[str | None] = [getattr(result, "unrecognized_result", None)]
        connect_failed = [False]
        published = [result.published]
        developer_off = [result.developer_off]
        developer_on: list[Any] = [getattr(result, "developer_on", None)]
        ack_ok = [result.ack_ok]
    else:
        # Unique per-run client ID (<= 23 bytes per MQTT 3.1.1) so concurrent runs
        # do not kick each other off the printer's broker.
        client = _factory(printer, f"bambu_print-{secrets.token_hex(5)}")

        # Shared with the held-session path, so both read the reports the same way.
        # command_accepted: the printer answered (ack, reject, error) or the
        # connection failed. wake: that, or a report that says Developer Mode is off.
        collector = PrintAckCollector(payload, baseline_error=baseline_error)
        connect_failed = [False]
        # Set before the publish call: an interrupt inside it leaves the outcome unknown.
        publishing = [False]
        published = [False]

        def _give_up():
            collector.command_accepted.set()
            collector.wake.set()

        def on_connect(client, userdata, flags, rc, properties=None):
            if rc == 0:
                try:
                    client.subscribe(f"device/{printer.serial}/report")
                    if not published[0]:
                        publishing[0] = True
                        info = client.publish(f"device/{printer.serial}/request", payload, qos=1)
                        pub_rc = getattr(info, "rc", 0)
                        if isinstance(pub_rc, int) and not isinstance(pub_rc, bool) and pub_rc != 0:
                            logger.debug(f"MQTT publish returned rc={pub_rc}")
                            publish_error[0] = OSError(f"MQTT publish failed with rc={pub_rc}")
                            _give_up()
                            return
                        published[0] = True
                except Exception as exc:
                    logger.debug(f"MQTT print setup/publish error: {exc}")
                    publish_error[0] = exc
                    _give_up()
            else:
                connect_rc[0] = rc
                logger.error(display_safe(format_mqtt_connect_error(rc)))
                connect_failed[0] = True
                _give_up()

        def on_message(client, userdata, msg):
            try:
                data = decode_report(msg)
                if data is not None and isinstance(data.get("print"), dict):
                    collector.handle_print_report(data["print"], normalize_report(data["print"]))
            except Exception as e:
                logger.warning(f"MQTT message handling error: {e}")

        client.on_connect = on_connect
        client.on_message = on_message

        try:
            _connect(printer, client)
            client.loop_start()
            started = time.monotonic()
            accepted = collector.wake.wait(print_ack_timeout)
            if accepted and collector.developer_off and not collector.command_accepted.is_set():
                remaining = max(0.0, print_ack_timeout - (time.monotonic() - started))
                collector.command_accepted.wait(min(DEVELOPER_MODE_ACK_GRACE_S, remaining))
        except BambuError:
            raise
        except KeyboardInterrupt:
            if not publishing[0]:
                raise
            if not collector.command_accepted.is_set():
                # "Cancelled" would be untrue: the start is already on its way.
                _abort_unconfirmed(basename, "because the wait for its answer was interrupted", EXIT_TIMEOUT)
        except Exception as e:
            if published[0]:
                _abort_unconfirmed(basename, f"({e})", EXIT_NETWORK_ERROR)
            _abort_print_error(basename, f"Error: {e}", EXIT_NETWORK_ERROR)
        finally:
            _teardown_mqtt_client(client)
        # Read after teardown, so an answer that raced the timeout still counts.
        print_error = [collector.print_error]
        reject_reason = [collector.reject_reason]
        unrecognized_result = [collector.unrecognized_result]
        developer_off = [collector.developer_off]
        developer_on = [collector.developer_on]
        ack_ok = [collector.ack_ok]

    if connect_failed[0]:
        _abort_print_error(
            basename,
            display_safe(
                f"Failed to connect to printer to start print for {basename}: "
                f"{format_mqtt_connect_error(connect_rc[0])}"
            ),
            EXIT_NETWORK_ERROR,
        )

    if publish_error[0] is not None and not (
        ack_ok[0] or print_error[0] or reject_reason[0] or unrecognized_result[0] is not None
    ):
        if published[0]:
            _abort_unconfirmed(basename, f"({publish_error[0]})", EXIT_NETWORK_ERROR)
        _abort_print_error(basename, f"Error: {publish_error[0]}", EXIT_NETWORK_ERROR)

    if reject_reason[0] and "verify failed" in reject_reason[0].lower():
        # "mqtt message verify failed": the printer wants signed commands.
        abort_developer_mode_off(basename)

    if reject_reason[0]:
        _abort_print_error(
            basename,
            f"Printer rejected print of {basename}: {display_safe(reject_reason[0])}",
            EXIT_PRINTER_ERROR,
        )

    if print_error[0]:
        raw_code = print_error[0]
        error_hex = _printer_error_hex(raw_code)
        fault = decode_print_error(raw_code)
        if fault is not None and fault.known:
            log_msg = f"Print failed with error code {raw_code}"
            if error_hex:
                log_msg += f" (hex {error_hex})"
            log_msg += f": {fault.summary}"
            logger.error(display_safe(log_msg))
            detail_msg = f"{fault.summary}. {fault.hint}"
            logger.info(display_safe(f"   {detail_msg}"))
            exit_code = EXIT_FILE_ERROR if raw_code == BAMBU_ERROR_FILE_NOT_FOUND else EXIT_PRINTER_ERROR
            _abort_print_error(
                basename,
                display_safe(detail_msg),
                exit_code,
                already_logged=True,
                printer_error_code=raw_code,
                printer_error_code_hex=error_hex,
            )
        message = f"Print failed with error code {raw_code}"
        if error_hex:
            message += f" (hex {error_hex})"
        logger.error(display_safe(message))
        _abort_print_error(
            basename,
            display_safe(message),
            EXIT_PRINTER_ERROR,
            already_logged=True,
            printer_error_code=raw_code,
            printer_error_code_hex=error_hex,
        )

    if developer_off[0] and not ack_ok[0]:
        # The report said Developer Mode is off and nothing else answered it.
        abort_developer_mode_off(basename)

    if unrecognized_result[0] is not None and not ack_ok[0]:
        _abort_unconfirmed(
            basename,
            f"with unrecognized result {display_safe(unrecognized_result[0])}",
            EXIT_PRINTER_ERROR,
            developer_mode_hint=not developer_on[0],
        )

    if not ack_ok[0]:
        if published[0]:
            _abort_unconfirmed(
                basename,
                f"within {print_ack_timeout:g}s",
                EXIT_TIMEOUT,
                developer_mode_hint=not developer_on[0],
            )
        _abort_print_error(
            basename,
            f"Timed out waiting for printer to acknowledge print start for {basename}",
            EXIT_TIMEOUT,
        )

    logger.info(f"🖨️  Print started: {basename}")
