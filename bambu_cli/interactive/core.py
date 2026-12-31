"""Front-end-agnostic core shared by the ``plate go`` wizard and ``plate tui``.

Everything here is plain synchronous Python over plain data — no prompts, no
Textual, no printing. Both front-ends (the linear wizard in ``session.py`` and
the Textual screens in ``bambu_cli/tui/``) import these helpers instead of
duplicating the pipeline logic, so a fix lands in one place (plan §4.2).

Nothing in this module talks to the terminal: it validates a source, reads the
AMS, sequences download → extract → slice, builds the ``job`` namespace, and
computes the preview rows. Terminal conditions raise ``BambuError`` via
``abort`` — domain code never terminates the process itself (that lives only in
``cli.py``; CI greps for it).
"""

from __future__ import annotations

import argparse
import inspect
import os
import shutil
import sys
import tempfile
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from bambu_cli.ams import tray_label
from bambu_cli.constants import (
    ARCHIVE_DOWNLOAD_EXTENSIONS,
    DEFAULT_MAX_DOWNLOAD_MB,
    EXIT_FILE_ERROR,
    PRINT_READY_EXTENSIONS,
    SLICEABLE_EXTENSIONS,
)
from bambu_cli.errors import BambuError, abort
from bambu_cli.gcode_limits import FileFingerprint, HeaterSummary, inspect_archive_heaters
from bambu_cli.interactive.presets import parse_args_or_abort, preset_to_job_args
from bambu_cli.mesh.threemf import plate_number
from bambu_cli.model_sites import ModelSite, manual_download_prompt, model_site_for_url
from bambu_cli.operation import OperationCancelled, OperationControl, call_with_control
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.slicer.estimate import format_estimate, read_3mf_estimate
from bambu_cli.textsafe import display_safe
from bambu_cli.ziputil import ZIP_READ_ERRORS

MATERIAL_CHOICES = ["PLA", "PETG", "ABS", "TPU"]
MATERIAL_GUIDANCE = {
    "PLA": "easy, rigid, most models",
    "PETG": "tougher, slightly stringy",
    "ABS": "strong, needs an enclosure",
    "TPU": "flexible; print slow",
}
QUALITY_CHOICES = ["draft", "standard", "fine"]
QUALITY_GUIDANCE = {
    "draft": "fastest, visible layers",
    "standard": "the right default",
    "fine": "slowest, smoothest",
}
QUALITY_LAYER_HEIGHTS = {"draft": "0.28mm", "standard": "0.20mm", "fine": "0.12mm"}

SUPPORTED_SOURCE_EXTS = SLICEABLE_EXTENSIONS + PRINT_READY_EXTENSIONS + ARCHIVE_DOWNLOAD_EXTENSIONS

DETECTED_AMS_TAG = "(detected in AMS)"
PRESLICED_MATERIAL_LINE = "(pre-sliced — material settings not applied)"


@dataclass
class SliceOverrides:
    """Advanced slice settings collected by a front-end, in CLI vocabulary.

    Three buckets, mirroring the three ways the ``slice`` parser accepts them:

    * ``fields`` — named parser *dests* (``layer_height``, ``walls``, …). Set
      exactly what ``--layer-height`` would set, so validation and profile
      writing cannot tell a TUI run from a CLI run.
    * ``process`` / ``filament`` — generic ``KEY=VALUE`` overrides, the
      ``--set`` and ``--set-filament`` surface. The split matters: a filament
      key sent as a process override is silently ignored by OrcaSlicer (the
      ``filament_flow_ratio`` gotcha), so the *source profile* decides the
      bucket, never a guess.

    Empty means "no overrides" and the pipeline behaves exactly as it did
    before this existed — ``plate go`` keeps its byte-identical behaviour.
    """

    fields: dict[str, Any] = field(default_factory=dict)
    process: dict[str, str] = field(default_factory=dict)
    filament: dict[str, str] = field(default_factory=dict)

    def is_empty(self) -> bool:
        return not (self.fields or self.process or self.filament)

    def count(self) -> int:
        return len(self.fields) + len(self.process) + len(self.filament)

    def summary(self) -> str:
        """One-line human description, e.g. ``3 set (layer_height, walls, +1)``."""
        if self.is_empty():
            return ""
        names = list(self.fields) + list(self.process) + list(self.filament)
        shown = names[:3]
        extra = len(names) - len(shown)
        listed = ", ".join(shown) + (f", +{extra}" if extra else "")
        return f"{self.count()} set ({listed})"


def apply_overrides(ns: argparse.Namespace, overrides: SliceOverrides | None) -> argparse.Namespace:
    """Return a slice namespace decorated with ``overrides``.

    With nothing to apply the namespace is returned **unchanged and unmodified**
    (same object) — the guarantee that keeps the wizard byte-identical. With
    overrides, a copy is decorated so the caller's namespace is never mutated:
    named dests are assigned directly, and generic overrides are appended to the
    same ``set_process`` / ``set_filament`` lists ``--set`` / ``--set-filament``
    fill, in ``KEY=VALUE`` form.
    """
    if overrides is None or overrides.is_empty():
        return ns
    decorated = argparse.Namespace(**vars(ns))
    for dest, value in overrides.fields.items():
        setattr(decorated, dest, value)
    for dest, bucket in (("set_process", overrides.process), ("set_filament", overrides.filament)):
        if not bucket:
            continue
        existing = list(getattr(decorated, dest, None) or [])
        existing.extend(f"{key}={value}" for key, value in bucket.items())
        setattr(decorated, dest, existing)
    return decorated


def overrides_problem(overrides: SliceOverrides | None, base: argparse.Namespace | None = None) -> str | None:
    """Return the safety/validation message these overrides would trigger, or None.

    Runs the *same* ``_validate_slice_options`` the ``slice`` command runs, on a
    namespace shaped like the one the pipeline will build — so a front-end can
    refuse an unsafe value (nozzle 999 °C) at the moment it is entered instead
    of after a download and a slice attempt. The bounds live in one place; this
    only moves *when* they are checked, never *what* they allow.
    """
    from bambu_cli.slicer.options import _validate_slice_options

    if overrides is None or overrides.is_empty():
        return None
    sample = base if base is not None else preset_to_job_args("PLA", "standard", False, "model.stl")
    return _validate_slice_options(apply_overrides(argparse.Namespace(**vars(sample)), overrides))


@dataclass
class WizardState:
    """Plain state carried between wizard steps (and between TUI screens)."""

    source: str | None = None
    material: str = "PLA"
    quality: str = "standard"
    supports: bool = False
    workdir: str | None = None
    model_path: str | None = None
    printable_path: str | None = None
    kept_path: str | None = None
    sliced: bool = False
    # The material the wizard detected loaded in the AMS (None when detection
    # failed / no AMS / external spool). Used to decide use_ams at print time.
    detected_ams_material: str | None = None
    # The absolute AMS slot index (unit*4+slot) of the active tray the material
    # was detected from, or None. Used as the ams_mapping when feeding from AMS.
    detected_ams_slot: int | None = None
    # Explicit user feed choice: the absolute classic AMS slot (0-15) and its
    # reported filament type, or ``selected_external_spool=True`` when the user
    # explicitly picked External spool (which overrides detected_ams_slot even
    # when an AMS tray holds the same material).
    selected_ams_slot: int | None = None
    selected_ams_material: str | None = None
    selected_external_spool: bool = False
    # Advanced slice settings collected by a front-end (empty for ``plate go``).
    overrides: SliceOverrides = field(default_factory=SliceOverrides)
    # How the model should sit on the plate (``mesh.OrientRequest``); None is
    # the default pose (``DEFAULT_ORIENT_MODE``), exactly what ``slice`` does
    # without flags.
    orientation: Any = None
    # Draw the pose in the terminal while slicing (``plate go``); the TUI shows
    # it in its own widgets, so it turns this off.
    orient_preview: bool = True
    # The ``orientation`` object the slice reported (contracts.Orientation
    # fields), or None when nothing was sliced or the slicer did not say.
    orientation_summary: dict | None = None
    # File chosen from a multi-file ZIP archive (None = default).
    selected_file: str | None = None
    # Single-pass 3MF inspection captured from slicing (or preview_rows for a
    # pre-sliced 3MF) and forwarded to cmd_job / cmd_upload via build_job_namespace.
    plates: tuple[int, ...] | None = None
    heater_summary: HeaterSummary | None = None
    file_fingerprint: FileFingerprint | None = None


def normalize_source_text(raw: str) -> str:
    """Normalize a raw source string the same way ``validate_source`` does."""
    from bambu_cli.download import _normalize_url_input

    value = (raw or "").strip()
    return _normalize_url_input(value) if value else ""


_UNSET_FEED_SLOT: Any = object()


def state_matches_prepare_inputs(
    state: WizardState,
    *,
    source: str,
    material: str,
    quality: str,
    supports: bool,
    overrides: SliceOverrides | None = None,
    orientation: Any = None,
    selected_ams_slot: Any = _UNSET_FEED_SLOT,
) -> bool:
    """Return True when ``state`` was prepared for the given live form inputs.

    Pre-sliced files (``state.sliced`` is False) ignore material, quality,
    supports, slice overrides, and orientation — only the source (and explicit
    feed slot, when supplied) must match.
    """
    from bambu_cli.constants import DEFAULT_ORIENT_MODE

    if normalize_source_text(source) != (getattr(state, "source", None) or "").strip():
        return False
    if selected_ams_slot is not _UNSET_FEED_SLOT and ams_feed_slot(state) != selected_ams_slot:
        return False
    if not getattr(state, "sliced", False):
        return True
    if material != state.material or quality != state.quality or bool(supports) != bool(state.supports):
        return False
    live_overrides = overrides if overrides is not None else SliceOverrides()
    prepared_overrides = getattr(state, "overrides", None) or SliceOverrides()
    if live_overrides != prepared_overrides:
        return False

    def _pose_key(req: Any) -> tuple[Any, ...]:
        if req is None:
            return (DEFAULT_ORIENT_MODE, None, ())
        return (req.mode, req.face, tuple(req.rotations))

    return _pose_key(orientation) == _pose_key(getattr(state, "orientation", None))


# ---------------------------------------------------------------------------
# Injectable pipeline collaborators
# ---------------------------------------------------------------------------


def _default_setup() -> Callable[..., Any]:
    from bambu_cli.commands import cmd_setup

    return cmd_setup


def _default_download() -> Callable[..., Any]:
    from bambu_cli.commands import cmd_download

    return cmd_download


def _default_slice() -> Callable[..., Any]:
    from bambu_cli.commands import cmd_slice

    return cmd_slice


def _default_job() -> Callable[..., Any]:
    from bambu_cli.commands import cmd_job

    return cmd_job


def _default_ams_material() -> Callable[..., Any]:
    return read_loaded_ams_material


def _default_list_files() -> Callable[..., Any]:
    from bambu_cli.download import inspect_source_catalog

    return inspect_source_catalog


def _default_open_url() -> Callable[..., Any]:
    import webbrowser

    def open_url(url: str) -> bool:
        desktop = sys.platform in ("darwin", "win32") or any(
            os.environ.get(name) for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER")
        )
        # Without a desktop, webbrowser falls back to a text browser such as lynx,
        # which would take over the terminal platecli is running in.
        return desktop and webbrowser.open(url)

    return open_url


@dataclass
class GoSteps:
    """Injectable pipeline collaborators for the wizard (mirrors ``JobSteps``)."""

    setup: Callable[..., Any] | None = None
    download: Callable[..., Any] | None = None
    slice: Callable[..., Any] | None = None
    job: Callable[..., Any] | None = None
    ams_material: Callable[..., Any] | None = None
    list_files: Callable[..., Any] | None = None
    open_url: Callable[..., Any] | None = None

    def _resolve(
        self, value: Callable[..., Any] | None, factory: Callable[[], Callable[..., Any]]
    ) -> Callable[..., Any]:
        return value if value is not None else factory()

    def get_setup(self) -> Callable[..., Any]:
        return self._resolve(self.setup, _default_setup)

    def get_download(self) -> Callable[..., Any]:
        return self._resolve(self.download, _default_download)

    def get_slice(self) -> Callable[..., Any]:
        return self._resolve(self.slice, _default_slice)

    def get_job(self) -> Callable[..., Any]:
        return self._resolve(self.job, _default_job)

    def get_ams_material(self) -> Callable[..., Any]:
        return self._resolve(self.ams_material, _default_ams_material)

    def get_list_files(self) -> Callable[..., Any]:
        return self._resolve(self.list_files, _default_list_files)

    def get_open_url(self) -> Callable[..., Any]:
        return self._resolve(self.open_url, _default_open_url)


# ---------------------------------------------------------------------------
# Source validation
# ---------------------------------------------------------------------------


def validate_source(raw: str) -> tuple[str | None, str | None]:
    """Return ``(normalized_source, error)`` — exactly one is non-None."""
    from bambu_cli.download import _is_http_url, _looks_like_url, _normalize_url_input, _validate_http_url_or_exit
    from bambu_cli.download.naming import _file_extension
    from bambu_cli.slicer import _is_directory_input

    value = (raw or "").strip()
    if not value:
        return None, "Please enter a URL or file path."

    source = _normalize_url_input(value)

    # A leading dash would be parsed as an option flag by the downstream job
    # parser (mirrors _run_job's guard at orchestrate.py). Reject it up front so
    # a file literally named "-foo.stl" cannot detonate argparse mid-wizard.
    if source.startswith("-"):
        return None, f"Source cannot start with '-': {source}"

    if _looks_like_url(source) or _is_http_url(source):
        try:
            _validate_http_url_or_exit(source)
        except BambuError as exc:
            return None, str(exc) or "That URL is not valid."
        site = model_site_for_url(source)
        if site is not None:
            return None, manual_download_prompt(site)
        return source, None

    # Local path.
    path = _expand_path(source)
    if not os.path.exists(path):
        return None, f"File not found: {source}"
    if _is_directory_input(path):
        return None, "That is a directory; point at a model file."
    ext = _file_extension(path)
    if ext not in SUPPORTED_SOURCE_EXTS:
        supported = ", ".join(SUPPORTED_SOURCE_EXTS)
        return None, f"Unsupported file type '{ext or 'none'}'. Supported: {supported}"
    return source, None


def model_site_for_source(raw: str | None) -> ModelSite | None:
    """The model site a pasted link points at, else None. Offline; never raises."""
    from bambu_cli.download import _normalize_url_input

    value = (raw or "").strip()
    if not value:
        return None
    return model_site_for_url(_normalize_url_input(value))


def open_page_in_browser(steps: Any, url: str) -> bool:
    """Open *url* in the user's browser, only ever called after they asked for it.

    ``steps`` supplies the opener (``GoSteps.get_open_url``) so tests inject a
    fake. Returns False when no browser could be started; never raises.
    """
    getter = getattr(steps, "get_open_url", None)
    opener = getter() if callable(getter) else _default_open_url()
    try:
        return bool(opener(url))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# AMS detection
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AmsTrayOption:
    """One loaded, mappable classic AMS tray (absolute slots 0-15, labels A1-D4)."""

    slot: int
    label: str
    material_type: str
    preset: str | None
    color: str | None = None
    remain: int | None = None
    active: bool = False


@dataclass(frozen=True)
class AmsInventory:
    """Result of one AMS detection pass: loaded classic trays plus active-slot info."""

    trays: tuple[AmsTrayOption, ...] = ()
    detected_material: str | None = None
    detected_slot: int | None = None
    from_inventory: bool = False


def parse_loaded_ams_trays(data: Any) -> list[AmsTrayOption]:
    """Return all loaded, mappable classic AMS trays from a raw printer status payload.

    Excludes empty trays, AMS HT units (unit_id 128-135), and any slot outside
    ``0..MAX_AMS_SLOT_INDEX`` (15). Returned in ascending absolute-slot order.
    """
    from bambu_cli.ams import is_ams_ht, parse_ams
    from bambu_cli.constants import MAX_AMS_SLOT_INDEX

    ams = parse_ams(data)
    if not ams:
        return []
    trays_by_slot: dict[int, AmsTrayOption] = {}
    for unit in ams.get("units") or []:
        if not isinstance(unit, dict):
            continue
        unit_id = unit.get("id")
        if not isinstance(unit_id, int) or isinstance(unit_id, bool) or unit_id < 0 or is_ams_ht(unit_id):
            continue
        for tray in unit.get("trays") or []:
            if not isinstance(tray, dict) or tray.get("empty"):
                continue
            local_slot = tray.get("slot")
            if not isinstance(local_slot, int) or isinstance(local_slot, bool) or not 0 <= local_slot < 4:
                continue
            absolute = unit_id * 4 + local_slot
            if not 0 <= absolute <= MAX_AMS_SLOT_INDEX:
                continue
            ftype = tray.get("type")
            if not isinstance(ftype, str) or not ftype.strip():
                continue
            raw_remain = tray.get("remain")
            remain: int | None = None
            if isinstance(raw_remain, int) and not isinstance(raw_remain, bool) and raw_remain >= 0:
                remain = min(raw_remain, 100)
            color = tray.get("color")
            trays_by_slot[absolute] = AmsTrayOption(
                slot=absolute,
                label=tray_label(unit_id, local_slot),
                material_type=ftype,
                preset=match_material_preset(ftype),
                color=color if isinstance(color, str) and color else None,
                remain=remain,
                active=bool(tray.get("active")),
            )
    return [trays_by_slot[slot] for slot in sorted(trays_by_slot)]


def _accepts_kwarg(func: Any, name: str) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    params = sig.parameters
    return name in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _call_printer_status(printer: Any, *, retries: int) -> Any:
    status_fn = printer.status
    if _accepts_kwarg(status_fn, "retries"):
        return status_fn(retries=retries)
    return status_fn()


def read_loaded_ams_trays(args: argparse.Namespace, *, retries: int = 2) -> list[AmsTrayOption]:
    """Best-effort read of all loaded classic AMS trays from the printer.

    Never raises: returns ``[]`` on MQTT/timeout error, no AMS, or empty units.
    """
    try:
        from bambu_cli.context import RuntimeContext

        ctx = RuntimeContext.for_request(args)
        data = _call_printer_status(ctx.printer(), retries=retries)
        if not data:
            return []
        return parse_loaded_ams_trays(data)
    except Exception:
        return []


def read_loaded_ams_material(
    args: argparse.Namespace,
    on_active_slot=None,
    *,
    retries: int = 2,
) -> str | None:
    """Best-effort read of the currently-loaded AMS filament type.

    Returns a ``MATERIAL_PRESETS`` key (e.g. ``"PLA"``) matching the active AMS
    tray's material, or ``None`` on ANY failure — MQTT/timeout error, no AMS,
    empty active slot, or an unknown material. NEVER raises and never invents a
    timeout: it relies on the existing ``printer.status()`` machinery (which
    carries its own ``mqtt_timeout``) so the wizard is not perceptibly slowed.
    """
    try:
        from bambu_cli.ams import is_ams_ht, parse_ams
        from bambu_cli.constants import MAX_AMS_SLOT_INDEX
        from bambu_cli.context import RuntimeContext

        ctx = RuntimeContext.for_request(args)
        data = _call_printer_status(ctx.printer(), retries=retries)
        if not data:
            return None
        # Hand the snapshot's Developer Mode state and full classic tray
        # inventory to callers that asked for them, so no second status request
        # is needed.
        see_report = getattr(on_active_slot, "see_report", None)
        if see_report is not None:
            see_report(data)
        see_trays = getattr(on_active_slot, "see_trays", None)
        if see_trays is not None:
            see_trays(parse_loaded_ams_trays(data))
        ams = parse_ams(data)
        if not ams:
            return None
        active = ams.get("active_tray")
        loaded_type: str | None = None
        ext_tray = ams.get("external_tray")
        if active is not None:
            # An active slot is reported: trust ONLY the tray marked active, and
            # scan ALL units to find it (the active tray may be in a later unit
            # than a non-active spool in an earlier unit — never let an earlier
            # unit's fallback shadow the real active tray). The active tray's
            # absolute slot index equals ``active`` (parse_ams sets it that way),
            # so record it for the ams_mapping used when feeding from the AMS.
            for unit in ams.get("units") or []:
                for tray in unit.get("trays", []):
                    if tray.get("empty"):
                        continue
                    if tray.get("active"):
                        # Only a classic-unit tray (slot 0-15) can go in an
                        # ams_mapping. How a print command numbers an AMS HT tray
                        # is unknown, so report no detection rather than offer its
                        # filament for a print that would feed the external spool.
                        if is_ams_ht(unit.get("id")) or not 0 <= active <= MAX_AMS_SLOT_INDEX:
                            return None
                        loaded_type = tray.get("type")
                        if on_active_slot is not None:
                            on_active_slot(active)
                        break
                if loaded_type is not None:
                    break
        elif ext_tray and ext_tray.get("active") and not ext_tray.get("empty"):
            # External spool is currently active (tray_now was 254; 255 means nothing loaded)
            loaded_type = ext_tray.get("type")
        else:
            # Nothing is marked active: fall back to the first non-empty tray
            # (or external tray if present). Do NOT record a slot — without a firm
            # active tray we won't feed from the AMS.
            for unit in ams.get("units") or []:
                for tray in unit.get("trays", []):
                    if tray.get("empty"):
                        continue
                    loaded_type = tray.get("type")
                    break
                if loaded_type is not None:
                    break
            if loaded_type is None and ext_tray and not ext_tray.get("empty"):
                loaded_type = ext_tray.get("type")
        return match_material_preset(loaded_type)
    except Exception:
        # AMS detection is a nicety — never let it block or break the wizard.
        return None


def match_material_preset(loaded_type: str | None) -> str | None:
    """Map a reported AMS filament type onto a MATERIAL_PRESETS key, or None."""
    if not loaded_type:
        return None
    normalized = str(loaded_type).strip().upper()
    for key in MATERIAL_CHOICES:
        if normalized == key:
            return key
    return None


def match_ams_tray_for_material(
    trays: Sequence[AmsTrayOption],
    material: str | None,
    *,
    preferred_slot: int | None = None,
) -> AmsTrayOption | None:
    """Select the best loaded classic AMS tray matching a material preset, or None.

    Preference order among loaded trays whose preset matches ``material``:
    1. Active tray (``tray.active`` is True)
    2. Tray matching ``preferred_slot`` (if provided)
    3. First matching tray in ascending slot order.
    """
    if not material or not trays:
        return None
    target = str(material).strip().upper()
    matching = sorted(
        (tray for tray in trays if tray.preset is not None and tray.preset.strip().upper() == target),
        key=lambda tray: tray.slot,
    )
    if not matching:
        return None
    for tray in matching:
        if tray.active:
            return tray
    if preferred_slot is not None:
        for tray in matching:
            if tray.slot == preferred_slot:
                return tray
    return matching[0]


class _DetectionProbe:
    """What one AMS detector run reported: the active slot, trays, and Developer Mode.

    Passed to detectors as their ``on_active_slot`` callback; the real detector
    also calls ``see_report`` and ``see_trays`` with the status snapshot it
    already read.
    """

    def __init__(self) -> None:
        self.slot: int | None = None
        self.developer_mode: bool | None = None
        self.trays: list[AmsTrayOption] | None = None

    def __call__(self, slot: int) -> None:
        self.slot = slot

    def see_report(self, report: Any) -> None:
        from bambu_cli.report_compat import developer_mode

        self.developer_mode = developer_mode(report)

    def see_trays(self, trays: list[AmsTrayOption]) -> None:
        self.trays = list(trays)


def _run_detector(
    detector: Callable[..., Any],
    args: argparse.Namespace,
    *,
    retries: int | None = None,
) -> tuple[str | None, _DetectionProbe]:
    probe = _DetectionProbe()
    kwargs: dict[str, Any] = {"retries": retries} if retries is not None and _accepts_kwarg(detector, "retries") else {}
    try:
        detected = detector(args, probe, **kwargs)
    except TypeError:
        detected = detector(args, **kwargs)
    if isinstance(detected, (list, tuple)) and all(isinstance(item, AmsTrayOption) for item in detected):
        probe.see_trays(list(detected))
        active = next((t for t in detected if t.active), None)
        if active is not None and active.preset is not None:
            probe(active.slot)
            return active.preset, probe
        return None, probe
    return (detected if detected in MATERIAL_CHOICES else None), probe


def detect_ams_material(detector: Callable[..., Any], args: argparse.Namespace) -> tuple[str | None, int | None]:
    """Run an AMS detector and return ``(material, active_slot)``.

    ``material`` is None unless the detector reported one of ``MATERIAL_CHOICES``;
    ``active_slot`` is None unless a material was detected from a firm active
    tray. The real detector accepts an ``on_active_slot`` callback so we can
    capture the active AMS slot for the ams_mapping; injected test seams take
    only ``args``, so fall back to the single-arg call for them.
    """
    material, probe = _run_detector(detector, args)
    return material, (probe.slot if material is not None else None)


def detect_ams_inventory(
    detector: Callable[..., Any],
    args: argparse.Namespace,
    *,
    retries: int | None = None,
) -> AmsInventory:
    """Run an AMS detector and return all loaded classic trays plus active-slot info.

    When ``detector`` is the real reader (or an inventory-aware test seam),
    ``from_inventory`` is True and ``trays`` holds every loaded classic tray.
    Legacy 1-arg / 2-arg callables fall back to ``trays=()`` with
    ``detected_material`` and ``detected_slot`` populated as before.
    """
    material, probe = _run_detector(detector, args, retries=retries)
    detected_slot = probe.slot if material is not None else None
    if probe.trays is not None:
        return AmsInventory(
            trays=tuple(probe.trays),
            detected_material=material,
            detected_slot=detected_slot,
            from_inventory=True,
        )
    return AmsInventory(
        trays=(),
        detected_material=material,
        detected_slot=detected_slot,
        from_inventory=False,
    )


# ---------------------------------------------------------------------------
# Preflight & printer capabilities
# ---------------------------------------------------------------------------


def active_printer_capabilities(settings: Any = None) -> Any:
    """Return ``PrinterCapabilities`` for the active printer (or ``settings``).

    Shared by ``plate go`` and ``plate tui`` so both interactive front-ends read
    slicing and print-start support from the same Rank 10 capability model.
    """
    from bambu_cli.printer_models import capabilities_for_model

    if settings is None:
        from bambu_cli.context import current_settings

        settings = current_settings()
    return capabilities_for_model(getattr(settings, "printer_model", None))


def source_requires_slicing(source: str | None) -> bool:
    """Return True when ``source`` is a local sliceable file or known-sliceable URL.

    Archives (``.zip``), ``.3mf`` URLs, and extensionless URLs (such as
    ``?id=`` links) cannot be judged until fetched, so this returns False for
    them and lets the prepare pipeline decide after download/extraction.
    """
    from urllib.parse import urlparse

    from bambu_cli.download import _is_http_url
    from bambu_cli.download.naming import _file_extension
    from bambu_cli.job.predict import _ext_would_slice, _path_would_slice

    if not source:
        return False
    if _is_http_url(source):
        url_ext = _file_extension(urlparse(source).path)
        return _ext_would_slice(url_ext) and url_ext != ".3mf"
    local_path = _expand_path(source)
    ext = _file_extension(local_path)
    if ext in ARCHIVE_DOWNLOAD_EXTENSIONS:
        return False
    return _path_would_slice(local_path, ext)


def slicer_preflight_problem(settings: Any) -> str | None:
    """Return a message describing an unusable slicer/profiles setup, or None.

    Shared by the wizard's step 0 and the TUI's pre-form preflight: checks
    printer slicing capability first, then OrcaSlicer executable and profiles
    directory.
    """
    from bambu_cli.errors import BambuError
    from bambu_cli.slicer.packed_profiles import resolve_profiles_dir
    from bambu_cli.slicer.profiles import _profiles_dir_diagnostic, _slicer_executable_problem

    capabilities = active_printer_capabilities(settings)
    if capabilities.slice_refusal:
        return capabilities.slice_refusal

    orca_slicer = getattr(settings, "orca_slicer", None)
    problem = _slicer_executable_problem(orca_slicer)
    if problem:
        return problem

    configured_profiles = getattr(settings, "profiles_dir", "") or ""
    if not isinstance(configured_profiles, str) or not configured_profiles.strip():
        from bambu_cli.config import orca_install_hint

        hint, detected = _profiles_dir_diagnostic("")
        if hint:
            return hint
        if not detected:
            return f"OrcaSlicer profile directory is not configured. {orca_install_hint()}"
        return "OrcaSlicer profile directory is not configured. Run 'plate setup' to configure a profiles directory."
    try:
        # A packed install (OrcaSlicer 2.5.x) is checked through its unpacked copy.
        profiles_dir = resolve_profiles_dir(configured_profiles)
    except BambuError as exc:
        return str(exc)
    if not os.path.isdir(os.path.join(profiles_dir, "process")):
        from bambu_cli.config import orca_install_hint

        hint, detected = _profiles_dir_diagnostic(configured_profiles)
        if hint:
            return hint
        if not detected:
            return f"OrcaSlicer profiles not found under {configured_profiles}. {orca_install_hint()}"
        return (
            f"OrcaSlicer profiles not found under {configured_profiles}. "
            "Run 'plate setup' to configure a profiles directory."
        )
    return None


def printer_preflight_problem(args: argparse.Namespace) -> str | None:
    """Return a message when no printer is configured, or None when ready."""
    from bambu_cli.context import current_settings

    settings = current_settings()
    if settings.printer_ip == "0.0.0.0" and not bool(getattr(args, "sim", False)):
        return "No printer configured yet. Run 'plate setup', then start the TUI again."
    return None


def preflight_problem(args: argparse.Namespace, *, require_slicer: bool = False) -> str | None:
    """Return the first blocking configuration problem, or None when ready.

    By default this checks only printer configuration so pre-sliced workflows
    can proceed without OrcaSlicer. Pass ``require_slicer=True`` when a caller
    needs OrcaSlicer and its profiles upfront.
    """
    problem = printer_preflight_problem(args)
    if problem:
        return problem
    if require_slicer:
        from bambu_cli.context import current_settings

        return slicer_preflight_problem(current_settings())
    return None


# ---------------------------------------------------------------------------
# Prepare pipeline: download → extract → slice
# ---------------------------------------------------------------------------


def make_workdir(prefix: str = "bambu-go-") -> str:
    """Create the temp directory a prepare run owns (deleted by cleanup_workdir)."""
    return tempfile.mkdtemp(prefix=prefix)


def run_prepare_pipeline(
    steps: Any,
    state: WizardState,
    workdir: str,
    *,
    model_path: str | None = None,
    converted_step_stl: str | None = None,
    control: OperationControl | None = None,
) -> str:
    """Download (if needed), extract a zip member (if needed), then slice.

    Mutates ``state.printable_path`` / ``state.sliced`` and returns the path of
    the *model* the printable came from (the preview names that file). Raises
    ``BambuError`` through ``abort`` on any unusable intermediate result.

    ``model_path`` is a model :func:`fetch_model` already fetched into
    ``workdir`` for this source; passing it slices that file again (a new pose,
    new settings) without downloading it a second time.
    """
    if control is not None:
        control.check_cancelled()
    if model_path is None:
        model_path = fetch_model(steps, state, workdir, control=control)
    if control is not None:
        control.check_cancelled()
    return slice_fetched_model(
        steps,
        state,
        workdir,
        model_path,
        converted_step_stl=converted_step_stl,
        control=control,
    )


def needs_catalog_inspection(source: str) -> bool:
    """True when *source* may contain multiple selectable files (a ZIP)."""
    from bambu_cli.download import _is_archive_download, _is_http_url
    from bambu_cli.download.naming import _file_extension

    if not source:
        return False
    if _is_http_url(source):
        return _is_archive_download(source)
    return _file_extension(_expand_path(source)) in ARCHIVE_DOWNLOAD_EXTENSIONS


def inspect_source_files(steps: Any, source: str) -> Any:
    """Return a :class:`FileCatalog` if *source* has more than one supported file, else ``None``.

    Plain synchronous helper shared by ``plate go`` and ``plate tui`` — no
    prompts, no Textual widgets. Single-file sources return ``None`` so both
    front-ends skip the picker. Inspection failures (e.g. a corrupt/empty local
    ZIP or unreachable host) also return ``None`` so ``fetch_model`` surfaces
    the normal prepare-step error.
    """
    if not needs_catalog_inspection(source):
        return None
    try:
        catalog = steps.get_list_files()(source)
    except (BambuError, ValueError, OSError):
        return None
    if catalog is None or len(catalog.entries) <= 1:
        return None
    return catalog


def fetch_model(
    steps: Any,
    state: WizardState,
    workdir: str,
    *,
    control: OperationControl | None = None,
) -> str:
    """Download ``state.source`` (or take the local path) and unpack a zip: the model to slice."""
    from bambu_cli.download import _extract_zip_model, _is_http_url
    from bambu_cli.download.naming import _file_extension

    assert state.source is not None  # set by the source step  # noqa: S101
    source = state.source

    if control is not None:
        control.check_cancelled()

    if _is_http_url(source):
        if control is not None:
            control.report("Downloading", None, source)
        download_ns = argparse.Namespace(
            url=source,
            output=workdir,
            name=None,
            max_download_mb=DEFAULT_MAX_DOWNLOAD_MB,
            json=False,
            progress=(control is None),
        )
        if state.selected_file is not None:
            download_ns.file = state.selected_file
        model_path = call_with_control(
            steps.get_download(),
            download_ns,
            control=control,
        )
    else:
        model_path = _expand_path(source)

    if control is not None:
        control.check_cancelled()

    if not model_path or not isinstance(model_path, str):
        abort(
            "Download did not produce a usable model file.",
            exit_code=EXIT_FILE_ERROR,
            failed_step="download",
        )
    model_path = str(model_path)

    # A local .zip never went through the download layer's extraction, so extract
    # its model member the same way _run_job does — reusing _extract_zip_model —
    # so the extracted model flows through the normal slice path below with the
    # user's preset namespace. Without this the raw .zip would fall to the
    # "printer-ready" branch and later be sliced by cmd_job at PLA defaults,
    # silently discarding the chosen material (see plan §11 Q3).
    if _file_extension(model_path) in ARCHIVE_DOWNLOAD_EXTENSIONS:
        if control is not None:
            control.check_cancelled()
            control.report("Extracting", None, os.path.basename(model_path))
        try:
            extracted_path, _filename, _entry, _size = _extract_zip_model(
                model_path,
                workdir,
                argparse.Namespace(
                    name=None,
                    max_download_mb=DEFAULT_MAX_DOWNLOAD_MB,
                    file=state.selected_file,
                ),
                file_selector=state.selected_file,
            )
        except zipfile.BadZipFile:
            abort("ZIP archive is invalid or corrupt.", exit_code=EXIT_FILE_ERROR, failed_step="extract")
        except ValueError as exc:
            abort(str(exc), exit_code=EXIT_FILE_ERROR, failed_step="extract")
        except OSError as exc:
            abort(
                f"Could not extract ZIP archive: {_exception_for_message(exc)}",
                exit_code=EXIT_FILE_ERROR,
                failed_step="extract",
            )
        model_path = extracted_path
        if control is not None:
            control.check_cancelled()
    return model_path


def slice_fetched_model(
    steps: Any,
    state: WizardState,
    workdir: str,
    model_path: str,
    *,
    converted_step_stl: str | None = None,
    control: OperationControl | None = None,
) -> str:
    """Slice a fetched model with the state's presets, overrides and pose (or pass a printable through)."""
    from bambu_cli.download.naming import _file_extension
    from bambu_cli.job.predict import _path_would_slice, _slice_args_for_job
    from bambu_cli.slicer.orientation import presliced_refusal
    from bambu_cli.slicer.output import SliceResult

    assert state.source is not None  # set by the source step  # noqa: S101
    if control is not None:
        control.check_cancelled()
    ext = _file_extension(model_path)
    preset_ns = preset_to_job_args(state.material, state.quality, state.supports, state.source)
    state.orientation_summary = None
    state.plates = None
    state.heater_summary = None
    state.file_fingerprint = None
    orientation = state.orientation

    # An STL/STEP/OBJ, or a 3MF that holds a model but no sliced plate.
    if _path_would_slice(model_path, ext):
        from bambu_cli.constants import EXIT_CONFIG_ERROR
        from bambu_cli.context import current_settings

        problem = slicer_preflight_problem(current_settings())
        if problem:
            abort(problem, exit_code=EXIT_CONFIG_ERROR, failed_step="config")
        if control is not None:
            control.check_cancelled()
            control.report("Slicing", None, os.path.basename(model_path))
        try:
            slice_ns = _slice_args_for_job(model_path, preset_ns, workdir)
            slice_ns.orient_preview = state.orient_preview
            if converted_step_stl is not None:
                slice_ns._converted_step_stl = converted_step_stl
            if orientation is not None:
                slice_ns.orient = orientation.mode if orientation.face is None else None
                slice_ns.face = orientation.face
                slice_ns.rotate = list(orientation.rotations) or None
            slice_ns = apply_overrides(slice_ns, state.overrides)
            slice_result = call_with_control(steps.get_slice(), slice_ns, control=control)
        except OperationCancelled:
            raise
        except BambuError as exc:
            if not exc.next_command:
                exc.next_command = ["slice", model_path, "-v"]
            raise
        if isinstance(slice_result, SliceResult):
            state.printable_path = str(slice_result)
            state.orientation_summary = slice_result.orientation
            state.plates = slice_result.plates
            state.heater_summary = slice_result.heater_summary
            state.file_fingerprint = slice_result.file_fingerprint
        else:
            state.printable_path = slice_result
        state.sliced = True
    else:
        # .3mf / .gcode: already printer-ready, no slicing. The preset material
        # was NOT applied — the preview flags this so we don't imply otherwise.
        # Its pose is fixed in the G-code too: asking to change it is refused.
        if orientation is not None and orientation.changes_pose:
            raise presliced_refusal(display_safe(os.path.basename(model_path)))
        state.printable_path = model_path
        state.sliced = False

    return model_path


def _format_rotation_turns(rotations: tuple[str, ...]) -> list[str]:
    turns: list[str] = []
    for spec in rotations:
        axis, _, degrees = spec.partition("=")
        try:
            turns.append(f"{axis}{float(degrees):+g}°")
        except ValueError:
            turns.append(spec)
    return turns


def orientation_line(summary: dict | None) -> str | None:
    """The preview's Orientation value, e.g. ``auto (face 1) · turned 90° about X · 3.0 mm tall``; None when unknown."""
    from bambu_cli.slicer.orientation import parse_orientation_summary

    parsed = parse_orientation_summary(summary)
    if parsed is None:
        return None
    if parsed.mode == "face" and parsed.face:
        base = f"face {parsed.face}"
    elif parsed.mode == "auto":
        base = f"auto (face {parsed.face})" if parsed.face else "auto"
    else:
        base = "as exported"
    parts = [", ".join([base, *_format_rotation_turns(parsed.rotations)])]
    if parsed.mode != "keep" and parsed.has_turned:
        parts.append(f"turned {parsed.turned}" if parsed.turned else "lies as exported")
    if parsed.height_mm is not None:
        parts.append(f"{parsed.height_mm:.1f} mm tall")
    if parsed.unstable_keep:
        parts.append("rests on a point or an edge: it may not print")
    elif parsed.auto_failed:
        # Auto could not read the file (or it holds several objects).
        parts.append("auto could not choose a face")
    elif parsed.tips_over:
        parts.append("may tip over")
    return "  ·  ".join(parts)


def preview_rows(state: WizardState, model_path: str) -> list[tuple[str, str]]:
    """Return the ``(label, value)`` rows of the pre-print preview.

    Formatting over the state plus the current settings — both front-ends
    render the same rows, including the pre-sliced caveat that stops us
    implying the chosen material was applied to a file we did not slice. Feed
    and Temperatures say what the print will actually do (which spool, how hot
    the G-code heats), so the person confirming sees it before anything moves.
    """
    from bambu_cli.config import MODEL_MAPPING
    from bambu_cli.context import current_printer_name, current_settings
    from bambu_cli.download.naming import _file_extension
    from bambu_cli.fsutil import _portable_basename

    settings = current_settings()
    model_info = MODEL_MAPPING.get(settings.printer_model, {})
    full_name = model_info.get("full_name", settings.printer_model or "printer")
    profile_name = display_safe(current_printer_name() or "").strip()
    printer_ip = display_safe(settings.printer_ip or "").strip()
    ip_part = f" at {printer_ip}" if printer_ip and printer_ip != "0.0.0.0" else ""
    if profile_name:
        printer_line = f"{profile_name} ({full_name}{ip_part}, {settings.nozzle_size}mm nozzle)"
    else:
        printer_line = f"{full_name}{ip_part}, {settings.nozzle_size}mm nozzle"
    quality_layer = QUALITY_LAYER_HEIGHTS.get(state.quality, "")

    name = display_safe(_portable_basename(model_path))
    ext = _file_extension(model_path)

    if ext == ".gcode":
        estimate_line = "estimate unavailable (pre-sliced file)"
    else:
        assert state.printable_path is not None  # noqa: S101
        est = read_3mf_estimate(state.printable_path)
        if est.seconds is None and est.grams is None:
            estimate_line = "Couldn't read a time estimate from the sliced file"
        else:
            estimate_line = format_estimate(est)

    supports_label = "yes" if state.supports else "no"
    if state.sliced:
        material_line = (
            f"{state.material}  ·  Quality: {state.quality} ({quality_layer})  ·  Supports: {supports_label}"
        )
    else:
        material_line = PRESLICED_MATERIAL_LINE

    temp_path = state.printable_path or model_path
    heater_summary = _resolve_preview_heater_summary(state, temp_path)

    rows = [
        ("Model", name),
        ("Printer", printer_line),
        ("Material", material_line),
        ("Feed", _feed_line(state)),
        ("Temperatures", _temperatures_line(temp_path, summary=heater_summary)),
        ("Estimate", estimate_line),
    ]
    orientation = orientation_line(state.orientation_summary) if state.sliced else None
    if orientation:
        rows.insert(3, ("Orientation", orientation))
    # Only when something was actually overridden.
    if state.sliced and not state.overrides.is_empty():
        rows.append(("Overrides", state.overrides.summary()))
    return rows


# ---------------------------------------------------------------------------
# Job namespace
# ---------------------------------------------------------------------------


def ams_slot_label(slot: int) -> str:
    """``AMS A3`` for absolute tray 2: the tray name the printer, Bambu Studio and the TUI use."""
    unit, index = divmod(slot, 4)
    return f"AMS {tray_label(unit, index)}"


def _valid_classic_slot(slot: int | None) -> int | None:
    from bambu_cli.constants import MAX_AMS_SLOT_INDEX

    if isinstance(slot, int) and not isinstance(slot, bool) and 0 <= slot <= MAX_AMS_SLOT_INDEX:
        return slot
    return None


def ams_feed_slot(state: WizardState) -> int | None:
    """The absolute classic AMS tray (0-15) the print will feed from, or None for External spool.

    Honors an explicit user selection first (either a chosen classic AMS slot or
    ``selected_external_spool=True``). Falls back to legacy active-tray
    matching when no explicit feed selection was recorded.
    """
    if state.selected_ams_slot is not None:
        return _valid_classic_slot(state.selected_ams_slot)
    if state.selected_external_spool:
        return None
    if (
        state.detected_ams_material is not None
        and state.detected_ams_slot is not None
        and state.material == state.detected_ams_material
    ):
        return _valid_classic_slot(state.detected_ams_slot)
    return None


def _expected_ams_material(state: WizardState) -> str:
    return state.selected_ams_material or state.detected_ams_material or state.material


def ams_change_problem(
    detector: Callable[..., Any],
    args: argparse.Namespace,
    state: WizardState,
    *,
    retries: int | None = None,
) -> str | None:
    """Re-read the AMS right before a print that feeds from it; why not to start, or None.

    When full AMS inventory is available, verifies that the specific chosen slot
    is still non-empty and still holds the expected filament material (without
    requiring it to be ``active_tray`` — Bambu firmware loads the mapped tray
    when the job begins). Legacy single-slot detectors fall back to confirming
    the active slot and material. Raises when that same status read shows
    Developer Mode is off.

    An external-spool print has no slot to confirm, but the status is still read
    once for Developer Mode, so the print is refused before the upload instead of
    after it. That read fails open: an error, an empty read or an unknown
    Developer Mode state lets the print go ahead (the print start still catches
    it); only an explicit "off" stops it.
    """
    slot = ams_feed_slot(state)
    if slot is None:
        try:
            _material, probe = _run_detector(detector, args, retries=retries)
        except Exception:  # noqa: BLE001 -- fail open: the print start still catches Developer Mode
            return None
        if probe.developer_mode is False:
            from bambu_cli.protocols.mqtt_print import abort_developer_mode_off

            abort_developer_mode_off(before_send=True)
        return None
    material, probe = _run_detector(detector, args, retries=retries)
    if probe.developer_mode is False:
        # The re-read already holds the printer's status: if it says Developer
        # Mode is off the print would be refused after the upload, so stop now.
        from bambu_cli.protocols.mqtt_print import abort_developer_mode_off

        abort_developer_mode_off(before_send=True)
    expected_material = _expected_ams_material(state)
    was = f"{display_safe(expected_material)} in {ams_slot_label(slot)}"
    if probe.trays is not None:
        tray = next((item for item in probe.trays if item.slot == slot), None)
        if tray is None:
            return (
                f"The AMS changed since this file was prepared: {was} is no longer loaded. "
                "The print was not started; check the AMS or prepare the file again."
            )
        if tray.material_type.strip().upper() == expected_material.strip().upper():
            return None
        return (
            f"The AMS changed since this file was prepared: it had {was}, now {display_safe(tray.material_type)} in "
            f"{ams_slot_label(slot)}. The print was not started; prepare the file again for the loaded filament."
        )
    now_slot = probe.slot if material is not None else None
    if material == expected_material and now_slot == slot:
        return None
    if material is None or now_slot is None:
        return (
            f"Could not confirm that {was} is still the loaded filament, so the print was not started. "
            "Check the AMS and try again, or upload only."
        )
    return (
        f"The AMS changed since this file was prepared: it had {was}, now {display_safe(material)} in "
        f"{ams_slot_label(now_slot)}. The print was not started; prepare the file again for the loaded filament."
    )


def feed_line(state: WizardState) -> str:
    """Human-readable Feed preview row: ``AMS A2 (PETG)`` or ``External spool``."""
    slot = ams_feed_slot(state)
    if slot is None:
        return "External spool"
    return f"{ams_slot_label(slot)} ({display_safe(_expected_ams_material(state))})"


_feed_line = feed_line


def _resolve_preview_heater_summary(state: WizardState, path: str) -> HeaterSummary | None:
    """Return a live-verified ``HeaterSummary`` for *path*, scanning a pre-sliced 3MF once."""
    if state.heater_summary is not None and state.file_fingerprint is not None and state.file_fingerprint.matches(path):
        return state.heater_summary
    if not str(path).lower().endswith(".3mf"):
        return None
    fp_before = FileFingerprint.from_path(path)
    try:
        with zipfile.ZipFile(path) as zf:
            plates = tuple(sorted({n for n in map(plate_number, zf.namelist()) if n is not None}))
            summary = inspect_archive_heaters(zf)
    except ZIP_READ_ERRORS:
        state.plates = None
        state.heater_summary = None
        state.file_fingerprint = None
        return HeaterSummary(problem=None, peaks_readable=False)
    if plates and fp_before is not None and fp_before.matches(path):
        state.plates = plates
        state.heater_summary = summary
        state.file_fingerprint = fp_before
    else:
        state.plates = None
        state.heater_summary = None
        state.file_fingerprint = None
    return summary


def _temperatures_line(path: str, *, summary: HeaterSummary | None = None) -> str:
    from bambu_cli.gcode_limits import peak_heater_targets

    peaks = summary.peaks_dict() if summary is not None else peak_heater_targets(path)
    if peaks is None:
        return "could not read the G-code"
    parts = [f"{label} up to {peaks[label]:g} °C" for label in ("nozzle", "bed") if label in peaks]
    return "  ·  ".join(parts) if parts else "not set in the G-code"


def build_job_namespace(state: WizardState, args: argparse.Namespace, *, confirm: bool) -> argparse.Namespace:
    """Build the ``job`` namespace for the prepared printable file.

    ``confirm=True`` is what actually starts a print, so only an explicit
    user confirmation path passes it.
    """
    from bambu_cli.cliparse import build_parser

    assert state.printable_path is not None  # noqa: S101
    parser = build_parser()
    # parse_args raises SystemExit(2) on failure; parse_args_or_abort converts
    # that to a BambuError so the wizard never bypasses the abort/BambuError
    # contract (domain code must not terminate the process). The path here is a
    # slicer-produced or already-validated file, so a failure would be an
    # internal bug, but we surface it cleanly regardless.
    job_ns = parse_args_or_abort(parser, ["job", state.printable_path])
    job_ns.confirm = confirm
    # Feed from the AMS only when the wizard detected an AMS-loaded filament with
    # a known active slot AND the user kept that detected material. In that case
    # the material sitting in that AMS slot is exactly what we're about to print,
    # so telling the printer to feed from the external spool (the --use-ams=false
    # default) would stall or feed the wrong filament on an AMS-only machine. The
    # job pipeline requires an explicit ams_mapping whenever use_ams is set (it
    # refuses to let firmware pick a default tray), so we supply the detected
    # active slot. If detection failed, the user picked a different material, or
    # we have no firm active slot, keep the conservative external-spool default.
    feed_slot = ams_feed_slot(state)
    if feed_slot is not None:
        job_ns.use_ams = True
        job_ns.ams_mapping = str(feed_slot)
    # Carry global request flags (sim / verbose) through so the same simulated
    # printer path runs end to end.
    if bool(getattr(args, "sim", False)):
        job_ns.sim = True
    if bool(getattr(args, "verbose", False)):
        job_ns.verbose = True
    if (
        state.plates
        and state.heater_summary is not None
        and state.file_fingerprint is not None
        and state.file_fingerprint.matches(state.printable_path)
    ):
        job_ns.heater_verified_path = state.printable_path
        job_ns.heater_verified_fingerprint = state.file_fingerprint
        job_ns.heater_verified_plates = state.plates
        job_ns.heater_verified_summary = state.heater_summary
    return job_ns


# ---------------------------------------------------------------------------
# Temp-workdir hygiene
# ---------------------------------------------------------------------------


def under_workdir(path: str, workdir: str | None) -> bool:
    """Return True iff ``path`` lives inside ``workdir`` (the temp dir we own)."""
    if not workdir:
        return False
    abs_path = os.path.abspath(path)
    abs_workdir = os.path.abspath(workdir)
    return abs_path == abs_workdir or abs_path.startswith(abs_workdir + os.sep)


def preserve_printable(state: WizardState) -> str | None:
    """Return the path where the printable file will survive cleanup.

    Only files that live *inside our temp workdir* are relocated into cwd — a
    user-supplied pre-sliced .3mf/.gcode that never entered the workdir stays
    exactly where it is (we just report its existing path; never move or
    overwrite the user's own file). When relocating from the workdir we pick a
    non-clobbering name so a same-named file already in cwd is never overwritten.
    If the move fails, we keep the whole workdir (return None so the message
    omits a path rather than naming a doomed one).
    """
    from bambu_cli.fsutil import _noncolliding_path

    if not state.printable_path or not os.path.exists(state.printable_path):
        return None

    # Pre-existing user file outside our workdir: leave it in place.
    if not under_workdir(state.printable_path, state.workdir):
        state.kept_path = state.printable_path
        return state.printable_path

    try:
        dest = _noncolliding_path(os.path.join(os.getcwd(), os.path.basename(state.printable_path)))
        # _noncolliding_path already created (reserved) dest as an empty file, so
        # this move replaces our own placeholder — never a pre-existing user file.
        shutil.move(state.printable_path, dest)
        state.kept_path = dest
        return dest
    except OSError:
        # Could not move it out; keep the workdir so the file is not deleted.
        state.kept_path = state.printable_path
        return state.printable_path


def decline_message(state: WizardState) -> str:
    """Preserve the printable file and return the wizard's "Nothing sent" line.

    Declining must never silently delete work: the sliced file is moved out of
    the temp workdir (or left in place when it was the user's own file) and the
    message names where it landed. Shared so the wizard and the TUI say — and
    keep — exactly the same thing.
    """
    kept = preserve_printable(state)
    if kept:
        kept = display_safe(kept)
        label = "File kept at" if not state.sliced else "Sliced file kept at"
        return f"Nothing sent. {label} {kept}"
    return "Nothing sent."


def cleanup_workdir(state: WizardState) -> None:
    """Delete the temp workdir unless we deliberately preserved a file in it."""
    if os.environ.get("BAMBU_KEEP_WORKDIR") == "1":
        return
    workdir = state.workdir
    if not workdir or not os.path.isdir(workdir):
        return
    # If we deliberately preserved a file, do not delete it along with the workdir.
    if state.kept_path and os.path.abspath(state.kept_path).startswith(os.path.abspath(workdir) + os.sep):
        return
    shutil.rmtree(workdir, ignore_errors=True)
