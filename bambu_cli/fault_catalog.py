"""Offline catalog for Bambu firmware ``print_error``, ``hms``, and MQTT CONNACK codes.

Pure data and decoding helpers using the Python standard library only. Never
performs network I/O and never raises on malformed, missing, or unexpected MQTT
payload shapes, because decoders run on or near the MQTT network thread.

Rank 10: stdlib only, imports nothing from the package.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "FaultInfo",
    "alert_fingerprint",
    "decode_hms_entry",
    "decode_hms_list",
    "decode_print_error",
    "decode_report_alerts",
    "explain_mqtt_rc",
    "format_alert_line",
    "format_compact_alert",
    "format_mqtt_connect_error",
    "format_print_error_hex",
]

Severity = Literal["fatal", "serious", "common", "info", "unknown"]
AlertSource = Literal["print_error", "hms"]


@dataclass(frozen=True)
class FaultInfo:
    """One decoded firmware or HMS alert."""

    code: str
    source: AlertSource
    severity: str
    summary: str
    hint: str
    known: bool
    raw_code: int | None = None


_SEVERITY_BY_LEVEL: dict[int, Severity] = {
    1: "fatal",
    2: "serious",
    3: "common",
    4: "info",
}

_SEVERITY_RANK: dict[str, int] = {
    "fatal": 0,
    "serious": 1,
    "common": 2,
    "info": 3,
    "unknown": 4,
}

_HMS_MODULE_LABELS: dict[int, str] = {
    0x0300: "Motion or heatbed",
    0x0500: "Mainboard or storage",
    0x0700: "AMS or filament",
    0x0701: "AMS 2 or filament",
    0x0702: "AMS 3 or filament",
    0x0703: "AMS 4 or filament",
    0x0C00: "Toolhead or extruder",
    0x1200: "Camera or print inspection",
}

#: Common Bambu ``print_error`` codes (32-bit unsigned) -> (summary, recovery hint).
_PRINT_ERROR_CATALOG: dict[int, tuple[str, str]] = {
    0x0300400C: (
        "Print was canceled",
        "Clear the build plate before starting a new print.",
    ),
    0x03008001: (
        "Filament runout or loading error",
        "Load filament or check the filament path, then resume the print.",
    ),
    0x03008002: (
        "Filament is tangled or stuck",
        "Untangle the spool, check the PTFE tube, and resume the print.",
    ),
    0x03008003: (
        "AMS filament ran out",
        "Replace the empty spool in the AMS and resume the print.",
    ),
    0x03008004: (
        "AMS failed to feed filament",
        "Check the AMS slot and PTFE tube for jams, then retry loading.",
    ),
    0x03008005: (
        "AMS failed to retract filament",
        "Check for filament binding in the toolhead or PTFE tube and retry.",
    ),
    0x0500400D: (
        "Toolhead front cover fell off",
        "Reattach the magnetic toolhead front cover and resume the print.",
    ),
    0x0500400E: (
        "Build plate missing or mismatched",
        "Place the expected build plate flat on the heatbed and retry.",
    ),
    0x05008001: (
        "Failed to read or download print file",
        "Re-upload the file and check the printer's microSD card.",
    ),
    0x05008002: (
        "Printer SD card error or full",
        "Free up space with 'plate delete' or check the microSD card.",
    ),
    0x0500C001: (
        "Printer is busy with another task",
        "Wait for the active job to finish or stop it before starting a new print.",
    ),
    0x0500C002: (
        "Print file is corrupted or incompatible",
        "Re-slice the model for this printer and re-upload it.",
    ),
    0x0500C003: (
        "No SD card detected in the printer",
        "Insert a formatted microSD card into the printer and retry.",
    ),
    0x0500C010: (
        "File not found on printer SD card",
        "Check filename with 'files' command.",
    ),
    0x0500C011: (
        "Nozzle temperature abnormal",
        "Check the hotend thermistor and heater connections before retrying.",
    ),
    0x0500C012: (
        "Heatbed temperature abnormal",
        "Check the heatbed thermistor and heater connections before retrying.",
    ),
    0x07008003: (
        "AMS slot is empty",
        "Load filament into the AMS slot and resume the print.",
    ),
    0x07008004: (
        "AMS failed to pull back filament",
        "Inspect the filament buffer and PTFE tube for friction, then retry.",
    ),
    0x07008005: (
        "AMS failed to feed filament to extruder",
        "Check the filament tip and PTFE path, then run 'plate ams retry-load'.",
    ),
    0x07008006: (
        "Filament is stuck in the extruder",
        "Clear the filament jam in the extruder and resume the print.",
    ),
    0x07008007: (
        "Filament cutter failed",
        "Check the cutter lever on the toolhead for obstructions and retry.",
    ),
    0x0C004001: (
        "Nozzle heating failed",
        "Check the hotend heater cartridge and thermistor connections.",
    ),
    0x0C004002: (
        "Heatbed heating failed",
        "Check the heatbed wiring and power connection.",
    ),
    0x12008001: (
        "Print defect or spaghetti detected",
        "Inspect the build plate before resuming or stopping the print.",
    ),
    0x12008002: (
        "Filament clumping detected on nozzle",
        "Clean the nozzle and inspect the print before resuming.",
    ),
}

#: Common Bambu HMS codes (``HMS_XXXX-XXXX-XXXX-XXXX``) -> (summary, recovery hint).
_HMS_CATALOG: dict[str, tuple[str, str]] = {
    "HMS_0300-0100-0001-0001": (
        "Heatbed temperature is abnormal",
        "Check the heatbed thermistor and heater connections.",
    ),
    "HMS_0300-0200-0001-0002": (
        "Nozzle temperature is abnormal",
        "Check the hotend thermistor and heater connections.",
    ),
    "HMS_0300-0300-0001-0001": (
        "Hotend cooling fan speed is abnormal",
        "Check the hotend fan for debris or a loose connector.",
    ),
    "HMS_0300-0400-0001-0001": (
        "Part cooling fan speed is abnormal",
        "Check the part cooling fan for obstructions or a loose connector.",
    ),
    "HMS_0300-0A00-0001-0001": (
        "Z-axis homing failed",
        "Clear debris from the build plate and Z lead screws, then retry.",
    ),
    "HMS_0300-0B00-0001-0001": (
        "XY-axis homing failed",
        "Check the XY gantry and belts for obstructions, then retry.",
    ),
    "HMS_0300-0D00-0001-0003": (
        "Build plate is not placed properly",
        "Reseat the build plate flat on the heatbed.",
    ),
    "HMS_0300-1000-0002-0001": (
        "XY belt tension is abnormal",
        "Inspect and retension the XY timing belts.",
    ),
    "HMS_0300-1200-0002-0001": (
        "Toolhead front cover fell off",
        "Reattach the magnetic toolhead front cover and resume.",
    ),
    "HMS_0500-0100-0002-0001": (
        "SD card read or write error",
        "Reinsert, reformat, or replace the printer's microSD card.",
    ),
    "HMS_0500-0300-0001-0002": (
        "Main controller communication abnormal",
        "Power-cycle the printer and check internal cables if it persists.",
    ),
    "HMS_0700-2000-0002-0001": (
        "AMS slot filament ran out",
        "Load a new spool into the AMS slot and resume.",
    ),
    "HMS_0700-2000-0002-0002": (
        "AMS failed to feed filament",
        "Check the AMS slot and PTFE tube for jams, then run 'plate ams retry-load'.",
    ),
    "HMS_0700-2000-0002-0003": (
        "AMS failed to pull back filament",
        "Check the PTFE tube and toolhead for filament binding, then retry.",
    ),
    "HMS_0700-2000-0002-0004": (
        "AMS filament is tangled or overloaded",
        "Untangle the spool in the AMS and resume.",
    ),
    "HMS_0700-4000-0002-0001": (
        "AMS assist motor overloaded",
        "Check the spool for tangles or friction on the AMS rollers.",
    ),
    "HMS_0700-4500-0002-0001": (
        "External spool filament ran out",
        "Load a new filament spool and resume the print.",
    ),
    "HMS_0700-5000-0002-0001": (
        "AMS communication abnormal",
        "Check the 4-pin and 6-pin AMS bus cable connections.",
    ),
    "HMS_0C00-0100-0001-0001": (
        "Extruder filament is clogged or jammed",
        "Unload filament, clear the extruder or nozzle clog, and retry.",
    ),
    "HMS_0C00-0200-0002-0001": (
        "Filament cutter is stuck",
        "Release the cutter lever on the toolhead and check for debris.",
    ),
    "HMS_0C00-0300-0001-0001": (
        "Nozzle heating failed",
        "Check the hotend heater cartridge and thermistor connections.",
    ),
    "HMS_1200-2000-0002-0001": (
        "Spaghetti or print failure detected",
        "Inspect the print on the build plate before resuming or stopping.",
    ),
    "HMS_1200-2100-0002-0001": (
        "First layer defect detected",
        "Check bed adhesion and first-layer quality before continuing.",
    ),
}

#: MQTT CONNACK return codes (MQTT 3.1.1 and MQTT 5.0) -> (reason, recovery hint).
_MQTT_RC_CATALOG: dict[int, tuple[str, str]] = {
    1: (
        "Unsupported MQTT protocol version",
        "Check that the printer firmware and platecli are up to date.",
    ),
    2: (
        "MQTT client identifier rejected",
        "Retry the command; another client may be using the same session ID.",
    ),
    3: (
        "Printer MQTT broker unavailable",
        "Wait for the printer to finish booting and verify LAN Only Mode is enabled.",
    ),
    4: (
        "Bad MQTT username or LAN access code",
        "Check the LAN access code on the printer's screen and run 'plate setup'.",
    ),
    5: (
        "Not authorized by printer MQTT broker",
        "Check your LAN access code and verify LAN Only Mode is enabled on the printer.",
    ),
    134: (
        "Bad MQTT username or LAN access code",
        "Check the LAN access code on the printer's screen and run 'plate setup'.",
    ),
    135: (
        "Not authorized by printer MQTT broker",
        "Check your LAN access code and verify LAN Only Mode is enabled on the printer.",
    ),
    136: (
        "Printer MQTT broker unavailable",
        "Wait for the printer to finish booting and verify LAN Only Mode is enabled.",
    ),
    137: (
        "Printer MQTT broker is busy",
        "Wait a moment for existing connections to close and retry.",
    ),
    138: (
        "Connection rejected by printer MQTT broker",
        "Verify your LAN access code and restart the printer if the refusal persists.",
    ),
}


def _coerce_u32(value: Any) -> int | None:
    """Coerce an int or numeric/hex string into a 32-bit unsigned int, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        if -0x80000000 <= value <= 0xFFFFFFFF:
            return value & 0xFFFFFFFF
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = int(text, 16) if text.lower().startswith("0x") else int(text, 10)
        except ValueError:
            return None
        if -0x80000000 <= parsed <= 0xFFFFFFFF:
            return parsed & 0xFFFFFFFF
    return None


def format_print_error_hex(code: Any) -> str | None:
    """Render a printer error code as ``0xXXXXXXXX``, or ``None`` if invalid."""
    u32 = _coerce_u32(code)
    if u32 is None:
        return None
    return f"0x{u32:08X}"


def decode_print_error(code: Any) -> FaultInfo | None:
    """Decode a Bambu ``print_error`` value into a :class:`FaultInfo`, or ``None``.

    Returns ``None`` for ``0``, ``None``, booleans, or unparseable values. Never raises.
    """
    u32 = _coerce_u32(code)
    if u32 is None or u32 == 0:
        return None
    hex_code = f"0x{u32:08X}"
    entry = _PRINT_ERROR_CATALOG.get(u32)
    raw_int = code if isinstance(code, int) and not isinstance(code, bool) else u32
    if entry is not None:
        summary, hint = entry
        return FaultInfo(
            code=hex_code,
            source="print_error",
            severity="fatal",
            summary=summary,
            hint=hint,
            known=True,
            raw_code=raw_int,
        )
    return FaultInfo(
        code=hex_code,
        source="print_error",
        severity="fatal",
        summary=f"Printer firmware error {hex_code}",
        hint="Check 'plate status' for active HMS alerts or inspect the printer.",
        known=False,
        raw_code=raw_int,
    )


def _lookup_hms(attr_hi: int, attr_lo: int, code_hi: int, code_lo: int) -> tuple[str, str] | None:
    """Look up an HMS code, normalizing multi-AMS unit/slot indices when needed."""
    exact = f"HMS_{attr_hi:04X}-{attr_lo:04X}-{code_hi:04X}-{code_lo:04X}"
    hit = _HMS_CATALOG.get(exact)
    if hit is not None:
        return hit
    # AMS units 2..4 use 0x0701..0x0703 and individual slots can vary the low
    # nibble of attr_lo (e.g. 0x2000..0x2003). Normalize to unit 0 / slot 0.
    if 0x0700 <= attr_hi <= 0x0703:
        normalized_unit = f"HMS_0700-{attr_lo:04X}-{code_hi:04X}-{code_lo:04X}"
        hit = _HMS_CATALOG.get(normalized_unit)
        if hit is not None:
            return hit
        normalized_slot = f"HMS_0700-{attr_lo & 0xFFF0:04X}-{code_hi:04X}-{code_lo:04X}"
        hit = _HMS_CATALOG.get(normalized_slot)
        if hit is not None:
            return hit
    return None


def decode_hms_entry(entry: Any) -> FaultInfo | None:
    """Decode one ``hms`` dict ``{"attr": int, "code": int}`` into a :class:`FaultInfo`.

    Never raises on malformed or unexpected shapes; returns ``None`` if invalid.
    """
    if not isinstance(entry, Mapping):
        return None
    attr = _coerce_u32(entry.get("attr"))
    code = _coerce_u32(entry.get("code"))
    if attr is None or code is None or (attr == 0 and code == 0):
        return None
    attr_hi = (attr >> 16) & 0xFFFF
    attr_lo = attr & 0xFFFF
    code_hi = (code >> 16) & 0xFFFF
    code_lo = code & 0xFFFF
    hms_code = f"HMS_{attr_hi:04X}-{attr_lo:04X}-{code_hi:04X}-{code_lo:04X}"
    severity = _SEVERITY_BY_LEVEL.get(code_hi, "unknown")
    hit = _lookup_hms(attr_hi, attr_lo, code_hi, code_lo)
    if hit is not None:
        summary, hint = hit
        return FaultInfo(
            code=hms_code,
            source="hms",
            severity=severity,
            summary=summary,
            hint=hint,
            known=True,
        )
    module_label = _HMS_MODULE_LABELS.get(attr_hi)
    summary = f"{module_label} alert ({hms_code})" if module_label else f"Printer alert ({hms_code})"
    return FaultInfo(
        code=hms_code,
        source="hms",
        severity=severity,
        summary=summary,
        hint="Inspect the printer for this HMS alert and check 'plate status'.",
        known=False,
    )


def decode_hms_list(hms: Any) -> list[FaultInfo]:
    """Decode a printer ``hms`` list, sorted by severity (highest first). Never raises."""
    if not isinstance(hms, (list, tuple)):
        return []
    decoded: list[FaultInfo] = []
    seen: set[str] = set()
    for item in hms:
        info = decode_hms_entry(item)
        if info is None or info.code in seen:
            continue
        seen.add(info.code)
        decoded.append(info)
    decoded.sort(key=lambda alert: _SEVERITY_RANK.get(alert.severity, 99))
    return decoded


def decode_report_alerts(report: Any) -> list[FaultInfo]:
    """Extract and decode active ``print_error`` and ``hms`` alerts from a report dict.

    ``print_error`` (if non-zero) comes first, followed by ``hms`` entries ordered
    by severity (fatal > serious > common > info > unknown). Never raises.
    """
    if not isinstance(report, Mapping):
        return []
    alerts: list[FaultInfo] = []
    pe = decode_print_error(report.get("print_error"))
    if pe is not None:
        alerts.append(pe)
    alerts.extend(decode_hms_list(report.get("hms")))
    return alerts


def alert_fingerprint(report: Any) -> tuple[tuple[str, str], ...]:
    """Stable comparable key for active alerts in a report (for monitor change detection)."""
    return tuple((alert.source, alert.code) for alert in decode_report_alerts(report))


def explain_mqtt_rc(rc: Any) -> tuple[str, str]:
    """Return ``(reason, hint)`` for an MQTT CONNACK return code. Never raises."""
    raw = getattr(rc, "value", rc)
    rc_int = _coerce_u32(raw)
    if rc_int is not None and rc_int in _MQTT_RC_CATALOG:
        return _MQTT_RC_CATALOG[rc_int]
    return (
        f"MQTT broker refused connection (rc={rc})",
        "Check your LAN access code and verify LAN Only Mode is enabled on the printer.",
    )


def format_mqtt_connect_error(rc: Any) -> str:
    """Format a plain-language MQTT CONNACK refusal message with recovery hint."""
    reason, hint = explain_mqtt_rc(rc)
    raw = getattr(rc, "value", rc)
    rc_int = _coerce_u32(raw)
    if rc_int is not None and rc_int in _MQTT_RC_CATALOG:
        return f"MQTT connection refused: {reason} (rc={rc_int}). {hint}"
    return f"MQTT connection refused: {reason}. {hint}"


def format_alert_line(alert: FaultInfo) -> str:
    """Format one alert for CLI status or live monitor output."""
    if alert.source == "print_error":
        return f"[ERROR] {alert.code}: {alert.summary} — {alert.hint}"
    sev = alert.severity.upper()
    return f"[{sev}] {alert.code}: {alert.summary} — {alert.hint}"


def format_compact_alert(alerts: Sequence[FaultInfo]) -> str:
    """Format the primary alert cleanly for compact widgets, with a count suffix."""
    if not alerts:
        return ""
    primary = alerts[0]
    extra = len(alerts) - 1
    suffix = f" (+{extra} more)" if extra > 0 else ""
    return f"{primary.summary}{suffix}"
