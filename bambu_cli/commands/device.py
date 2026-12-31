"""Device control: light, pause, resume, stop."""

import json
import time
from collections.abc import Callable
from typing import Any

from bambu_cli.argutils import build_next_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.context import RuntimeContext
from bambu_cli.errors import BambuError, CommandUnconfirmed, PrinterStatusIncomplete, TLSError, abort
from bambu_cli.logging_utils import logger, safe_log_error
from bambu_cli.report_compat import developer_mode
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import emit_json, get_sequence_id

#: How often, and how many times, to read the printer back after a command.
READ_BACK_INTERVAL = 1.0
READ_BACK_ATTEMPTS = 8

DEVELOPER_MODE_OFF_NOTE = (
    " Developer Mode is off, so the printer ignores commands from LAN tools: turn on LAN Only Mode, "
    "then Developer Mode, in the network (WLAN) settings on its screen."
)

_STOPPED_STATES = frozenset({"IDLE", "FINISH", "FAILED", "STOP"})
_RUNNING_STATES = frozenset({"RUNNING", "PREPARE", "SLICING"})


def _state(data: dict[str, Any]) -> str:
    return str(data.get("gcode_state") or "").strip().upper()


def _is_paused(data: dict[str, Any]) -> bool:
    return _state(data) == "PAUSE"


def _is_running(data: dict[str, Any]) -> bool:
    return _state(data) in _RUNNING_STATES


def _is_stopped(data: dict[str, Any]) -> bool:
    return _state(data) in _STOPPED_STATES


def _light_is(mode: str) -> Callable[[dict[str, Any]], bool]:
    def check(data: dict[str, Any]) -> bool:
        report = data.get("lights_report")
        return isinstance(report, list) and any(
            isinstance(entry, dict)
            and str(entry.get("node", "")).strip().lower() == "chamber_light"
            and str(entry.get("mode", "")).strip().lower() == mode
            for entry in report
        )

    return check


def _read_back(printer: Any, shows_effect: Callable[[dict[str, Any]], bool]) -> tuple[bool, dict[str, Any] | None]:
    """Poll fresh status until ``shows_effect``; ``(confirmed, last status seen)``."""
    last: dict[str, Any] | None = None
    for attempt in range(READ_BACK_ATTEMPTS):
        if attempt:
            time.sleep(READ_BACK_INTERVAL)
        try:
            data = printer.status(retries=0, fresh=True)
        except TLSError:
            break
        except (PrinterStatusIncomplete, BambuError):
            continue
        if isinstance(data, dict) and data:
            last = data
            if shows_effect(data):
                return True, last
    return False, last


def _send_and_confirm(
    printer: Any,
    payload: str,
    *,
    command: str,
    result_field: str,
    shows_effect: Callable[[dict[str, Any]], bool],
    args: Any,
    ctx: Any,
    extra: dict[str, Any] | None = None,
) -> None:
    """Send one control command and return only once the printer shows its effect.

    The printer acknowledges receiving a command, not acting on it: with
    Developer Mode off it takes the command and drops it. So success is what the
    status says afterwards. Sent but not shown raises ``CommandUnconfirmed``
    (exit 6, ``sent: true``, the result field ``null``).
    """
    base = dict(extra or {})
    unacknowledged: CommandUnconfirmed | None = None
    try:
        sent = printer.send_command(payload)
    except CommandUnconfirmed as exc:
        exc.extra = {**base, result_field: None, **exc.extra}
        exc.next_command = build_next_command(["status", "--json"], args=args, ctx=ctx)
        unacknowledged = exc
        sent = True
    except BambuError as exc:
        exc.extra = {**base, result_field: False, **exc.extra}
        raise
    if not sent:
        message = f"Failed to send {command} command."
        safe_log_error(message)
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra={**base, result_field: False},
            command=command,
            logged=True,
        )
    if printer.simulation_mode is True:
        return  # the simulated printer has one fixed state
    try:
        confirmed, last = _read_back(printer, shows_effect)
    except KeyboardInterrupt:
        confirmed, last = False, None
    if confirmed:
        return
    if unacknowledged is not None:
        raise unacknowledged
    if last is None:
        seen = "its status could not be read afterwards"
    elif command == "light":
        seen = "its status does not show the change"
    else:
        seen = f"it still reports {display_safe(_state(last)) or 'no state'}"
    message = f"The {command} command was sent, but {seen}. Check the printer before sending it again."
    if last is not None and developer_mode(last) is False:
        message += DEVELOPER_MODE_OFF_NOTE
    raise CommandUnconfirmed(
        message,
        failed_step=command,
        next_command=build_next_command(["status", "--json"], args=args, ctx=ctx),
        extra={**base, result_field: None, "sent": True, "confirmed": False},
    )


def build_chamber_light_payload(mode: str) -> str:
    """Build the MQTT JSON payload to turn the chamber light on or off."""
    val = "on" if mode == "on" else "off"
    return json.dumps(
        {
            "system": {
                "sequence_id": get_sequence_id(),
                "command": "ledctrl",
                "led_node": "chamber_light",
                "led_mode": val,
                "led_on_time": 500,
                "led_off_time": 500,
            }
        }
    )


def build_pause_payload() -> str:
    """Build the MQTT JSON payload to pause the current print."""
    return json.dumps({"print": {"sequence_id": get_sequence_id(), "command": "pause"}})


def build_resume_payload() -> str:
    """Build the MQTT JSON payload to resume a paused print."""
    return json.dumps({"print": {"sequence_id": get_sequence_id(), "command": "resume"}})


def build_stop_payload() -> str:
    """Build the MQTT JSON payload to stop the current print."""
    return json.dumps({"print": {"sequence_id": get_sequence_id(), "command": "stop"}})


def cmd_light(args, ctx=None):
    """Control chamber light."""

    ctx = ctx or RuntimeContext.for_request(args)
    action = args.action  # on or off
    payload = build_chamber_light_payload(action)
    printer = ctx.printer()
    _send_and_confirm(
        printer,
        payload,
        command="light",
        result_field="changed",
        shows_effect=_light_is(action),
        args=args,
        ctx=ctx,
        extra={"action": action},
    )
    logger.info(f"💡 Light turned {action}")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Light

        emit_json(Light(status="light_changed", command="light", action=action, changed=True))


def cmd_pause(args, ctx=None):
    """Pause current print."""

    ctx = ctx or RuntimeContext.for_request(args)
    if not getattr(args, "confirm", False):
        logger.warning("⚠️  This will PAUSE the current print. Add --confirm to proceed.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Pause

            emit_json(
                Pause(
                    status="confirmation_required",
                    command="pause",
                    paused=False,
                    next_command=build_next_command(["pause", "--confirm", "--json"], args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)
    payload = build_pause_payload()
    printer = ctx.printer()
    _send_and_confirm(
        printer,
        payload,
        command="pause",
        result_field="paused",
        shows_effect=_is_paused,
        args=args,
        ctx=ctx,
    )
    logger.info("⏸️  Print paused")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Pause

        emit_json(Pause(status="paused", command="pause", paused=True))


def cmd_resume(args, ctx=None):
    """Resume paused print."""

    ctx = ctx or RuntimeContext.for_request(args)
    if not getattr(args, "confirm", False):
        logger.warning("⚠️  This will RESUME the paused print. Add --confirm to proceed.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Resume

            emit_json(
                Resume(
                    status="confirmation_required",
                    command="resume",
                    resumed=False,
                    next_command=build_next_command(["resume", "--confirm", "--json"], args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)
    payload = build_resume_payload()
    printer = ctx.printer()
    _send_and_confirm(
        printer,
        payload,
        command="resume",
        result_field="resumed",
        shows_effect=_is_running,
        args=args,
        ctx=ctx,
    )
    logger.info("▶️  Print resumed")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Resume

        emit_json(Resume(status="resumed", command="resume", resumed=True))


def cmd_stop(args, ctx=None):
    """Stop current print."""

    ctx = ctx or RuntimeContext.for_request(args)
    if not args.confirm:
        logger.warning("⚠️  This will STOP the current print. Add --confirm to proceed.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Stop

            emit_json(
                Stop(
                    status="confirmation_required",
                    command="stop",
                    stopped=False,
                    next_command=build_next_command(["stop", "--confirm", "--json"], args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)
    payload = build_stop_payload()
    printer = ctx.printer()
    _send_and_confirm(
        printer,
        payload,
        command="stop",
        result_field="stopped",
        shows_effect=_is_stopped,
        args=args,
        ctx=ctx,
    )
    logger.info("⏹️  Print stopped")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Stop

        emit_json(Stop(status="stopped", command="stop", stopped=True))
