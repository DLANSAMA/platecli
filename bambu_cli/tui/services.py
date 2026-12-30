"""Thin sync adapters between the Textual view layer and the domain.

Screens and widgets hold *no* domain logic (plan §4.1 view/logic split): every
decision — how to reach the printer, how to normalize AMS data, how to describe
a failure — lives here in plain synchronous functions/dataclasses that are
unit-tested without a Textual pilot. The screens call these from thread workers
(``printer.status()`` blocks on a ``threading.Event``) and render the result.
"""

from __future__ import annotations

import argparse
import inspect
import math
import re
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Literal

from bambu_cli.fault_catalog import decode_report_alerts, format_compact_alert
from bambu_cli.textsafe import display_safe


@dataclass
class StatusSnapshot:
    """A normalized, view-ready printer status snapshot.

    ``ok`` is False when the fetch failed (printer unreachable, timeout, etc.);
    ``error`` then carries a short human message and ``raw``/``ams`` are empty.
    This dataclass is what the dashboard renders, so a failure is an ordinary
    value the UI shows inline — it never surfaces as an exception that could
    crash the app.
    """

    ok: bool
    raw: dict[str, Any] = field(default_factory=dict)
    ams: dict[str, Any] | None = None
    error: str | None = None

    @property
    def gcode_state(self) -> str:
        return str(self.raw.get("gcode_state") or "UNKNOWN").strip().upper() or "UNKNOWN"


def _call_printer_status(printer: Any, *, retries: int) -> Any:
    """Invoke ``printer.status(retries=retries)`` when accepted, else ``printer.status()``."""
    status_fn = printer.status
    try:
        sig = inspect.signature(status_fn)
    except (TypeError, ValueError):
        return status_fn()
    params = sig.parameters
    if "retries" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return status_fn(retries=retries)
    return status_fn()


class StatusService:
    """Fetch a normalized status snapshot from the configured/simulated printer.

    Holds one ``RuntimeContext`` / printer for the TUI lifetime and calls
    ``hold_mqtt()`` so dashboard and monitor refreshes reuse a single TLS
    session. ``close()`` releases it.

    NEVER raises: any failure (MQTT error, timeout, missing config) is
    captured into ``StatusSnapshot(ok=False, error=...)`` so the dashboard
    renders an inline "printer unreachable" state instead of crashing.
    """

    def __init__(self, ctx: Any = None) -> None:
        self._ctx = ctx
        self._printer: Any = None
        self._lock = threading.Lock()
        self._closed = False

    def get_printer(self, args: argparse.Namespace) -> Any:
        """Return the held printer instance, initializing and holding MQTT once."""
        from bambu_cli.context import RuntimeContext

        with self._lock:
            if self._closed:
                raise RuntimeError("Status service closed.")
            if self._printer is None:
                if self._ctx is None:
                    self._ctx = RuntimeContext.for_request(args)
                printer = self._ctx.printer()
                try:
                    printer.hold_mqtt()
                except Exception:
                    try:
                        printer.release_mqtt()
                    except Exception:  # noqa: BLE001 -- best-effort cleanup on failed hold
                        pass
                    raise
                self._printer = printer
            return self._printer

    def fetch(self, args: argparse.Namespace) -> StatusSnapshot:
        try:
            from bambu_cli.ams import parse_ams

            printer = self.get_printer(args)
            data = _call_printer_status(printer, retries=0)
            if not isinstance(data, dict) or not data:
                return StatusSnapshot(ok=False, error="Printer returned no status.")
            ams = parse_ams(data)
            return StatusSnapshot(ok=True, raw=data, ams=ams)
        except Exception as exc:  # noqa: BLE001 -- see class docstring: never crash the UI
            return StatusSnapshot(ok=False, error=_short_error(exc))

    def switch_profile(self, printer_name: str) -> None:
        """Switch the active printer profile and drop the held MQTT session.

        Acquires ``self._lock``, applies ``printer_name`` against the raw
        config, detaches ``_ctx`` / ``_printer`` so the next ``fetch()``
        lazily connects to the new printer, and releases ``self._lock`` before
        tearing down the old MQTT client via ``release_mqtt()``. Teardown
        errors on the old printer are suppressed so they do not abort the
        committed profile switch.
        """
        from bambu_cli.config import apply_config
        from bambu_cli.context import current_raw_config

        with self._lock:
            if self._closed:
                return
            apply_config(current_raw_config(), printer_name=printer_name)
            printer = self._printer
            self._printer = None
            self._ctx = None
        if printer is not None:
            try:
                printer.release_mqtt()
            except Exception:  # noqa: BLE001 -- old-printer teardown must not abort the committed switch
                pass

    def close(self) -> None:
        """Drop the held MQTT session. Safe to call twice or before any fetch."""
        with self._lock:
            self._closed = True
            printer = self._printer
            self._printer = None
        if printer is not None:
            try:
                printer.release_mqtt()
            except Exception:  # noqa: BLE001 -- teardown failure must not abort app cleanup
                pass


def _short_error(exc: Exception) -> str:
    """Render an exception as a single short line for the unreachable state."""
    message = str(exc).strip()
    if message:
        return message
    return f"Printer unreachable ({type(exc).__name__})."


def _prepare_error(exc: Exception) -> str:
    """Render a prepare-pipeline failure — never as a connectivity diagnosis.

    A message-less ``OSError`` out of the slicer is a prepare failure, not a
    printer that cannot be reached, so this does not share the status path's
    "Printer unreachable" fallback wording.
    """
    message = str(exc).strip()
    if message:
        return message
    return f"Preparing the model failed ({type(exc).__name__})."


# --- View models (pure; unit-tested without a pilot) -------------------------
#
# Everything the dashboard and monitor draw is decided here, from a snapshot,
# so the widgets only lay strings and numbers out. Printer-supplied strings pass
# through ``display_safe`` on the way in, and the widgets render them as
# ``Text`` (never as markup), so a filament called "PLA [matte]" or a file
# called "a[/b]c.gcode" is shown verbatim and cannot break a render.


@dataclass(frozen=True)
class StateBadge:
    """A printer state in words, plus the tone the view colours it with.

    Tones: ``active`` (printing), ``paused``, ``done``, ``error``, ``busy``
    (getting ready) and ``idle``.
    """

    label: str
    tone: str


_STATE_BADGES: dict[str, StateBadge] = {
    "RUNNING": StateBadge("Printing", "active"),
    "PAUSE": StateBadge("Paused", "paused"),
    "PREPARE": StateBadge("Preparing", "busy"),
    "SLICING": StateBadge("Slicing", "busy"),
    "INIT": StateBadge("Starting up", "busy"),
    "FINISH": StateBadge("Finished", "done"),
    "FAILED": StateBadge("Failed", "error"),
    "STOP": StateBadge("Stopped", "idle"),
    "IDLE": StateBadge("Idle", "idle"),
    "OFFLINE": StateBadge("Offline", "error"),
}
_OFFLINE = StateBadge("Offline", "error")
# States with a job percentage worth drawing. PREPARE reports 0% while it heats
# and levels, which would read as a stalled print.
_PROGRESS_STATES = frozenset({"RUNNING", "PAUSE", "FINISH", "FAILED"})


def _state_key(snapshot: StatusSnapshot) -> str:
    return str(snapshot.raw.get("gcode_state") or "").strip().upper()


def state_badge(snapshot: StatusSnapshot) -> StateBadge:
    """``RUNNING`` -> ``Printing`` and so on; a failed fetch is ``Offline``.

    An unrecognised state is shown title-cased rather than hidden, so a new
    firmware state is still visible, just not coloured.
    """
    if not snapshot.ok:
        return _OFFLINE
    key = _state_key(snapshot)
    if key in _STATE_BADGES:
        return _STATE_BADGES[key]
    return StateBadge(display_safe(key.title())[:24] or "Unknown", "idle")


def _number(value: Any) -> float | None:
    """A finite float, or None for anything else (a spoofed NaN included)."""
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _whole(value: Any) -> int | None:
    number = _number(value)
    return None if number is None else int(number)


def _within(value: float | None, low: float, high: float) -> float | None:
    """``value`` if it is a plausible reading, else None (a spoofed 1e308 is not one)."""
    return value if value is not None and low <= value <= high else None


# Readings outside these are reports nobody should be shown: no FDM heater
# reaches 1000 °C, and no print runs ten thousand hours or layers.
_TEMP_RANGE = (-50.0, 1000.0)
_MAX_LAYERS = 1_000_000


def format_remaining(minutes: Any) -> str:
    """Render ``mc_remaining_time`` (minutes) as ``1h 05m`` / ``42m`` / ``—``."""
    if isinstance(minutes, bool):
        return "—"
    try:
        total = int(minutes)
    except (TypeError, ValueError, OverflowError):
        return "—"
    if total < 0:
        return "—"
    hours, mins = divmod(total, 60)
    if hours:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


# Longer than this is a bogus report, not a real print; it gets no clock time.
_MAX_ETA_MINUTES = 14 * 24 * 60
# A running print reporting 0 minutes left is finishing only from here on.
_FINISHING_PERCENT = 90


def eta_clock(minutes: Any, now: datetime) -> str | None:
    """The wall-clock time a print ends, ``17:55``, or None when unknown.

    A finish on another day says which (``Tue 09:10``), so an overnight print
    is not mistaken for one ending this afternoon.
    """
    total = _whole(minutes)
    if total is None or total <= 0 or total > _MAX_ETA_MINUTES:
        return None
    done = now + timedelta(minutes=total)
    if done.date() == now.date():
        return done.strftime("%H:%M")
    return done.strftime("%a %H:%M")


def progress_percent(snapshot: StatusSnapshot) -> int:
    """Clamped 0-100 completion percentage for the progress bar."""
    if not snapshot.ok:
        return 0
    value = _whole(snapshot.raw.get("mc_percent", 0))
    if value is None:
        return 0
    return max(0, min(100, value))


_JOB_SUFFIXES = (".gcode.3mf", ".3mf", ".gcode")


def job_name(snapshot: StatusSnapshot) -> str:
    """The job's name: ``subtask_name``, else ``benchy`` for ``/sdcard/benchy.gcode.3mf``.

    ``subtask_name`` is a name and is shown whole; ``gcode_file`` is a path on
    the printer, so only its last part is the job. ``""`` when neither is set.
    """
    if not snapshot.ok:
        return ""
    raw = snapshot.raw
    name = display_safe(raw.get("subtask_name") or "").strip()
    if not name:
        name = display_safe(raw.get("gcode_file") or "").strip()
        name = name.replace("\\", "/").rsplit("/", 1)[-1]
    lowered = name.lower()
    for suffix in _JOB_SUFFIXES:
        if lowered.endswith(suffix) and len(name) > len(suffix):
            return name[: -len(suffix)]
    return name


# A real reading is "-48dBm"; anything much longer would push the state badge
# off an 80-column top bar.
_MAX_WIFI_CHARS = 12


def wifi_text(snapshot: StatusSnapshot) -> str | None:
    """``Wi-Fi -48 dBm`` from ``wifi_signal``, or None when not reported."""
    if not snapshot.ok:
        return None
    signal = display_safe(snapshot.raw.get("wifi_signal") or "").strip()
    if not signal:
        return None
    if len(signal) > _MAX_WIFI_CHARS:
        signal = signal[: _MAX_WIFI_CHARS - 1] + "…"
    if signal.endswith("dBm") and not signal.endswith(" dBm"):
        signal = signal[:-3] + " dBm"
    return f"Wi-Fi {signal}"


# --- AMS -----------------------------------------------------------------------

_HEX6 = re.compile(r"[0-9A-Fa-f]{6}")
_DARK_INK = "#000000"
_LIGHT_INK = "#FFFFFF"


def swatch_colors(color: Any) -> tuple[str, str] | None:
    """``("#0A6AC8", ink)`` for a reported filament colour, or None if it is not one.

    ``ink`` is the text colour that stays readable on that swatch: pure black
    on a light filament, pure white on a dark one (chosen by direct WCAG 2.2
    contrast ratio comparison, so yellow gets black text and blue gets white).
    """
    if not isinstance(color, str):
        return None
    hexpart = color.strip().lstrip("#")[:6]
    if not _HEX6.fullmatch(hexpart):
        return None

    def channel(offset: int) -> float:
        value = int(hexpart[offset : offset + 2], 16) / 255
        return value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4

    luminance = 0.2126 * channel(0) + 0.7152 * channel(2) + 0.0722 * channel(4)
    dark_contrast = (luminance + 0.05) / 0.05
    light_contrast = 1.05 / (luminance + 0.05)
    ink = _DARK_INK if dark_contrast >= light_contrast else _LIGHT_INK
    return f"#{hexpart.upper()}", ink


@dataclass(frozen=True)
class TrayView:
    """One AMS tray (or the external spool), ready to draw."""

    label: str
    material: str
    swatch: str | None
    ink: str
    remain: int | None
    active: bool
    empty: bool
    external: bool = False


@dataclass(frozen=True)
class AmsUnitView:
    """One AMS unit: its title, its sensor line, and its trays in slot order."""

    title: str
    detail: str
    trays: tuple[TrayView, ...]


@dataclass(frozen=True)
class AmsView:
    units: tuple[AmsUnitView, ...]
    external: TrayView | None

    @property
    def trays(self) -> tuple[TrayView, ...]:
        external = (self.external,) if self.external is not None else ()
        return tuple(tray for unit in self.units for tray in unit.trays) + external


def _remain(value: Any) -> int | None:
    """0-100, or None when the printer cannot measure it (it reports -1 then)."""
    number = _whole(value)
    if number is None or number < 0:
        return None
    return min(number, 100)


def _tray_view(tray: dict[str, Any], label: str, *, external: bool = False) -> TrayView:
    empty = bool(tray.get("empty"))
    colors = None if empty else swatch_colors(tray.get("color"))
    return TrayView(
        label=label,
        material="" if empty else (display_safe(tray.get("type")).strip() or "?"),
        swatch=colors[0] if colors else None,
        ink=colors[1] if colors else _LIGHT_INK,
        remain=None if empty else _remain(tray.get("remain")),
        active=bool(tray.get("active")),
        empty=empty,
        external=external,
    )


def _unit_detail(unit: dict[str, Any]) -> str:
    """``humidity 4 · 27 °C``. The humidity level is shown as reported, not judged."""
    parts = []
    humidity = _whole(unit.get("humidity"))
    if humidity is not None:
        parts.append(f"humidity {humidity}")
    temp = _number(unit.get("temp"))
    # An AMS lite has no temperature sensor and reports 0.
    if temp is not None and temp > 0:
        parts.append(f"{temp:.0f} °C")
    return " · ".join(parts)


def ams_view(snapshot: StatusSnapshot) -> AmsView | None:
    """The AMS units and external spool, or None when there is nothing to show."""
    if not snapshot.ok or not snapshot.ams:
        return None
    from bambu_cli.ams import tray_label, unit_label

    units = []
    # parse_ams only emits dicts, but this runs on the UI thread: a malformed
    # entry is skipped rather than allowed to raise mid-refresh.
    for unit in snapshot.ams.get("units") or []:
        if not isinstance(unit, dict):
            continue
        unit_id = unit.get("id", 0)
        trays = tuple(
            _tray_view(tray, tray_label(unit_id, tray.get("slot", 0)))
            for tray in unit.get("trays") or []
            if isinstance(tray, dict)
        )
        title = f"AMS {unit_label(unit_id)}"
        units.append(AmsUnitView(title=title, detail=_unit_detail(unit), trays=trays))
    raw_external = snapshot.ams.get("external_tray")
    external = _tray_view(raw_external, "Ext", external=True) if isinstance(raw_external, dict) else None
    if not units and external is None:
        return None
    return AmsView(units=tuple(units), external=external)


def feed_text(snapshot: StatusSnapshot) -> str | None:
    """``PETG from A2``: what the active tray holds, or None when none is active."""
    view = ams_view(snapshot)
    if view is None:
        return None
    for tray in view.trays:
        if tray.active and not tray.empty:
            where = "the external spool" if tray.external else tray.label
            return f"{tray.material} from {where}"
    return None


# --- Temperatures ------------------------------------------------------------


@dataclass(frozen=True)
class TempView:
    """A heater's reading and target, in words."""

    current: float | None
    target: float | None

    @property
    def value(self) -> str:
        return "—" if self.current is None else f"{self.current:.0f} °C"

    @property
    def changing(self) -> str | None:
        """``heating`` / ``cooling`` while more than a few degrees off target, else None."""
        if not self.target or self.current is None:
            return None
        if self.current < self.target - _TEMP_SETTLED:
            return "heating"
        if self.current > self.target + _TEMP_SETTLED:
            return "cooling"
        return None

    @property
    def caption(self) -> str:
        """``heating to 220 °C`` / ``target 220 °C`` / ``heater off``."""
        if not self.target:
            return "heater off"
        target = f"{self.target:.0f} °C"
        changing = self.changing
        return f"{changing} to {target}" if changing else f"target {target}"


# Within this many degrees of the target a heater counts as there.
_TEMP_SETTLED = 3.0
HEATERS = (
    ("nozzle", "Nozzle", "nozzle_temper", "nozzle_target_temper", 300.0),
    ("bed", "Bed", "bed_temper", "bed_target_temper", 120.0),
)


def temp_view(snapshot: StatusSnapshot, current_key: str, target_key: str) -> TempView:
    if not snapshot.ok:
        return TempView(None, None)
    target = _within(_number(snapshot.raw.get(target_key)), *_TEMP_RANGE)
    current = _within(_number(snapshot.raw.get(current_key)), *_TEMP_RANGE)
    return TempView(current, target if target and target > 0 else None)


class TempHistory:
    """The last ``size`` readings of each heater, oldest first, for the sparklines.

    A failed fetch adds nothing, so a dropped connection leaves a gap in time,
    not a fake drop to zero.
    """

    def __init__(self, size: int = 120) -> None:
        self._series: dict[str, deque[float]] = {key: deque(maxlen=size) for key, *_ in HEATERS}

    def add(self, snapshot: StatusSnapshot) -> None:
        if not snapshot.ok:
            return
        for key, _title, current_key, _target_key, _scale in HEATERS:
            # Bounded like temp_view: one spoofed 1e308 would otherwise set the
            # sparkline's scale for the next ``size`` samples and flatten it.
            value = _within(_number(snapshot.raw.get(current_key)), *_TEMP_RANGE)
            if value is not None:
                self._series[key].append(value)

    def series(self, key: str) -> list[float]:
        return list(self._series.get(key, ()))


# --- The job hero --------------------------------------------------------------


@dataclass(frozen=True)
class JobView:
    """What the job panel says about the printer right now.

    ``percent`` is None when there is no progress worth drawing (idle, getting
    ready, offline); the panel then shows ``lines`` alone, the first as a
    headline. Otherwise it draws the percentage big and ``lines`` beside it.
    """

    badge: StateBadge
    name: str
    percent: int | None
    lines: tuple[str, ...]


def _layer_count(value: Any) -> int | None:
    count = _whole(value)
    return count if count is not None and 0 <= count <= _MAX_LAYERS else None


def _layer_text(raw: dict[str, Any]) -> str | None:
    layer = _layer_count(raw.get("layer_num"))
    total = _layer_count(raw.get("total_layer_num"))
    if not layer and not total:
        return None
    if total:
        return f"Layer {layer or 0} of {total}"
    return f"Layer {layer}"


def job_view(snapshot: StatusSnapshot, now: datetime) -> JobView:
    """Turn a snapshot into the job panel's percent and lines (pure; ``now`` injected)."""
    badge = state_badge(snapshot)
    if not snapshot.ok:
        reason = display_safe(snapshot.error).strip() or "No status came back."
        return JobView(badge, "", None, ("Can't reach the printer", reason))

    raw = snapshot.raw
    key = _state_key(snapshot)
    name = job_name(snapshot)
    feed = feed_text(snapshot)
    layer = _layer_text(raw)

    if key in _PROGRESS_STATES:
        remaining = _whole(raw.get("mc_remaining_time"))
        if remaining is not None and not 0 <= remaining <= _MAX_ETA_MINUTES:
            remaining = None
        if key == "RUNNING":
            if remaining is None:
                first = "Time left unknown"
            elif remaining == 0:
                # The printer also reports 0 minutes before its estimate is in,
                # at the start of a print; only near the end does 0 mean done.
                first = "Finishing up" if progress_percent(snapshot) >= _FINISHING_PERCENT else "Time left unknown"
            else:
                eta = eta_clock(remaining, now)
                first = f"{format_remaining(remaining)} left" + (f" · done about {eta}" if eta else "")
        elif key == "PAUSE":
            left = f" · {format_remaining(remaining)} left" if remaining and remaining > 0 else ""
            first = f"Paused{left}"
        elif key == "FINISH":
            first = "Finished"
        else:
            first = "This print failed"
        alerts = decode_report_alerts(raw)
        lines = [first]
        if layer:
            lines.append(layer)
        if key == "FAILED":
            if alerts:
                lines.append(display_safe(format_compact_alert(alerts)))
                if len(lines) < 3 and alerts[0].hint:
                    lines.append(display_safe(alerts[0].hint))
            else:
                lines.append("No fault code reported — check the printer screen")
        elif key == "PAUSE" and alerts:
            lines.append(display_safe(format_compact_alert(alerts)))
            if len(lines) < 3 and alerts[0].hint:
                lines.append(display_safe(alerts[0].hint))
        elif feed:
            lines.append(feed)
        return JobView(badge, name, progress_percent(snapshot), tuple(lines[:3]))

    if badge.tone == "busy":
        headline = {"SLICING": "Slicing on the printer", "INIT": "The printer is starting up"}.get(
            key, "Getting ready to print"
        )
        return JobView(badge, name, None, (headline, name or "Heating and checking the bed"))

    if key not in _STATE_BADGES:
        # A missing or new firmware state is not "ready": say what is known.
        headline = f"Printer state: {badge.label}" if key else "Waiting for the printer's state"
        return JobView(badge, "", None, (headline,))

    # An idle printer still reports the last job's file; naming the panel after
    # it would read as if that job were running.
    headline = "Print stopped" if key == "STOP" else "Ready for a print"
    detail = f"Loaded: {feed}" if feed else "Nothing loaded in the AMS"
    if snapshot.ams is None:
        detail = ""
    return JobView(badge, "", None, (headline, detail) if detail else (headline,))


def printer_descriptor() -> str:
    """``left-p1s · P1S · 192.168.1.21``, ``P1S · 192.168.1.23``, ``Simulated P1S``, or ``P1S · not set up``."""
    from bambu_cli.context import current_printer_name, current_settings, current_simulation

    settings = current_settings()
    model = display_safe(settings.printer_model).strip() or "Printer"
    name = display_safe(current_printer_name() or "").strip()
    if current_simulation():
        base = f"Simulated {model}"
    else:
        ip = display_safe(settings.printer_ip).strip()
        base = f"{model} · not set up" if (not ip or ip == "0.0.0.0") else f"{model} · {ip}"
    return f"{name} · {base}" if name else base


# --- Prepare pipeline -------------------------------------------------------


@dataclass
class PrepareResult:
    """The outcome of one prepare run (download → extract → slice → estimate).

    ``ok`` is False when the pipeline aborted; ``error`` then carries the
    ``BambuError`` message and ``rows`` is empty. ``state`` is always returned so
    the caller can clean up the temp workdir it owns (and, in a later phase,
    build the job namespace from it).
    """

    ok: bool
    state: Any
    rows: list[tuple[str, str]] = field(default_factory=list)
    model_path: str | None = None
    error: str | None = None
    cancelled: bool = False


def needs_fetch(source: str) -> bool:
    """True when ``source`` must be downloaded or unzipped before there is a model file to look at."""
    import os

    from bambu_cli.constants import ARCHIVE_DOWNLOAD_EXTENSIONS
    from bambu_cli.download import _is_http_url

    return _is_http_url(source) or os.path.splitext(source)[1].lower() in ARCHIVE_DOWNLOAD_EXTENSIONS


def carry_fetched_model(model_path: str, old_workdir: str, new_workdir: str) -> str | None:
    """Move a model fetched into ``old_workdir`` to ``new_workdir``; its new path, or None.

    A re-prepare starts in a fresh workdir (the old one, with its sliced
    output, is deleted), but the model it was fetched from need not be
    downloaded again. A model outside ``old_workdir`` (a local file) is
    never moved.
    """
    import os
    import shutil

    from bambu_cli.interactive.core import under_workdir

    if not under_workdir(model_path, old_workdir) or not os.path.isfile(model_path):
        return None
    target = os.path.join(new_workdir, os.path.basename(model_path))
    if os.path.abspath(model_path) == os.path.abspath(target):
        return target
    try:
        shutil.move(model_path, target)
    except shutil.SameFileError:
        return target
    except OSError:
        return None
    return target


@dataclass(frozen=True)
class FetchResult:
    """A model fetched for posing: ``model_path`` on success, ``error`` otherwise."""

    ok: bool
    model_path: str | None = None
    error: str | None = None
    cancelled: bool = False


def _file_stat_key(path: str) -> tuple[str, int, int] | None:
    """Return ``(realpath, size, mtime_ns)`` for ``path``, or None if it cannot be stat'd."""
    import os

    try:
        stat = os.stat(path)
        return (os.path.realpath(path), stat.st_size, stat.st_mtime_ns)
    except OSError:
        return None


def _is_step_path(path: str) -> bool:
    import os

    return os.path.splitext(path)[1].lower() in (".step", ".stp")


class PipelineService:
    """Run the wizard's prepare pipeline for the TUI, without any prompts.

    Sequencing (download → optional zip-extract → slice → estimate) is NOT
    reimplemented here: it is the shared ``interactive.core.run_prepare_pipeline``
    the ``plate go`` wizard runs, driven through the same injectable ``GoSteps``
    seam. This class turns a ``BambuError`` into a value the screen can render,
    since blocking calls run in a Textual thread worker where an escaping
    exception would kill the app.

    Workdir ownership: the caller may pass the ``workdir`` it created, and then
    owns deleting it (the screen does, so it can clean up even when the user
    leaves mid-run and the result is never delivered). Without one, a workdir is
    created here and the caller cleans it through ``cleanup``/``cleanup_workdir``.
    """

    def __init__(self, steps: Any = None, convert_step: Any = None) -> None:
        import threading

        self._steps = steps
        self._convert_step = convert_step
        # Single-entry caches keyed on (realpath, size, mtime_ns):
        # - _preview_cache holds the validated mesh without face ranking so the
        #   prepare screen's post-slice pose preview skips Analyzer.rank().
        # - _pose_cache holds the ranked LoadedPoseModel for OrientScreen,
        #   upgraded on demand from _preview_cache.
        # - _step_cache holds (key, stl_path, tmpdir) for the last converted
        #   STEP/STP file so prepare, preview, and OrientScreen convert once.
        self._preview_cache: tuple[tuple[str, int, int], Any] | None = None
        self._pose_cache: tuple[tuple[str, int, int], Any] | None = None
        self._step_cache: tuple[tuple[str, int, int], str, str] | None = None
        self._pose_lock = threading.Lock()

    def _get_steps(self) -> Any:
        if self._steps is not None:
            return self._steps
        from bambu_cli.interactive.core import GoSteps

        return GoSteps()

    def inspect_files(self, source: str) -> Any:
        """Return a :class:`FileCatalog` when *source* has >1 supported file, else ``None``. Never raises."""
        from bambu_cli.interactive.core import inspect_source_files

        try:
            return inspect_source_files(self._get_steps(), source)
        except Exception:  # noqa: BLE001 -- runs in a thread worker: never crash the UI
            return None

    def _invalidate_stale_caches(self, key: tuple[str, int, int] | None, *, path: str | None = None) -> None:
        """Drop cached entries that no longer match ``key`` and remove any stale STEP temp dir."""
        import os
        import shutil

        stale_step_dir: str | None = None
        real_path = os.path.realpath(path) if path is not None and key is None else None
        with self._pose_lock:
            if key is not None:
                if self._preview_cache is not None and self._preview_cache[0] != key:
                    self._preview_cache = None
                if self._pose_cache is not None and self._pose_cache[0] != key:
                    self._pose_cache = None
                if self._step_cache is not None and self._step_cache[0] != key:
                    stale_step_dir = self._step_cache[2]
                    self._step_cache = None
            elif real_path is not None:
                if self._preview_cache is not None and self._preview_cache[0][0] == real_path:
                    self._preview_cache = None
                if self._pose_cache is not None and self._pose_cache[0][0] == real_path:
                    self._pose_cache = None
                if self._step_cache is not None and self._step_cache[0][0] == real_path:
                    stale_step_dir = self._step_cache[2]
                    self._step_cache = None
        if stale_step_dir:
            shutil.rmtree(stale_step_dir, ignore_errors=True)

    def _ensure_step_stl(self, path: str) -> tuple[str | None, str | None, str | None]:
        """Return ``(stl_path, error, uncached_dir)`` for a STEP/STP file, reusing the cache when unchanged.

        When ``uncached_dir`` is not None (only when ``path`` could not be
        stat'd), the caller owns deleting that directory once done.
        """
        import os
        import shutil

        key = _file_stat_key(path)
        self._invalidate_stale_caches(key, path=path)

        stale_dir: str | None = None
        if key is not None:
            with self._pose_lock:
                cached = self._step_cache
                if cached is not None and cached[0] == key:
                    if os.path.isfile(cached[1]):
                        return cached[1], None, None
                    stale_dir = cached[2]
                    self._step_cache = None
        if stale_dir:
            shutil.rmtree(stale_dir, ignore_errors=True)

        converted, ok = self._step_converter()(path)
        if not ok or not converted:
            return None, "Converting the STEP file failed; it can still be sliced as it is.", None

        converted_dir = os.path.dirname(converted)
        if key is None:
            return converted, None, converted_dir

        dir_to_remove: str | None = None
        result_path = converted
        with self._pose_lock:
            existing = self._step_cache
            if existing is not None:
                if existing[0] == key and os.path.isfile(existing[1]):
                    result_path = existing[1]
                    if converted_dir != existing[2]:
                        dir_to_remove = converted_dir
                else:
                    if existing[2] != converted_dir:
                        dir_to_remove = existing[2]
                    self._step_cache = (key, converted, converted_dir)
            else:
                self._step_cache = (key, converted, converted_dir)
        if dir_to_remove:
            shutil.rmtree(dir_to_remove, ignore_errors=True)
        return result_path, None, None

    def prepare(
        self,
        args: argparse.Namespace,
        *,
        source: str,
        material: str,
        quality: str,
        supports: bool,
        overrides: Any = None,
        workdir: str | None = None,
        detected_material: str | None = None,
        detected_slot: int | None = None,
        selected_ams_slot: int | None = None,
        selected_ams_material: str | None = None,
        selected_external_spool: bool = False,
        orientation: Any = None,
        model_path: str | None = None,
        selected_file: str | None = None,
        control: Any = None,
    ) -> PrepareResult:
        """Download/slice ``source`` with the chosen presets and preview it.

        Never raises: any failure from the pipeline (bad download, slicer
        failure, unexpected OSError) comes back as
        ``PrepareResult(ok=False, error=...)`` with the workdir cleaned up —
        unless ``model_path`` names a model already fetched into ``workdir``
        (a re-slice in a new pose), which is kept so the next try needs no
        second download.
        """
        import os
        import shutil

        from bambu_cli.constants import EXIT_COMMAND_ERROR
        from bambu_cli.context import current_settings
        from bambu_cli.errors import BambuError, abort
        from bambu_cli.interactive.core import (
            WizardState,
            cleanup_workdir,
            fetch_model,
            make_workdir,
            preview_rows,
            slice_fetched_model,
            slicer_preflight_problem,
            under_workdir,
        )
        from bambu_cli.operation import OperationCancelled

        state = WizardState(
            source=source,
            material=material,
            quality=quality,
            supports=supports,
            detected_ams_material=detected_material,
            detected_ams_slot=detected_slot,
            selected_file=selected_file,
            selected_ams_slot=selected_ams_slot,
            selected_ams_material=selected_ams_material,
            selected_external_spool=selected_external_spool,
        )
        if overrides is not None:
            state.overrides = overrides
        state.orientation = orientation
        # The prepare screen draws the pose itself; a picture written to
        # stderr would land in Textual's capture, not on screen.
        state.orient_preview = False
        state.workdir = workdir if workdir is not None else make_workdir(prefix="bambu-tui-")
        keep_fetched = model_path is not None and workdir is not None and under_workdir(model_path, workdir)
        uncached_dir: str | None = None
        try:
            if control is not None:
                control.check_cancelled()
            steps = self._get_steps()
            if model_path is None:
                model_path = fetch_model(steps, state, state.workdir, control=control)
            if control is not None:
                control.check_cancelled()
            self._invalidate_stale_caches(_file_stat_key(model_path), path=model_path)
            converted_step_stl: str | None = None
            if (
                _is_step_path(model_path)
                and os.path.isfile(model_path)
                and not slicer_preflight_problem(current_settings())
            ):
                if control is not None:
                    control.check_cancelled()
                    control.report("Converting STEP", None, os.path.basename(model_path))
                converted_step_stl, _step_err, uncached_dir = self._ensure_step_stl(model_path)
                if not converted_step_stl:
                    abort(
                        "STEP/STP conversion failed.",
                        exit_code=EXIT_COMMAND_ERROR,
                        failed_step="convert",
                    )
            if control is not None:
                control.check_cancelled()
            model_path = slice_fetched_model(
                steps,
                state,
                state.workdir,
                model_path,
                converted_step_stl=converted_step_stl,
                control=control,
            )
            rows = preview_rows(state, model_path)
        except OperationCancelled:
            if not keep_fetched:
                cleanup_workdir(state)
            return PrepareResult(ok=False, state=state, error="Cancelled.", cancelled=True)
        except BambuError as exc:
            if not keep_fetched:
                cleanup_workdir(state)
            return PrepareResult(ok=False, state=state, error=str(exc) or "Preparing the model failed.")
        except Exception as exc:  # noqa: BLE001 -- see docstring: a worker must never crash the UI
            # The pipeline is supposed to speak BambuError, but this runs in a
            # Textual thread worker: an unexpected OSError from a collaborator
            # must still surface as an inline message with the workdir cleaned up.
            if not keep_fetched:
                cleanup_workdir(state)
            return PrepareResult(ok=False, state=state, error=_prepare_error(exc))
        finally:
            if uncached_dir:
                shutil.rmtree(uncached_dir, ignore_errors=True)
        return PrepareResult(ok=True, state=state, rows=rows, model_path=model_path)

    def fetch(
        self,
        args: argparse.Namespace,
        *,
        source: str,
        workdir: str,
        selected_file: str | None = None,
        control: Any = None,
    ) -> FetchResult:
        """Download (and unzip) ``source`` into ``workdir`` without slicing, so it can be posed first.

        Never raises. A failure leaves ``workdir`` for the caller, who owns it.
        """
        from bambu_cli.errors import BambuError
        from bambu_cli.interactive.core import WizardState, fetch_model
        from bambu_cli.operation import OperationCancelled

        try:
            return FetchResult(
                ok=True,
                model_path=fetch_model(
                    self._get_steps(),
                    WizardState(source=source, selected_file=selected_file),
                    workdir,
                    control=control,
                ),
            )
        except OperationCancelled:
            return FetchResult(ok=False, error="Cancelled.", cancelled=True)
        except BambuError as exc:
            return FetchResult(ok=False, error=str(exc) or "Fetching the model failed.")
        except Exception as exc:  # noqa: BLE001 -- runs in a thread worker: never crash the UI
            return FetchResult(ok=False, error=_prepare_error(exc))

    def _load_preview_model(self, path: str) -> tuple[Any, str | None]:
        """Read and validate ``path`` without face ranking: ``(LoadedPreviewModel, None)`` or ``(None, error)``; cached.

        A STEP file is converted to STL through the shared single-entry STEP
        cache so ``prepare``, ``load_preview_mesh``, and ``load_pose_model``
        convert each unchanged STEP file at most once. Never raises.
        """
        import os
        import shutil
        from dataclasses import replace

        from bambu_cli.mesh import MeshError
        from bambu_cli.textsafe import display_safe
        from bambu_cli.tui.orient_model import load_preview_model

        key = _file_stat_key(path)
        self._invalidate_stale_caches(key, path=path)

        if key is not None:
            with self._pose_lock:
                cached = self._preview_cache
            if cached is not None and cached[0] == key:
                return cached[1], None

        uncached_dir: str | None = None
        try:
            is_step = _is_step_path(path)
            load_path = path
            if is_step:
                converted, error, uncached_dir = self._ensure_step_stl(path)
                if error is not None or not converted:
                    return None, error or "Converting the STEP file failed; it can still be sliced as it is."
                load_path = converted
            preview = load_preview_model(load_path)
            if is_step:
                # Name it after the user's file, not the temporary STL.
                preview = replace(preview, name=display_safe(os.path.basename(path)))
            if key is not None:
                with self._pose_lock:
                    self._preview_cache = (key, preview)
                    if self._pose_cache is not None and self._pose_cache[0] != key:
                        self._pose_cache = None
            return preview, None
        except MeshError as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001 -- runs in a thread worker: never crash the UI
            return None, _prepare_error(exc)
        finally:
            if uncached_dir:
                shutil.rmtree(uncached_dir, ignore_errors=True)

    def load_preview_mesh(self, path: str) -> tuple[Any, str | None]:
        """Read and validate ``path`` for preview drawing without ranking faces: ``(Mesh, None)`` or ``(None, error)``. Never raises."""
        preview, error = self._load_preview_model(path)
        if preview is None:
            return None, error
        return preview.mesh, None

    def load_pose_model(self, path: str) -> tuple[Any, str | None]:
        """Read and rank ``path`` for posing: ``(model, None)`` or ``(None, why not)``; cached. Never raises."""
        from bambu_cli.mesh import MeshError
        from bambu_cli.tui.orient_model import analyze_pose_model

        key = _file_stat_key(path)
        self._invalidate_stale_caches(key, path=path)

        if key is not None:
            with self._pose_lock:
                cached = self._pose_cache
            if cached is not None and cached[0] == key:
                return cached[1], None

        preview, error = self._load_preview_model(path)
        if preview is None:
            return None, error

        try:
            loaded = analyze_pose_model(preview)
        except MeshError as exc:
            return None, str(exc)
        except Exception as exc:  # noqa: BLE001 -- runs in a thread worker: never crash the UI
            return None, _prepare_error(exc)

        if key is not None:
            with self._pose_lock:
                self._pose_cache = (key, loaded)
        return loaded, None

    def _step_converter(self) -> Any:
        if self._convert_step is not None:
            return self._convert_step
        from bambu_cli.slicer.step_convert import _convert_step_to_stl

        return _convert_step_to_stl

    def close(self) -> None:
        """Clear cached models and delete any cached STEP conversion directory. Idempotent."""
        import shutil

        with self._pose_lock:
            self._preview_cache = None
            self._pose_cache = None
            step_entry = self._step_cache
            self._step_cache = None
        if step_entry is not None:
            shutil.rmtree(step_entry[2], ignore_errors=True)

    def cleanup(self, state: Any) -> None:
        """Delete the temp workdir a prepare run created (safe to call twice)."""
        from bambu_cli.interactive.core import cleanup_workdir

        if state is not None:
            cleanup_workdir(state)

    def cleanup_workdir(self, workdir: str | None) -> None:
        """Delete a temp workdir by path (safe when it is already gone)."""
        from bambu_cli.interactive.core import WizardState, cleanup_workdir

        if workdir:
            cleanup_workdir(WizardState(workdir=workdir))


# --- Live job monitoring ----------------------------------------------------


def terminal_gcode_states() -> frozenset[str]:
    """The gcode_state values that end a print watch.

    Imported from ``protocols.mqtt`` (lazily, so the TUI import path does not
    pull the MQTT stack in eagerly) rather than re-listed here: the TUI monitor
    must stop on exactly the set ``mqtt.monitor_status`` stops on.
    """
    from bambu_cli.protocols.mqtt import TERMINAL_GCODE_STATES

    return TERMINAL_GCODE_STATES


class MonitorService:
    """Poll printer status for a running job until it reaches a terminal state.

    A thin adapter over the same status provider the dashboard uses (so failures
    arrive as ``StatusSnapshot(ok=False)`` and never as exceptions). The loop
    itself lives in the screen's cancellable thread worker; this class only
    answers "what is the state now" and "is that state terminal", which keeps
    both decisions unit-testable without a pilot.
    """

    def __init__(self, status_provider: Any = None) -> None:
        self._status_provider = status_provider
        self._owns_provider = False
        self._lock = threading.Lock()

    def _provider(self) -> Any:
        with self._lock:
            if self._status_provider is None:
                self._status_provider = StatusService()
                self._owns_provider = True
            return self._status_provider

    def poll(self, args: argparse.Namespace) -> StatusSnapshot:
        return self._provider().fetch(args)

    def close(self) -> None:
        """Close the internally created status provider, if owned. Idempotent."""
        with self._lock:
            if not self._owns_provider:
                return
            provider = self._status_provider
            self._status_provider = None
            self._owns_provider = False
        closer = getattr(provider, "close", None)
        if callable(closer):
            closer()

    def is_terminal(self, snapshot: StatusSnapshot) -> bool:
        """True when the job is over — an unreadable status is never terminal."""
        if not snapshot.ok:
            return False
        return str(snapshot.gcode_state).strip().upper() in terminal_gcode_states()


WatchPhase = Literal["waiting_for_start", "active", "finished", "start_timed_out"]

DEFAULT_STARTUP_GRACE_POLLS = 10
# States a printer commonly still reports right after a print command is sent,
# before transitioning into PREPARE / INIT / RUNNING.
_STALE_START_STATES = frozenset({"IDLE", "FINISH"})


@dataclass
class MonitorWatchState:
    """Pure state machine for watching a print job through startup grace.

    When launched right after starting a print (``expect_start=True``), the
    printer often still reports ``IDLE`` or ``FINISH`` for a few polls before
    switching to ``PREPARE``/``INIT``/``RUNNING``. Those stale pre-start states
    are tolerated up to ``startup_grace_polls`` polls; once any active state is
    observed, normal terminal detection via ``terminal_gcode_states()`` takes
    over. If the grace limit is reached without seeing an active state, the
    watch stops in ``start_timed_out`` instead of claiming the job finished.

    Manual monitor launches (``expect_start=False``) begin in ``active``, so an
    already-terminal state stops immediately on the first poll.
    """

    expect_start: bool = False
    startup_grace_polls: int = DEFAULT_STARTUP_GRACE_POLLS
    phase: WatchPhase = field(init=False)
    stale_polls: int = field(default=0, init=False)

    def __post_init__(self) -> None:
        self.phase = "waiting_for_start" if self.expect_start else "active"

    @property
    def stopped(self) -> bool:
        return self.phase in ("finished", "start_timed_out")

    def observe(self, snapshot: StatusSnapshot) -> WatchPhase:
        """Advance the watch state with one snapshot and return the new phase."""
        if not snapshot.ok:
            return self.phase

        state = str(snapshot.gcode_state).strip().upper()
        terminal = state in terminal_gcode_states()
        if self.phase == "waiting_for_start":
            if not terminal:
                self.phase = "active"
                return self.phase
            if state in _STALE_START_STATES:
                self.stale_polls += 1
                if self.stale_polls >= max(1, self.startup_grace_polls):
                    self.phase = "start_timed_out"
                return self.phase
            # FAILED / STOP are never stale pre-start states.
            self.phase = "finished"
            return self.phase

        if self.phase == "active":
            if terminal:
                self.phase = "finished"
            return self.phase

        return self.phase

    def reset_for_refresh(self) -> None:
        """Resume polling on manual refresh after the watch has stopped."""
        if self.phase == "start_timed_out":
            self.phase = "waiting_for_start"
            self.stale_polls = 0
        elif self.phase == "finished":
            self.phase = "active"


# --- Device control (pause, resume, stop, chamber light) --------------------

ControlAction = Literal["pause", "resume", "stop", "light"]
LightMode = Literal["on", "off"]

ACTIVE_JOB_STATES = frozenset({"RUNNING", "PREPARE", "SLICING", "INIT"})
PAUSED_JOB_STATES = frozenset({"PAUSE"})
STOPPABLE_JOB_STATES = ACTIVE_JOB_STATES | PAUSED_JOB_STATES


@dataclass(frozen=True)
class ControlResult:
    """Structured outcome of a TUI device-control command (never raises)."""

    ok: bool
    action: ControlAction
    message: str
    light_mode: LightMode | None = None


def pause_or_resume_action(snapshot: StatusSnapshot | None) -> tuple[Literal["pause", "resume"] | None, str | None]:
    """Return ``('pause', None)`` / ``('resume', None)`` or ``(None, reason)``."""
    if snapshot is None:
        return None, "Waiting for printer status before pausing or resuming."
    if not snapshot.ok:
        return None, "Printer is offline — cannot pause or resume right now."
    state = _state_key(snapshot)
    if state in ACTIVE_JOB_STATES:
        return "pause", None
    if state in PAUSED_JOB_STATES:
        return "resume", None
    return None, "No active or paused print to pause or resume."


def can_stop_job(snapshot: StatusSnapshot | None) -> tuple[bool, str | None]:
    """Return ``(True, None)`` when a job can be stopped, else ``(False, reason)``."""
    if snapshot is None:
        return False, "Waiting for printer status before stopping."
    if not snapshot.ok:
        return False, "Printer is offline — cannot stop the print right now."
    if _state_key(snapshot) in STOPPABLE_JOB_STATES:
        return True, None
    return False, "No active or paused print to stop."


def _is_different_job(opened: StatusSnapshot, fresh: StatusSnapshot) -> bool:
    """True when ``fresh`` shows another print than ``opened``, or the same file restarted."""
    if job_name(opened) != job_name(fresh):
        return True
    # "0" and "" mean "not set" (every LAN print has task_id "0").
    for key in ("task_id", "subtask_id", "gcode_start_time"):
        before, after = (str(snap.raw.get(key) or "").strip() for snap in (opened, fresh))
        if before not in ("", "0") and after not in ("", "0") and before != after:
            return True
    if _state_key(opened) not in {"RUNNING", "PAUSE"}:
        # Counters may still be the previous job's while a print is prepared.
        return False
    if _state_key(fresh) not in {"RUNNING", "PAUSE"}:
        return True
    for key in ("mc_percent", "layer_num"):
        was, now = _whole(opened.raw.get(key)), _whole(fresh.raw.get(key))
        if was is not None and now is not None and now < was:
            return True
    return False


def control_refusal(
    action: Literal["pause", "resume", "stop"], opened: StatusSnapshot, fresh: StatusSnapshot
) -> str | None:
    """Why a confirmed ``action`` must not be sent now, or None when it still applies.

    ``opened`` is the status the dialog was opened on, ``fresh`` the status read
    after the user confirmed. Anything unknown is a refusal.
    """
    if not fresh.ok:
        return f"Could not re-check the printer. The {action} command was not sent."
    if action == "stop":
        allowed, reason = can_stop_job(fresh)
    else:
        current, reason = pause_or_resume_action(fresh)
        allowed = current == action
        if current is not None and not allowed:
            reason = "The print is already paused." if action == "pause" else "The print is already running."
    if not allowed:
        return f"{reason} The {action} command was not sent."
    if _is_different_job(opened, fresh):
        return f"The job changed while the dialog was open. The {action} command was not sent."
    return None


def chamber_light_mode(snapshot: StatusSnapshot | None) -> LightMode | None:
    """Read the chamber light mode from ``lights_report``, or None if absent."""
    if snapshot is None or not snapshot.ok or not isinstance(snapshot.raw, dict):
        return None
    report = snapshot.raw.get("lights_report")
    if not isinstance(report, list):
        return None
    for entry in report:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("node", "")).strip().lower() != "chamber_light":
            continue
        mode = str(entry.get("mode", "")).strip().lower()
        if mode == "on":
            return "on"
        if mode == "off":
            return "off"
    return None


def next_chamber_light_mode(snapshot: StatusSnapshot | None, fallback_last: LightMode | None) -> LightMode:
    """Choose the next chamber light mode from telemetry or session fallback."""
    current = chamber_light_mode(snapshot)
    if current == "on":
        return "off"
    if current == "off":
        return "on"
    return "off" if fallback_last == "on" else "on"


class DeviceControlService:
    """Send pause, resume, stop, and chamber-light commands over the held MQTT session.

    Reuses the printer held by ``StatusService`` when available so commands share
    the same TLS connection and serialize safely through ``MqttSession.send_command``.
    NEVER raises or calls ``abort()``: every failure is returned as a
    ``ControlResult(ok=False, ...)``.

    Pause, resume and stop take ``opened``, the snapshot the user was looking at
    when they asked. The printer is read again right before sending, and the
    command is withheld unless it still applies to that same job.
    """

    def __init__(self, status_provider: Any = None, *, ctx: Any = None) -> None:
        self._status_provider = status_provider
        self._ctx = ctx
        self._light_lock = threading.Lock()
        self._last_light_mode: LightMode | None = None

    def _get_printer(self, args: argparse.Namespace) -> Any:
        getter = getattr(self._status_provider, "get_printer", None)
        if callable(getter):
            return getter(args)
        if self._ctx is not None:
            return self._ctx.printer()
        from bambu_cli.context import RuntimeContext

        return RuntimeContext.for_request(args).printer()

    def _send(
        self,
        args: argparse.Namespace,
        *,
        action: ControlAction,
        payload: str,
        success_message: str,
        failure_message: str,
        light_mode: LightMode | None = None,
        opened: StatusSnapshot | None = None,
    ) -> ControlResult:
        try:
            printer = self._get_printer(args)
            if action != "light":
                refusal = self._recheck(printer, action, opened)
                if refusal is not None:
                    return ControlResult(ok=False, action=action, message=refusal)
            sent = printer.send_command(payload)
            if not sent:
                return ControlResult(ok=False, action=action, message=failure_message)
            return ControlResult(ok=True, action=action, message=success_message, light_mode=light_mode)
        except Exception as exc:  # noqa: BLE001 -- TUI control service must never crash the UI
            return ControlResult(ok=False, action=action, message=_short_error(exc))

    @staticmethod
    def _recheck(printer: Any, action: Literal["pause", "resume", "stop"], opened: StatusSnapshot | None) -> str | None:
        data = printer.status(retries=0, fresh=True)
        ok = isinstance(data, dict) and bool(data)
        fresh = StatusSnapshot(ok=ok, raw=data if ok else {})
        return control_refusal(action, opened or StatusSnapshot(ok=False), fresh)

    def pause(self, args: argparse.Namespace, opened: StatusSnapshot) -> ControlResult:
        from bambu_cli.commands.device import build_pause_payload

        return self._send(
            args,
            action="pause",
            payload=build_pause_payload(),
            success_message="Pause command sent.",
            failure_message="Failed to send pause command.",
            opened=opened,
        )

    def resume(self, args: argparse.Namespace, opened: StatusSnapshot) -> ControlResult:
        from bambu_cli.commands.device import build_resume_payload

        return self._send(
            args,
            action="resume",
            payload=build_resume_payload(),
            success_message="Resume command sent.",
            failure_message="Failed to send resume command.",
            opened=opened,
        )

    def stop(self, args: argparse.Namespace, opened: StatusSnapshot) -> ControlResult:
        from bambu_cli.commands.device import build_stop_payload

        return self._send(
            args,
            action="stop",
            payload=build_stop_payload(),
            success_message="Stop command sent.",
            failure_message="Failed to send stop command.",
            opened=opened,
        )

    def set_chamber_light(self, args: argparse.Namespace, mode: LightMode) -> ControlResult:
        from bambu_cli.commands.device import build_chamber_light_payload

        target: LightMode = "on" if mode == "on" else "off"
        result = self._send(
            args,
            action="light",
            payload=build_chamber_light_payload(target),
            success_message=f"Chamber light {target}: command sent.",
            failure_message="Failed to send light command.",
            light_mode=target,
        )
        if result.ok:
            with self._light_lock:
                self._last_light_mode = target
        return result

    def toggle_chamber_light(
        self,
        args: argparse.Namespace,
        snapshot: StatusSnapshot | None = None,
    ) -> ControlResult:
        with self._light_lock:
            fallback = self._last_light_mode
        target = next_chamber_light_mode(snapshot, fallback)
        return self.set_chamber_light(args, target)
