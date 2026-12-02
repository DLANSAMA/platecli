"""Read a Bambu ``push_status`` report the same way across firmware generations.

Two things moved in the 2025 firmware (H2 series, P2S, and updates to older
printers), as read by the open-source ha-bambulab and Bambuddy clients:

* Temperatures can arrive packed under ``device`` (low 16 bits current, high 16
  bits target) instead of as ``nozzle_temper`` / ``bed_temper``. platecli waits
  for those top-level keys before it trusts a snapshot, so a printer that only
  sends the packed form would never give a complete status.
* Bambu's authorization control can require every LAN command to be signed.
  Until the user turns on Developer Mode, such a printer still answers status
  queries but drops or refuses print starts, G-code and motion.

Both functions take the ``print`` object of a report and never raise: they run
on the MQTT network thread, where an escaping exception kills the loop.

Rank 10: stdlib only, imports nothing from the package.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

__all__ = [
    "AUTHORIZATION_CONTROL_FLAG3_BIT",
    "SIGNATURE_REQUIRED_FUN_BIT",
    "developer_mode",
    "normalize_report",
]

#: Set in the ``fun`` hex string when LAN commands must be signed (Developer
#: Mode off): ``3EC1AFFF9CFF`` off, ``3EC18FFF9CFF`` on.
SIGNATURE_REQUIRED_FUN_BIT = 0x20000000
#: Set in ``flag3`` (full frames only) by firmware whose ``fun`` is empty, when
#: authorization control is on. Developer Mode clears it.
AUTHORIZATION_CONTROL_FLAG3_BIT = 0x10


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _packed(value: Any) -> tuple[int, int] | None:
    """``(current, target)`` from a packed temperature, or ``None``."""
    packed = _int(value)
    if packed is None or packed < 0:
        return None
    return packed & 0xFFFF, (packed >> 16) & 0xFFFF


def _info_temp(device: Mapping, name: str) -> tuple[int, int] | None:
    part = device.get(name)
    info = part.get("info") if isinstance(part, Mapping) else None
    return _packed(info.get("temp")) if isinstance(info, Mapping) else None


def _active_nozzle_temp(device: Mapping) -> tuple[int, int] | None:
    extruder = device.get("extruder")
    if not isinstance(extruder, Mapping):
        return None
    entries = extruder.get("info")
    if not isinstance(entries, list):
        return None
    by_id = {
        _int(entry.get("id")): entry
        for entry in entries
        if isinstance(entry, Mapping) and _int(entry.get("id")) is not None
    }
    state = _int(extruder.get("state"))
    if state is None:
        # Nothing says which nozzle is active: only a single entry is safe.
        entry = entries[0] if len(entries) == 1 and isinstance(entries[0], Mapping) else None
    else:
        # Low 4 bits: how many extruders; the next 4: which one is active. An
        # active id that is not listed gives no reading: id 0 may be the idle
        # nozzle of a dual-nozzle printer.
        entry = by_id.get((state >> 4) & 0xF)
    return _packed(entry.get("temp")) if entry is not None else None


def normalize_report(report: Any) -> Any:
    """``report`` with the top-level temperature keys filled in from ``device``.

    Only adds a key the report lacks; a value the printer sent itself always
    wins. Also unpacks a ``chamber_temper`` that arrives as
    ``target * 65536 + current``. Returns a new dict when it changes anything,
    else ``report`` itself (non-dicts pass through untouched).
    """
    if not isinstance(report, dict):
        return report
    derived: dict[str, Any] = {}
    device = report.get("device")
    if isinstance(device, Mapping):
        for (current_key, target_key), reading in (
            (("nozzle_temper", "nozzle_target_temper"), _active_nozzle_temp(device)),
            (("bed_temper", "bed_target_temper"), _info_temp(device, "bed")),
            (("chamber_temper", None), _info_temp(device, "ctc")),
        ):
            if reading is None:
                continue
            derived[current_key] = reading[0]
            if target_key is not None:
                derived[target_key] = reading[1]
    added = {key: value for key, value in derived.items() if key not in report}
    chamber_raw = _int(report.get("chamber_temper"))
    if chamber_raw is not None and chamber_raw > 0xFFFF:
        # H2 firmware can pack the chamber reading as target * 65536 + current.
        added["chamber_temper"] = chamber_raw & 0xFFFF
    if not added:
        return report
    merged = dict(report)
    merged.update(added)
    return merged


def developer_mode(report: Any) -> bool | None:
    """Whether the printer accepts platecli's unsigned LAN commands.

    ``False``: authorization control requires signed commands (Developer Mode
    is off); status still works, but print starts and controls are refused or
    silently dropped. ``True``: it accepts them (Developer Mode is on, or the
    firmware predates authorization control). ``None``: the report does not
    say, as with firmware that sends neither ``fun`` nor ``flag3``.
    ``fun`` wins whenever the printer sends a non-empty one.
    """
    if not isinstance(report, Mapping):
        return None
    fun = report.get("fun")
    if isinstance(fun, str) and fun.strip():
        try:
            value = int(fun.strip(), 16)
        except ValueError:
            return None
        return not value & SIGNATURE_REQUIRED_FUN_BIT
    flag3 = _int(report.get("flag3"))
    if flag3 is not None:
        return not flag3 & AUTHORIZATION_CONTROL_FLAG3_BIT
    return None
