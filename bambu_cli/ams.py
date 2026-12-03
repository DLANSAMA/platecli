"""Parse the AMS (Automatic Material System) block from a printer status payload.

The printer reports AMS state inside the MQTT ``print`` payload under ``ams``.
That structure is verbose, string-heavy, and hardware-shaped. This module
normalizes it into a compact form an agent can use to reason about what
filament is loaded where and to build a correct ``--ams-mapping`` argument.
"""

import math

# Bambu firmware reports two sentinel values in ``tray_now`` that are not AMS
# slot indices. They are distinct states and must not be conflated: 254 means
# the printer is feeding from the external spool (vt_tray), 255 means nothing
# is loaded at all.
EXTERNAL_SPOOL_TRAY_ID = 254
NOTHING_LOADED_TRAY_ID = 255


# An AMS HT reports as its own unit with id 128-135 and a single tray (id 0).
# While one of its trays feeds, ``tray_now`` holds the unit id itself rather
# than ``unit * 4 + slot``.
AMS_HT_FIRST_ID = 128
AMS_HT_LAST_ID = 135


def is_ams_ht(unit_id) -> bool:
    """True when ``unit_id`` is an AMS HT unit id (128-135)."""
    unit = _to_int(unit_id)
    return unit is not None and AMS_HT_FIRST_ID <= unit <= AMS_HT_LAST_ID


def unit_label(unit_id):
    """A unit's name: ``A``-``Z`` for ids 0-25, ``HT-A``-``HT-H`` for an AMS HT, else the number."""
    unit = _to_int(unit_id, default=0) or 0
    if 0 <= unit < 26:
        return chr(ord("A") + unit)
    if is_ams_ht(unit):
        return f"HT-{chr(ord('A') + unit - AMS_HT_FIRST_ID)}"
    return str(unit)


def tray_label(unit_id, slot):
    """The name Bambu Studio and the printer's screen give a tray: ``A1``-``A4``, ``B1``...

    Units are lettered from A and trays numbered from 1, so unit 1 slot 2 is
    ``B3``. An AMS HT unit (ids 128-135) has one tray, so its label is the unit
    label alone (``HT-A``). Any other id past Z falls back to the raw numbers,
    ``200·1``, rather than inventing a letter.
    """
    unit = _to_int(unit_id, default=0) or 0
    index = _to_int(slot, default=0) or 0
    if 0 <= unit < 26 or is_ams_ht(unit):
        if is_ams_ht(unit):
            return unit_label(unit)
        return f"{unit_label(unit)}{index + 1}"
    return f"{unit}·{index + 1}"


def _to_int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _to_float(value, default=None):
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return default
    # NaN/Infinity from a spoofed report are unknown, not a reading.
    return result if math.isfinite(result) else default


def _tray_type(raw):
    """Filament type as a non-empty string, else None (any other JSON type is junk)."""
    return raw if isinstance(raw, str) and raw else None


def _normalize_color(raw):
    """Return an ``RRGGBB`` hex string (alpha dropped) or None.

    The printer sends 8-digit ``RRGGBBAA``; agents and humans want the 6-digit
    web form.
    """
    if not isinstance(raw, str):
        return None
    hexpart = raw.strip().lstrip("#")
    if len(hexpart) >= 6:
        return hexpart[:6].upper()
    return None


def parse_ams(status):
    """Normalize the AMS section of a printer status payload.

    Returns ``None`` when the payload carries no AMS data and no external spool
    (printers without an AMS or loaded spool, or a simulated status).
    Otherwise returns::

        {
          "active_tray": <int|None>,   # absolute tray index currently loaded
          "units": [
            {"id": 0, "humidity": <int|None>, "temp": <float|None>,
             "trays": [
               {"slot": 0, "type": "PLA", "color": "F2F2F2",
                "remain": 80, "empty": False, "active": True},
               ...
             ]}
          ],
          "external_tray": {
            "slot": 254, "type": "PLA", "color": "FFFFFF",
            "remain": None, "empty": False, "active": False,
          } | None,
        }

    ``active`` marks the tray whose absolute index (``unit_id * 4 + slot``)
    matches ``tray_now``; a tray in an AMS HT unit (ids 128-135) is active when
    ``tray_now`` equals the unit id itself. ``remain`` is the reported percentage (may be -1 when
    the printer cannot measure it) or None when absent.
    """
    if not isinstance(status, dict):
        return None

    ams_block = status.get("ams")
    units_raw = ams_block.get("ams") if isinstance(ams_block, dict) else None

    # Resolve raw tray_now before sentinel normalization
    raw_tray_now = None
    if isinstance(ams_block, dict):
        raw_tray_now = _to_int(ams_block.get("tray_now"))
    if raw_tray_now is None:
        raw_tray_now = _to_int(status.get("tray_now"))

    # Resolve vt_tray (external spool / virtual tray)
    vt_tray_raw = status.get("vt_tray")
    if vt_tray_raw is None and isinstance(ams_block, dict):
        vt_tray_raw = ams_block.get("vt_tray")
    if vt_tray_raw is None and isinstance(status.get("print"), dict):
        vt_tray_raw = status["print"].get("vt_tray")

    external_tray = None
    if isinstance(vt_tray_raw, dict) and any(vt_tray_raw.values()):
        # _to_int returns `default` for missing AND unparseable input, so the
        # default alone covers every case -- no None check needed after it.
        vt_slot = _to_int(vt_tray_raw.get("id"), default=EXTERNAL_SPOOL_TRAY_ID)
        vt_type = _tray_type(vt_tray_raw.get("tray_type"))
        vt_color = _normalize_color(vt_tray_raw.get("tray_color"))
        vt_remain = _to_int(vt_tray_raw.get("remain"))
        # 254 and 255 are BOTH sentinels, but they do not mean the same thing:
        # 254 = printing from the external spool, 255 = nothing loaded at all.
        # Only 254 marks the external spool active. Treating 255 as active
        # showed a "▶" next to the external spool on an idle printer with no
        # filament loaded, and put a false active filament in `status --json`.
        is_vt_active = raw_tray_now == EXTERNAL_SPOOL_TRAY_ID
        external_tray = {
            "slot": vt_slot,
            "type": vt_type,
            "color": vt_color,
            "remain": vt_remain,
            "empty": not vt_type,
            "active": is_vt_active,
        }

    if (not isinstance(units_raw, list) or not units_raw) and external_tray is None:
        return None

    active_tray = raw_tray_now
    # Bambu firmware reports tray_now 254/255 as a sentinel for the external
    # spool / nothing loaded, not a real AMS slot index. Normalize those to None
    # so no tray is falsely marked active and consumers don't present an
    # external-spool state as an AMS detection.
    if active_tray in (EXTERNAL_SPOOL_TRAY_ID, NOTHING_LOADED_TRAY_ID):
        active_tray = None

    units = []
    if isinstance(units_raw, list):
        for unit_raw in units_raw:
            if not isinstance(unit_raw, dict):
                continue
            unit_id = _to_int(unit_raw.get("id"), default=0) or 0
            trays = []
            tray_list = unit_raw.get("tray")
            for tray_raw in tray_list if isinstance(tray_list, list) else []:
                if not isinstance(tray_raw, dict):
                    continue
                slot = _to_int(tray_raw.get("id"), default=0) or 0
                ftype = _tray_type(tray_raw.get("tray_type"))
                absolute = unit_id * 4 + slot
                trays.append(
                    {
                        "slot": slot,
                        "type": ftype,
                        "color": _normalize_color(tray_raw.get("tray_color")),
                        "remain": _to_int(tray_raw.get("remain")),
                        "empty": not ftype,
                        "active": active_tray is not None
                        and (active_tray == unit_id if is_ams_ht(unit_id) else absolute == active_tray),
                    }
                )
            units.append(
                {
                    "id": unit_id,
                    "humidity": _to_int(unit_raw.get("humidity")),
                    "temp": _to_float(unit_raw.get("temp")),
                    "trays": trays,
                }
            )
    return {"active_tray": active_tray, "units": units, "external_tray": external_tray}
