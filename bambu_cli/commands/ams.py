"""AMS control: `plate ams status|set|change|retry-load`.

Four subcommands over the printer's AMS:

- ``ams status`` — the normalised tray view (same shape `status --json`
  carries under ``ams``): what filament is where, what is active.
- ``ams set`` — the ``ams_filament_setting`` MQTT command: edit a slot's
  filament type, colour and nozzle-temperature window. Metadata only; the
  firmware reads it when that slot next feeds. Like `light`, it has no
  motion or immediate thermal effect, so no ``--confirm`` gate.
- ``ams change`` — the ``ams_change_filament`` MQTT command (the shape Bambu
  Studio sends; plain ``ams_change`` is silently ignored): tell the printer to
  feed a different slot (mid-print spool switch, e.g. after a runout pause).
  That moves filament, so it needs ``--confirm`` like pause/resume.
- ``ams retry-load`` — the ``ams_control`` ``resume`` action: after a runout
  pause, make the printer retry the load; it auto-matches a backup spool
  (same filament type, nearest colour) and resumes printing. Filament feeds,
  so it needs ``--confirm``.

The payload shapes follow Bambu Studio's published payloads and are verified
live on the A1 + BMCU (a community AMS Lite clone; the printer reports it as
an AMS Lite); the payloads live in one place per command so a firmware
disagreement is a one-line fix.
"""

import json
import time
from typing import NoReturn

from bambu_cli.ams import parse_ams, parse_tray_address, tray_label, tray_nozzle_range, tray_record
from bambu_cli.argutils import build_next_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import (
    EXIT_COMMAND_ERROR,
    EXIT_NETWORK_ERROR,
    EXIT_PRINTER_ERROR,
    MAX_NOZZLE_TEMP_C,
    MIN_NOZZLE_TEMP_C,
)
from bambu_cli.context import RuntimeContext
from bambu_cli.errors import (
    BambuError,
    CommandUnconfirmed,
    PrinterConnectionError,
    PrinterStatusIncomplete,
    TLSError,
    abort,
)
from bambu_cli.logging_utils import logger, safe_log_error
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import emit_json, get_sequence_id

# Colour wire format: the printer reports and accepts 8 hex digits, RRGGBBAA.
_WIRE_COLOR_WIDTH = 8

#: Seconds between status polls while waiting for an AMS command to show its
#: effect; tests zero this. AMS commands usually carry no MQTT ack.
AMS_POLL_INTERVAL = 1.0


#: Coldest nozzle to feed at when the tray's own minimum is unknown. Below this
#: no common filament melts, and feeding grinds it.
MIN_FEED_TEMP_C = 170


def _resolve_ams_target(args) -> tuple[int, int, int]:
    """Resolve ``--slot`` and optional ``--unit`` to ``(unit, local_slot, absolute_index)``."""
    raw_unit = _namespace_get(args, "unit", None)
    raw_slot = args.slot
    try:
        return parse_tray_address(raw_slot, unit=raw_unit)
    except ValueError as exc:
        extra: dict[str, object] = {"slot": raw_slot}
        if raw_unit is not None:
            extra["unit"] = raw_unit
        abort(
            str(exc),
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="config",
            extra=extra,
        )


def _validate_nozzle_temp(temp: int, flag: str) -> int:
    """Validate a nozzle temperature against the physical safety bounds (0-350 °C)."""
    if isinstance(temp, bool):
        abort(
            f"Invalid {flag} {temp!r}: must be an integer between {MIN_NOZZLE_TEMP_C} and {MAX_NOZZLE_TEMP_C} °C.",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="config",
            extra={"temp": temp},
        )
    value = int(temp)
    if not MIN_NOZZLE_TEMP_C <= value <= MAX_NOZZLE_TEMP_C:
        abort(
            f"Invalid {flag} {value}: must be between {MIN_NOZZLE_TEMP_C} and {MAX_NOZZLE_TEMP_C} °C.",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="config",
            extra={"temp": value},
        )
    return value


def _wire_color(raw: str) -> str:
    """Normalize a user colour to the 8-hex-digit RRGGBBAA wire format."""
    hexpart = raw.strip().lstrip("#")
    if len(hexpart) not in (6, 8) or any(c not in "0123456789abcdefABCDEF" for c in hexpart):
        abort(
            f"Invalid AMS colour {raw!r}: use 6 or 8 hex digits (RRGGBB or RRGGBBAA).",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="config",
            extra={"color": raw},
        )
    return hexpart.upper().ljust(_WIRE_COLOR_WIDTH, "F")


def _send_ams_command(printer, payload: dict, *, extra: dict, args=None, ctx=None) -> str:
    """Send one ``print``-topic payload.

    Returns ``"acked"`` or ``"unconfirmed"``; aborts with the network envelope
    only when the command could not be published at all. AMS commands carry no
    MQTT acknowledgement — the firmware applies them silently — so an
    ``CommandUnconfirmed`` timeout is normal here, not an error: the read-back
    in the caller is the verification.
    """
    payload_json = json.dumps({"print": payload})
    try:
        sent = printer.send_command(payload_json)
    except CommandUnconfirmed as exc:
        if exc.interrupted:
            # Unknown now, no longer the "not done" these fields say before sending.
            unknown = {k: None if v is False else v for k, v in extra.items()}
            _abort_unseen(payload["command"], unknown, args=args, ctx=ctx)
        logger.info(f"📡 {payload['command']} sent (AMS commands get no MQTT ack; verifying by read-back)")
        return "unconfirmed"
    if not sent:
        message = f"Failed to send {payload['command']} command."
        safe_log_error(message)
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
            extra=extra,
            command="ams",
        )
    return "acked"


def _abort_unseen(what: str, extra: dict, hint: str = "", *, args=None, ctx=None) -> NoReturn:
    """Sent, but the printer's report never showed it: exit 6, like pause and stop."""
    raise CommandUnconfirmed(
        f"Sent {what}, but the printer's report did not show it applied. {hint}Check `plate ams status`.",
        failed_step="ams",
        next_command=build_next_command(["ams", "status", "--json"], args=args, ctx=ctx),
        extra={**extra, "applied": False, "sent": True, "confirmed": False},
    )


def _abort_no_status(what: str, extra: dict) -> NoReturn:
    abort(
        f"{what}: the printer did not report its state. Nothing was sent.",
        exit_code=EXIT_NETWORK_ERROR,
        failed_step="mqtt",
        extra={**extra, "sent": False},
        command="ams",
    )


def _confirmed_before(printer, data, predicate) -> bool:
    """Whether the effect was there before sending, so seeing it later proves nothing."""
    return getattr(printer, "simulation_mode", False) is not True and isinstance(data, dict) and predicate(data)


def _observe(printer, predicate, *, attempts=5):
    """Poll ``printer.status()`` until ``predicate(data)`` holds.

    AMS commands usually do not send a MQTT acknowledgement — the change shows
    up in the next report instead. Poll a few times; ``None`` means the printer
    never showed the expected state, which the caller reports as
    sent-but-unverified, and so does Ctrl-C: the command is already out. The
    interval is a module constant so tests can zero it.
    """
    try:
        return _poll_status(printer, predicate, attempts)
    except KeyboardInterrupt:
        return None


def _poll_status(printer, predicate, attempts=5):
    for attempt in range(attempts):
        if attempt:
            time.sleep(AMS_POLL_INTERVAL)
        try:
            try:
                data = printer.status()
            except PrinterStatusIncomplete:
                data = printer.status(require_complete=False)
        except TLSError:
            raise
        except BambuError:
            continue
        if isinstance(data, dict) and predicate(data):
            return data
    return None


def _confirmed(printer, predicate, *, attempts=5) -> bool:
    """Whether the printer's report shows the effect. The simulator has one fixed state."""
    return (
        getattr(printer, "simulation_mode", False) is True
        or _observe(printer, predicate, attempts=attempts) is not None
    )


def cmd_ams(args, ctx=None):
    """Dispatcher for the `ams` subcommand group."""
    action = getattr(args, "ams_action", "") or ""
    handler = {
        "status": cmd_ams_status,
        "set": cmd_ams_set,
        "change": cmd_ams_change,
        "retry-load": cmd_ams_retry_load,
    }.get(action)
    if handler is None:
        abort(
            f"Unknown ams action {action!r}.",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="config",
        )
    handler(args, ctx)


def cmd_ams_status(args, ctx=None):
    """Show the AMS trays: type, colour, remaining filament, what is active."""
    ctx = ctx or RuntimeContext.for_request(args)

    printer = ctx.printer()
    data = printer.status()
    if not data or not isinstance(data, dict):
        raise PrinterConnectionError(
            "Could not connect to printer.",
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
        )

    parsed = parse_ams(data)
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import AmsStatus

        emit_json(AmsStatus(status="ok", command="ams", ams=parsed))
        return parsed

    from bambu_cli.commands.status import print_ams_view

    print_ams_view(parsed, indent="")
    return parsed


def _unset_fields(tray: dict, payload: dict) -> list[str]:
    """The requested ``ams_filament_setting`` fields the tray record does not show."""
    missing = []
    for key in ("tray_type", "tray_color", "tray_info_idx", "nozzle_temp_min", "nozzle_temp_max"):
        wanted = payload.get(key)
        if wanted in (None, ""):
            continue
        if key not in tray and key not in ("tray_type", "tray_color"):
            continue  # this firmware does not report it, so it proves nothing
        shown = str(tray.get(key) if tray.get(key) is not None else "").strip().upper()
        if shown != str(wanted).upper():
            missing.append(key)
    return missing


def _feed_temperature(data, unit: int, slot: int, requested: int | None, label: str) -> int:
    """Nozzle target for feeding a tray, or abort when it would feed cold.

    Uses ``--temp``, else the temperature the current print is running at. The
    nozzle's present reading is no guide: a paused or idle printer has cooled.
    """
    low, high = tray_nozzle_range(data, unit, slot)
    floor = low or MIN_FEED_TEMP_C
    because = (
        f"the filament in AMS {label} needs at least {floor} °C"
        if low
        else f"feeding below {floor} °C can grind the filament"
    )
    extra = {"unit": unit, "slot": slot, "changed": False}
    if requested is not None:
        if requested < floor:
            abort(
                f"Not feeding from AMS {label}: --temp {requested} is too cold, {because}.",
                exit_code=EXIT_COMMAND_ERROR,
                failed_step="validate",
                extra={**extra, "temp": requested},
            )
        return requested
    try:
        current = int((data or {})["nozzle_target_temper"])
    except (KeyError, TypeError, ValueError, OverflowError):
        current = 0
    if floor <= current <= (high or MAX_NOZZLE_TEMP_C):
        return current
    known = f" ({low}-{high} °C for this filament)" if low and high else ""
    abort(
        f"Not feeding from AMS {label}: pass --temp with the nozzle temperature to feed at{known}. "
        f"The nozzle is not set to a usable temperature now, and {because}.",
        exit_code=EXIT_COMMAND_ERROR,
        failed_step="validate",
        extra=extra,
    )


def cmd_ams_set(args, ctx=None):
    """Edit a slot's filament identity (type, colour, nozzle temps)."""
    ctx = ctx or RuntimeContext.for_request(args)
    unit, slot, tray_key = _resolve_ams_target(args)
    label = tray_label(unit, slot)
    tray_type = str(args.tray_type).strip().upper()

    payload = {
        "sequence_id": get_sequence_id(),
        "command": "ams_filament_setting",
        "ams_id": unit,
        "tray_id": slot,
        "tray_type": tray_type,
        "tray_color": _wire_color(str(args.color)) if getattr(args, "color", None) else "",
    }
    tray_info_idx = getattr(args, "tray_info_idx", None)
    if tray_info_idx:
        payload["tray_info_idx"] = str(tray_info_idx).strip().upper()
    temp_min = _namespace_get(args, "nozzle_temp_min", None)
    temp_max = _namespace_get(args, "nozzle_temp_max", None)
    if (temp_min is None) != (temp_max is None):
        abort(
            "Pass both --nozzle-temp-min and --nozzle-temp-max, or neither.",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="config",
        )
    if temp_min is not None and temp_max is not None:
        min_c = _validate_nozzle_temp(temp_min, "--nozzle-temp-min")
        max_c = _validate_nozzle_temp(temp_max, "--nozzle-temp-max")
        if min_c > max_c:
            abort(
                f"Invalid nozzle temperature range: --nozzle-temp-min ({min_c} °C) "
                f"must not exceed --nozzle-temp-max ({max_c} °C).",
                exit_code=EXIT_COMMAND_ERROR,
                failed_step="config",
                extra={"nozzle_temp_min": min_c, "nozzle_temp_max": max_c},
            )
        payload["nozzle_temp_min"] = min_c
        payload["nozzle_temp_max"] = max_c

    printer = ctx.printer()
    _send_ams_command(
        printer,
        payload,
        extra={"unit": unit, "slot": slot, "tray_type": tray_type},
        args=args,
        ctx=ctx,
    )

    # The firmware usually does not ack ams_filament_setting; the change shows
    # up in the next report. Verify every field that was asked for.
    def _applied(data):
        tray = tray_record(data, unit, slot)
        return tray is not None and not _unset_fields(tray, payload)

    if not _confirmed(printer, _applied):
        _abort_unseen(
            f"the filament setting for AMS {label} ({tray_type})",
            {"unit": unit, "slot": slot, "tray_type": tray_type, "set": None},
            "" if tray_info_idx else "Some firmware ignores it without --tray-info-idx. ",
            args=args,
            ctx=ctx,
        )
    logger.info(f"🏷️  AMS {label} set to {tray_type} (verified in the printer's report)")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import AmsSet

        emit_json(
            AmsSet(
                status="ams_filament_set",
                command="ams",
                unit=unit,
                slot=slot,
                tray_type=tray_type,
                set=True,
                applied=True,
            )
        )


def cmd_ams_change(args, ctx=None):
    """Switch the printer to another AMS slot (feeds filament; needs --confirm)."""
    ctx = ctx or RuntimeContext.for_request(args)
    unit, slot, tray_key = _resolve_ams_target(args)
    label = tray_label(unit, slot)
    temp = _namespace_get(args, "temp", None)
    validated_temp = _validate_nozzle_temp(temp, "--temp") if temp is not None else None

    if not getattr(args, "confirm", False):
        logger.warning("⚠️  This will FEED filament from AMS %s. Add --confirm to proceed.", label)
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import AmsChange

            next_tokens = ["ams", "change"]
            if unit != 0:
                next_tokens.extend(["--unit", str(unit)])
            next_tokens.extend(["--slot", str(slot)])
            temp = getattr(args, "temp", None)
            if temp is not None:
                next_tokens.extend(["--temp", str(int(temp))])
            next_tokens.extend(["--confirm", "--json"])
            emit_json(
                AmsChange(
                    status="confirmation_required",
                    command="ams",
                    changed=False,
                    next_command=build_next_command(next_tokens, args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)

    printer = ctx.printer()

    # curr_temp: the printer's current nozzle temperature; Bambu Studio passes
    # 210 when it does not know better.
    try:
        try:
            data = printer.status()
        except PrinterStatusIncomplete:
            data = printer.status(require_complete=False)
    except PrinterStatusIncomplete:
        data = None
    if getattr(printer, "simulation_mode", False) is not True and tray_record(data, unit, slot) is None:
        # The AMS block comes and goes on the A1. Without it the tray's own
        # minimum is unknown, and 170 °C is cold for ABS.
        # Nothing is sent yet, so Ctrl-C here is just Ctrl-C.
        answered = isinstance(data, dict)

        def _has_tray(report):
            nonlocal answered
            answered = True
            return tray_record(report, unit, slot) is not None

        data = _poll_status(printer, _has_tray)
        if not answered:
            _abort_no_status(f"Not feeding from AMS {label}", {"unit": unit, "slot": slot, "changed": False})
        if data is None:
            abort(
                f"Not feeding from AMS {label}: the printer does not report that slot, so what it needs is unknown. "
                "Nothing was sent.",
                exit_code=EXIT_PRINTER_ERROR,
                failed_step="ams",
                extra={"unit": unit, "slot": slot, "changed": False, "sent": False},
                next_command=build_next_command(["ams", "status", "--json"], args=args, ctx=ctx),
            )
    if _confirmed_before(printer, data, lambda report: (parse_ams(report) or {}).get("active_tray") == tray_key):
        logger.info(f"🔄 AMS {label} is already the active tray; nothing was sent")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import AmsChange

            emit_json(AmsChange(status="ams_tray_changed", command="ams", changed=False, applied=True))
        return
    curr_temp = 210
    if isinstance(data, dict) and data.get("nozzle_temper") is not None:
        try:
            curr_temp = int(data["nozzle_temper"])
        except (TypeError, ValueError, OverflowError):
            curr_temp = 210
    tar_temp = _feed_temperature(data, unit, slot, validated_temp, label)

    payload = {
        "sequence_id": get_sequence_id(),
        # The firmware only knows ``ams_change_filament`` (the shape Bambu
        # Studio sends); plain ``ams_change`` is silently ignored.
        "command": "ams_change_filament",
        "ams_id": unit,
        # ``target`` is the absolute tray id (unit * 4 + slot); upstream sends
        # the unit id itself when that computes to 0, which is the same value.
        "target": tray_key,
        "slot_id": slot,
        "curr_temp": curr_temp,
        "tar_temp": tar_temp,
        # A GUI dialog upstream; the CLI bypasses the temperature check.
        "temper_check": False,
    }

    _send_ams_command(
        printer,
        payload,
        extra={"unit": unit, "slot": slot, "changed": False},
        args=args,
        ctx=ctx,
    )

    # Verify the switch took: the report's active tray moves to the target.
    if not _confirmed(printer, lambda data: (parse_ams(data) or {}).get("active_tray") == tray_key):
        _abort_unseen(
            f"the switch to AMS {label}",
            {"unit": unit, "slot": slot, "changed": None},
            "Feeding can take a while. ",
            args=args,
            ctx=ctx,
        )
    logger.info(f"🔄 Switched to AMS {label} (active tray confirmed in the printer's report)")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import AmsChange

        emit_json(AmsChange(status="ams_tray_changed", command="ams", changed=True, applied=True))


def cmd_ams_retry_load(args, ctx=None):
    """After a runout pause: retry the load; the printer auto-matches a backup spool.

    The recovery flow the printer's own pause screen drives: a runout pauses the
    print, ``ams_control resume`` re-arms the load state machine, and the
    firmware picks a matching spool itself — same filament type, nearest colour
    — and resumes printing. Verified live on the A1 (01.05.00.00) with a BMCU
    reporting as AMS Lite: the print continued on another slot's PLA at 220 °C.
    A direct ``ams_change_filament`` slot command is ignored by the tested
    firmware in that paused state, so the slot choice belongs to the printer's
    auto-match, not to this command.
    """
    ctx = ctx or RuntimeContext.for_request(args)
    if not getattr(args, "confirm", False):
        logger.warning(
            "⚠️  This will RETRY LOADING filament: the printer auto-matches a backup spool and feeds it. "
            "Add --confirm to proceed."
        )
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import AmsRetryLoad

            emit_json(
                AmsRetryLoad(
                    status="confirmation_required",
                    command="ams",
                    resumed=False,
                    next_command=build_next_command(["ams", "retry-load", "--confirm", "--json"], args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)

    printer = ctx.printer()
    if getattr(printer, "simulation_mode", False) is not True:
        # A print that is already running would look like a successful retry.
        data = _poll_status(printer, lambda report: bool(report.get("gcode_state")))
        if data is None:
            _abort_no_status("Not retrying the load", {"resumed": False})
        state = str(data["gcode_state"]).strip().upper()
        if state != "PAUSE":
            abort(
                f"Not retrying the load: the printer is not paused (state {display_safe(state)}). Nothing was sent.",
                exit_code=EXIT_PRINTER_ERROR,
                failed_step="ams",
                extra={"resumed": False, "sent": False, "gcode_state": state},
            )
    _send_ams_command(
        printer,
        {"sequence_id": get_sequence_id(), "command": "ams_control", "param": "resume"},
        extra={"resumed": False},
        args=args,
        ctx=ctx,
    )

    # Feeding (and any purge) takes longer than the default read-back window:
    # the success signal is the print running again, which the live test showed
    # arriving within ~20 s of the retry.
    if not _confirmed(printer, lambda data: data.get("gcode_state") == "RUNNING", attempts=30):
        _abort_unseen(
            "the load retry",
            {"resumed": None},
            "No matching backup spool, or the feed needs attention on the printer's screen. ",
            args=args,
            ctx=ctx,
        )
    logger.info("🔄 Load retried: the printer is printing again (auto-matched backup spool)")
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import AmsRetryLoad

        emit_json(AmsRetryLoad(status="ams_retry_load", command="ams", resumed=True, applied=True))
