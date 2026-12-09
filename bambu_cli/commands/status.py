"""Printer status command."""

import dataclasses

from bambu_cli.ams import tray_label, unit_label
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.context import RuntimeContext
from bambu_cli.contracts import PrinterState, Status
from bambu_cli.errors import PrinterConnectionError
from bambu_cli.logging_utils import logger
from bambu_cli.report_compat import developer_mode
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import emit_json

#: Shown by `status` and `doctor` when the printer reports Developer Mode off.
DEVELOPER_MODE_OFF_WARNING = (
    "Developer Mode is off: this printer will refuse prints and controls from plate. "
    "On its screen, turn on LAN Only Mode in the network (WLAN) settings, then Developer Mode below it."
)

_PRINTER_STATE_FIELDS = {f.name for f in dataclasses.fields(PrinterState)}


def _status_payload(data, ams, dev_mode=None):
    """Build the Status contract. Firmware extras stay on ``printer``, never the envelope."""
    known = {key: data[key] for key in _PRINTER_STATE_FIELDS if key in data and key != "ams"}
    extras = {
        key: value
        for key, value in data.items()
        if key not in _PRINTER_STATE_FIELDS and key not in {"status", "command", "printer", "ams"}
    }
    payload = Status(
        status="ok", command="status", printer=PrinterState(**known), ams=ams, developer_mode=dev_mode
    ).to_payload()
    if extras:
        printer = dict(payload["printer"])
        printer.update(extras)
        payload["printer"] = printer
    return payload


def _show(line):
    """Log one human status line; every value in it came from the printer."""
    logger.info(display_safe(line))


def cmd_status(args, ctx=None):
    """Query and display the printer's current status."""
    from bambu_cli.ams import parse_ams
    from bambu_cli.constants import EXIT_NETWORK_ERROR

    ctx = ctx or RuntimeContext.for_request(args)
    if bool(_namespace_get(args, "monitor", False)):
        from bambu_cli.protocols.mqtt import monitor_status

        monitor_status(args, ctx.printer())
        return

    printer = ctx.printer()
    data = printer.status()
    if not data:
        raise PrinterConnectionError(
            "Could not connect to printer.",
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="mqtt",
        )

    ams = parse_ams(data)

    if bool(_namespace_get(args, "json", False)):
        emit_json(_status_payload(data, ams, developer_mode(data)))
        return

    state = data.get("gcode_state", "UNKNOWN")
    pct = data.get("mc_percent", 0)
    layer = data.get("layer_num", 0)
    total_layers = data.get("total_layer_num", 0)
    try:
        remaining = int(data.get("mc_remaining_time", 0))
    except (TypeError, ValueError, OverflowError):
        remaining = 0
    filename = data.get("gcode_file", "")
    bed_temp = data.get("bed_temper", "?")
    bed_target = data.get("bed_target_temper", "?")
    nozzle_temp = data.get("nozzle_temper", "?")
    nozzle_target = data.get("nozzle_target_temper", "?")
    fan = data.get("cooling_fan_speed", "?")
    wifi = str(data.get("wifi_signal", "?")).replace("dBm", "")

    logger.info("🖨️  Bambu Printer Status")
    _show(f"   State: {state}")
    if state == "RUNNING":
        hrs, mins = divmod(remaining, 60)
        _show(f"   File: {filename}")
        _show(f"   Progress: {pct}% | Layer {layer}/{total_layers}")
        _show(f"   Time left: {hrs}h {mins}m")
    _show(f"   Bed: {bed_temp}°C / {bed_target}°C")
    _show(f"   Nozzle: {nozzle_temp}°C / {nozzle_target}°C")
    _show(f"   Fan: {fan} | WiFi: {wifi}dBm")

    if developer_mode(data) is False:
        logger.warning(DEVELOPER_MODE_OFF_WARNING)

    print_ams_view(ams, indent="   ")


def print_ams_view(ams, indent="   "):
    """The human AMS view shared by `status` and `ams status`; no-op when ``ams`` is falsy."""

    def _show_ams(line):
        logger.info(display_safe(f"{indent}{line}"))

    if not ams:
        return
    if ams.get("units"):
        logger.info(f"{indent}AMS:")
        for unit in ams["units"]:
            title = f"AMS {unit_label(unit['id'])}"
            _show_ams(f"  {title} (humidity {unit['humidity']}, {unit['temp']}°C)")
            for tray in unit["trays"]:
                marker = "▶ " if tray["active"] else "  "
                label = tray_label(unit["id"], tray["slot"])
                if tray["empty"]:
                    _show_ams(f"    {marker}{label}: empty")
                else:
                    color = f" #{tray['color']}" if tray["color"] else ""
                    remain = f" | {tray['remain']}%" if tray["remain"] is not None else ""
                    _show_ams(f"    {marker}{label}: {tray['type']}{color}{remain}")
    ext_tray = ams.get("external_tray")
    if ext_tray and not ext_tray.get("empty"):
        marker = "▶ " if ext_tray.get("active") else "  "
        color = f" #{ext_tray['color']}" if ext_tray.get("color") else ""
        remain = f" | {ext_tray['remain']}%" if ext_tray.get("remain") is not None else ""
        _show_ams(f"External Spool: {marker}{ext_tray.get('type')}{color}{remain}")
