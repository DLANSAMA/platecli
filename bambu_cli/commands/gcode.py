"""Send raw G-code via MQTT."""

import json

from bambu_cli.argutils import build_next_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.commands.device import DEVELOPER_MODE_OFF_NOTE
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.context import RuntimeContext
from bambu_cli.download.naming import _has_command_injection_chars
from bambu_cli.errors import BambuError, CommandUnconfirmed, abort
from bambu_cli.gcode_limits import heater_problem as _heater_problem
from bambu_cli.logging_utils import logger
from bambu_cli.report_compat import developer_mode
from bambu_cli.utils import emit_json, get_sequence_id


def _developer_mode_is_off(printer) -> bool:
    """Whether the printer reports that it ignores commands from LAN tools."""
    try:
        data = printer.status(retries=0, fresh=True)
    except BambuError:
        return False  # unknown: the line went out and nothing says it was dropped
    return isinstance(data, dict) and developer_mode(data) is False


def cmd_gcode(args, ctx=None):
    """Send raw G-code to the printer via MQTT."""

    ctx = ctx or RuntimeContext.for_request(args)
    gcode = str(args.code if args.code is not None else "")

    # Reject empty/whitespace-only and ASCII control characters (CR/LF/NUL can
    # smuggle extra MQTT/serial lines; other C0/DEL controls have no place in
    # raw G-code).
    if (
        not gcode.strip()
        or _has_command_injection_chars(gcode)
        or any((ord(ch) < 0x20 and ch != "\t") or ord(ch) == 0x7F for ch in gcode)
    ):
        abort(
            "Invalid G-code: must be non-empty and must not contain control characters.",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="validate",
            extra={"gcode": gcode, "sent": False},
        )
    problem = _heater_problem(gcode)
    if problem:
        abort(
            f"Invalid G-code: {problem}",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="validate",
            extra={"gcode": gcode, "sent": False},
        )

    if not args.confirm:
        logger.warning("⚠️  This will SEND raw G-code to the printer. Add --confirm to proceed.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Gcode

            emit_json(
                Gcode(
                    status="confirmation_required",
                    command="gcode",
                    gcode=gcode,
                    sent=False,
                    next_command=build_next_command(["gcode", gcode, "--confirm", "--json"], args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)

    payload = json.dumps({"print": {"sequence_id": get_sequence_id(), "command": "gcode_line", "param": gcode}})
    printer = ctx.printer()
    try:
        sent = printer.send_command(payload)
    except CommandUnconfirmed as exc:
        # Published but never acknowledged: it may have run. Say so, with the
        # G-code, rather than "not sent" -- a caller that retried would run it twice.
        exc.extra = {"gcode": gcode, **exc.extra}
        exc.next_command = build_next_command(exc.next_command or ["status", "--json"], args=args, ctx=ctx)
        raise
    except BambuError as exc:
        exc.extra = {"gcode": gcode, "sent": False, **exc.extra}
        raise
    if not sent:
        abort(
            "Failed to send G-code command.",
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra={"gcode": gcode, "sent": False},
        )
    try:
        ignored = printer.simulation_mode is not True and _developer_mode_is_off(printer)
    except KeyboardInterrupt:
        ignored = False  # the line is already out; "cancelled" would be untrue
    if ignored:
        raise CommandUnconfirmed(
            f"The G-code was sent, but it has probably not run.{DEVELOPER_MODE_OFF_NOTE}",
            failed_step="gcode",
            next_command=build_next_command(["status", "--json"], args=args, ctx=ctx),
            extra={"gcode": gcode, "sent": True, "confirmed": False},
        )
    # The printer acknowledges receiving the line, not running it, and no status
    # field shows that in general. So this claims only what is known.
    logger.info(f"📡 Sent: {gcode} (the printer does not report whether it ran)")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Gcode

        emit_json(Gcode(status="sent", command="gcode", gcode=gcode, sent=True))
