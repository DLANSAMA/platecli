"""Device control: light, pause, resume, stop."""

import json

from bambu_cli.argutils import build_next_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.context import RuntimeContext
from bambu_cli.errors import BambuError, abort
from bambu_cli.logging_utils import logger, safe_log_error
from bambu_cli.utils import emit_json, get_sequence_id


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
    try:
        sent = printer.send_command(payload)
    except BambuError as exc:
        exc.extra = {"action": action, "changed": False, **exc.extra}
        raise
    if not sent:
        message = "Failed to send light command."
        safe_log_error(message)
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra={"action": action, "changed": False},
            command="light",
            logged=True,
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
    try:
        sent = printer.send_command(payload)
    except BambuError as exc:
        exc.extra = {"paused": False, **exc.extra}
        raise
    if not sent:
        message = "Failed to send pause command."
        safe_log_error(message)
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra={"paused": False},
            command="pause",
            logged=True,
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
    try:
        sent = printer.send_command(payload)
    except BambuError as exc:
        exc.extra = {"resumed": False, **exc.extra}
        raise
    if not sent:
        message = "Failed to send resume command."
        safe_log_error(message)
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra={"resumed": False},
            command="resume",
            logged=True,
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
    try:
        sent = printer.send_command(payload)
    except BambuError as exc:
        exc.extra = {"stopped": False, **exc.extra}
        raise
    if not sent:
        message = "Failed to send stop command."
        safe_log_error(message)
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra={"stopped": False},
            command="stop",
            logged=True,
        )
    logger.info("⏹️  Print stopped")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Stop

        emit_json(Stop(status="stopped", command="stop", stopped=True))
