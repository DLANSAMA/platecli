"""Printer status command."""

from bambu_cli.ams import is_ams_ht, tray_label, unit_label
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import MAX_AMS_SLOT_INDEX
from bambu_cli.context import RuntimeContext
from bambu_cli.errors import PrinterConnectionError
from bambu_cli.fault_catalog import decode_report_alerts, format_alert_line
from bambu_cli.logging_utils import logger
from bambu_cli.report_compat import developer_mode
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import emit_json

#: Shown by `status` and `doctor` when the printer reports Developer Mode off.
DEVELOPER_MODE_OFF_WARNING = (
    "Developer Mode is off: this printer will refuse prints and controls from plate. "
    "On its screen, turn on LAN Only Mode in the network (WLAN) settings, then Developer Mode below it."
)

_PRINTER_STATE_FIELDS: frozenset[str] | None = None
_ACTIVE_STATUS_STATES = frozenset({"RUNNING", "PAUSE", "PREPARE"})


def _contract_alerts(data):
    """Build optional PrinterAlert contract entries from raw printer status."""
    alerts = decode_report_alerts(data)
    if not alerts:
        return None
    from bambu_cli.contracts import PrinterAlert

    return [
        PrinterAlert(
            code=alert.code,
            source=alert.source,
            severity=alert.severity,
            summary=alert.summary,
            hint=alert.hint,
            known=alert.known,
        )
        for alert in alerts
    ]


def _printer_state_fields() -> frozenset[str]:
    global _PRINTER_STATE_FIELDS
    if _PRINTER_STATE_FIELDS is None:
        import dataclasses

        from bambu_cli.contracts import PrinterState

        _PRINTER_STATE_FIELDS = frozenset(f.name for f in dataclasses.fields(PrinterState))
    return _PRINTER_STATE_FIELDS


def _status_payload(data, ams, dev_mode=None):
    """Build the Status contract. Firmware extras stay on ``printer``, never the envelope."""
    from bambu_cli.contracts import PrinterState, Status

    fields = _printer_state_fields()
    known = {key: data[key] for key in fields if key in data and key != "ams"}
    extras = {
        key: value
        for key, value in data.items()
        if key not in fields and key not in {"status", "command", "printer", "ams"}
    }
    payload = Status(
        status="ok",
        command="status",
        printer=PrinterState(**known),
        ams=ams,
        developer_mode=dev_mode,
        alerts=_contract_alerts(data),
    ).to_payload()
    if extras:
        printer = dict(payload["printer"])
        printer.update(extras)
        payload["printer"] = printer
    return payload


def _show(line):
    """Log one human status line; every value in it came from the printer."""
    logger.info(display_safe(line))


def _format_unit_sensors(unit):
    """Format AMS unit humidity/temperature suffix, omitting missing or zero-temp sensors."""
    parts = []
    humidity = unit.get("humidity")
    if humidity is not None:
        parts.append(f"humidity {humidity}")
    temp = unit.get("temp")
    if temp is not None and temp > 0:
        parts.append(f"{temp}°C")
    return f" ({', '.join(parts)})" if parts else ""


def _format_remain(value):
    """Format filament remaining percentage, suppressing missing or negative sentinels."""
    if value is None or value < 0:
        return ""
    return f" | {value}%"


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
        remaining = max(0, int(data.get("mc_remaining_time", 0)))
    except (TypeError, ValueError, OverflowError):
        remaining = 0
    filename = data.get("gcode_file", "")
    bed_temp = data.get("bed_temper", "?")
    bed_target = data.get("bed_target_temper", "?")
    nozzle_temp = data.get("nozzle_temper", "?")
    nozzle_target = data.get("nozzle_target_temper", "?")
    fan = data.get("cooling_fan_speed", "?")
    wifi = str(data.get("wifi_signal", "?")).replace("dBm", "")

    printer_name = display_safe(getattr(ctx, "printer_name", None) or "").strip()
    header = f"🖨️  Bambu Printer Status ({printer_name})" if printer_name else "🖨️  Bambu Printer Status"
    logger.info(header)
    _show(f"   State: {state}")
    if str(state or "").strip().upper() in _ACTIVE_STATUS_STATES:
        hrs, mins = divmod(remaining, 60)
        _show(f"   File: {filename}")
        _show(f"   Progress: {pct}% | Layer {layer}/{total_layers}")
        _show(f"   Time left: {hrs}h {mins}m")
    _show(f"   Bed: {bed_temp}°C / {bed_target}°C")
    _show(f"   Nozzle: {nozzle_temp}°C / {nozzle_target}°C")
    _show(f"   Fan: {fan} | WiFi: {wifi}dBm")

    alerts = decode_report_alerts(data)
    if alerts:
        logger.warning("   Alerts:")
        for alert in alerts:
            logger.warning(display_safe(f"     {format_alert_line(alert)}"))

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
            _show_ams(f"  {title}{_format_unit_sensors(unit)}")
            for tray in unit["trays"]:
                marker = "▶ " if tray["active"] else "  "
                label = tray_label(unit["id"], tray["slot"])
                slot_index = unit["id"] * 4 + tray["slot"]
                index_suffix = (
                    f" [index {slot_index}]"
                    if not is_ams_ht(unit["id"])
                    and unit["id"] >= 0
                    and tray["slot"] >= 0
                    and 0 <= slot_index <= MAX_AMS_SLOT_INDEX
                    else ""
                )
                if tray["empty"]:
                    _show_ams(f"    {marker}{label}: empty{index_suffix}")
                else:
                    color = f" #{tray['color']}" if tray["color"] else ""
                    remain = _format_remain(tray["remain"])
                    _show_ams(f"    {marker}{label}: {tray['type']}{color}{remain}{index_suffix}")
    ext_tray = ams.get("external_tray")
    if ext_tray and not ext_tray.get("empty"):
        marker = "▶ " if ext_tray.get("active") else "  "
        color = f" #{ext_tray['color']}" if ext_tray.get("color") else ""
        remain = _format_remain(ext_tray.get("remain"))
        _show_ams(f"External Spool: {marker}{ext_tray.get('type')}{color}{remain}")
