"""Parse time/filament estimates from OrcaSlicer-produced .3mf files."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass

from bambu_cli.constants import SLICE_INFO_MAX_READ_BYTES
from bambu_cli.logging_utils import logger
from bambu_cli.mesh import plate_number

_MAX_SECONDS = 2592000  # 30 days
_MAX_GRAMS = 10000.0

GCODE_READ_BYTES = 65536  # 64 KB
SLICE_INFO_READ_BYTES = SLICE_INFO_MAX_READ_BYTES  # 64 KB safety limit for XML config (Zip Bomb protection)


@dataclass(frozen=True)
class Estimate:
    seconds: int | None
    grams: float | None


def sliced_plates(path: str) -> list[int]:
    """Plate numbers that have sliced G-code in a .3mf (``Metadata/plate_<n>.gcode``).

    Sorted ascending; ``[]`` for an unsliced project, an unreadable file, or
    anything that is not a zip. Never raises.
    """
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
    except Exception:  # noqa: BLE001 -- a probe: "no sliced plates" is the safe answer
        return []
    plates = set()
    for name in names:
        number = plate_number(name)
        if number is not None:
            plates.add(number)
    return sorted(plates)


def _parse_slice_info(xml_text: str, plate: int | None = None) -> tuple[int | None, float | None]:
    """Parse prediction (seconds) and weight (grams) from slice_info.config XML.

    Uses xml.etree.ElementTree to parse bounded metadata XML from .3mf packages.
    Rejects any XML containing DTD or entity declarations (entity bomb protection).
    A multi-plate project has one ``<plate>`` element per plate: the estimate is
    for ``plate`` (by its ``index`` metadata) or, when None, the first plate.
    It used to be whichever plate came last.
    """
    upper = xml_text.upper()
    if "<!ENTITY" in upper or "<!DOCTYPE" in upper:
        return None, None

    try:
        root = ET.fromstring(xml_text)  # nosec: B314 # local file produced by OrcaSlicer, not network input
    except ET.ParseError:
        return None, None

    scope = root
    plate_elems = list(root.iter("plate"))
    if plate_elems:
        scope = plate_elems[0]
        if plate is not None:
            for elem in plate_elems:
                index = next((m.get("value") for m in elem.iter("metadata") if m.get("key") == "index"), None)
                if index is not None and index.strip() == str(plate):
                    scope = elem
                    break
            else:
                return None, None

    seconds: int | None = None
    grams: float | None = None

    for elem in scope.iter("metadata"):
        key = elem.get("key", "")
        value = elem.get("value", "")
        if key == "prediction":
            try:
                v = int(value)
                if 0 < v <= _MAX_SECONDS:
                    seconds = v
            except (ValueError, TypeError):
                pass
        elif key == "weight":
            try:
                v_f = float(value)
                if 0 < v_f <= _MAX_GRAMS:
                    grams = v_f
            except (ValueError, TypeError):
                pass

    return seconds, grams


_TIME_PATTERN = re.compile(r"^(?:(\d{1,9})d\s*)?(?:(\d{1,9})h\s*)?(?:(\d{1,9})m\s*)?(?:(\d{1,9})s)?$")


def _parse_gcode_time(text: str) -> int | None:
    """Convert a gcode time string like '1d 2h 3m 4s' or '1h 42m 15s' to total seconds."""
    m = _TIME_PATTERN.match(text.strip())
    if not m or not any(m.groups()):
        return None
    days = int(m.group(1) or 0)
    hours = int(m.group(2) or 0)
    minutes = int(m.group(3) or 0)
    secs = int(m.group(4) or 0)
    total = days * 86400 + hours * 3600 + minutes * 60 + secs
    if 0 < total <= _MAX_SECONDS:
        return total
    return None


def _gcode_member_sort_key(member_name: str) -> tuple[int, int, str]:
    norm = member_name.replace("\\", "/")
    number = plate_number(norm)
    if number is not None:
        return (0, number, norm)
    return (1, 0, norm)


def _parse_gcode_header(gcode_bytes: bytes) -> tuple[int | None, float | None]:
    """Parse estimates from the first 64 KB of a gcode file."""
    text = gcode_bytes[:GCODE_READ_BYTES].decode("utf-8", errors="replace")
    seconds: int | None = None
    grams: float | None = None

    for line in text.splitlines():
        if seconds is None and line.startswith("; model printing time:"):
            time_str = line.split(":", 1)[1].split(";", 1)[0].strip()
            seconds = _parse_gcode_time(time_str)
        elif grams is None and line.startswith("; total filament weight [g] :"):
            weight_str = line.split(":", 1)[1].strip()
            try:
                parts = [float(p.strip()) for p in weight_str.split(",")]
                if all(math.isfinite(p) and p >= 0 for p in parts):
                    total = sum(parts)
                    if math.isfinite(total) and 0 < total <= _MAX_GRAMS:
                        grams = total
            except (ValueError, TypeError):
                pass
        if seconds is not None and grams is not None:
            break

    return seconds, grams


def read_3mf_estimate(path: str, plate: int | None = None) -> Estimate:
    """Parse time/filament estimate from a .3mf file.

    Returns Estimate(None, None) on any failure — never raises.
    Primary source: Metadata/slice_info.config (XML).
    Fallback: Metadata/plate_N.gcode header comments (first 64 KB).
    """
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()

            # Primary: Metadata/slice_info.config
            slice_info_name: str | None = None
            gcode_members: list[str] = []

            for n in names:
                norm = n.replace("\\", "/")
                if norm == "Metadata/slice_info.config":
                    slice_info_name = n
                elif norm.startswith("Metadata/") and norm.endswith(".gcode") and norm.count("/") == 1:
                    gcode_members.append(n)

            if slice_info_name is not None:
                info = zf.getinfo(slice_info_name)
                # Security: Enforce size limit to prevent memory exhaustion / Zip Bomb DoS on untrusted .3mf files
                if info.file_size <= SLICE_INFO_READ_BYTES:
                    with zf.open(slice_info_name) as fh:
                        xml_bytes = fh.read(SLICE_INFO_READ_BYTES)
                    xml_text = xml_bytes.decode("utf-8", errors="replace")
                    seconds, grams = _parse_slice_info(xml_text, plate)
                    if seconds is not None or grams is not None:
                        return Estimate(seconds, grams)
                else:
                    # Skipping the primary source is a real (if recoverable)
                    # degradation, not a non-event: say so rather than silently
                    # reporting whatever the gcode fallback happens to find.
                    logger.debug(
                        f"slice_info.config is {info.file_size} bytes, over the "
                        f"{SLICE_INFO_READ_BYTES}-byte cap; falling back to the gcode header"
                    )
                # slice_info.config was present but yielded nothing usable
                # (malformed XML, or only implausible values).  Fall through to
                # the gcode header rather than reporting "unknown" -- a truncated
                # config next to a perfectly readable gcode header is exactly the
                # case the fallback exists for.

            # Fallback: gcode members under Metadata/, in plate order.  Keep
            # trying later plates if an earlier one carries no usable header.
            if plate is not None:
                gcode_members = [n for n in gcode_members if plate_number(n) == plate]
            if gcode_members:
                gcode_members.sort(key=_gcode_member_sort_key)
                for n in gcode_members:
                    # Read only the header window; a real plate gcode can be tens of MB.
                    with zf.open(n) as fh:
                        gcode_bytes = fh.read(GCODE_READ_BYTES)
                    seconds, grams = _parse_gcode_header(gcode_bytes)
                    if seconds is not None or grams is not None:
                        return Estimate(seconds, grams)

    except Exception:  # noqa: BLE001 — never raise, degrade gracefully
        pass

    return Estimate(None, None)


def format_estimate(est: Estimate) -> str:
    """Return a human-readable string for an Estimate.

    Examples: '1h 42m, ~13 g', '2d 3h 05m', '42m', '<1m', '<1 g', 'estimate unavailable'.
    A missing value is left out; a small one is never shown as zero.
    """
    parts: list[str] = []

    if est.seconds is not None:
        d, rest = divmod(est.seconds, 86400)
        h, rest = divmod(rest, 3600)
        m = rest // 60
        if d > 0:
            parts.append(f"{d}d {h}h {m:02d}m")
        elif h > 0:
            parts.append(f"{h}h {m:02d}m")
        elif m > 0:
            parts.append(f"{m}m")
        else:
            parts.append("<1m")

    if est.grams is not None:
        parts.append("<1 g" if est.grams < 0.5 else f"~{est.grams:.0f} g")

    if not parts:
        return "estimate unavailable"

    return ", ".join(parts)
