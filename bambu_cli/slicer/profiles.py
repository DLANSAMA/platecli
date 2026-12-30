"""OrcaSlicer profile discovery, diagnostics, and temp-profile creation."""

from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import tempfile
from functools import lru_cache
from typing import IO

from bambu_cli.logging_utils import logger
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.slicer.options import (
    _coerce_override_value,
    _generic_section_overrides,
    _known_setting_keys,
    _normalize_wall_type,
    _profiles_dir_from_process,
    _warn_unknown_keys,
)
from bambu_cli.textsafe import display_safe


def _profiles_dir_diagnostic(profiles_dir):
    """Return ``(hint_or_None, detected_dir_or_None)`` for a bad profiles dir.

    ``detected_dir`` is a real, *different* OrcaSlicer BBL profiles directory
    found on disk that the user should point ``profiles_dir`` at when the
    configured one is unusable. Mirrors the binary-missing detection hint so
    profile errors are just as actionable, including in ``--json`` mode.
    """
    from bambu_cli.config import detect_profiles_dir

    detected = detect_profiles_dir()
    if detected:
        same = bool(
            profiles_dir
            and os.path.normcase(os.path.abspath(_expand_path(detected)))
            == os.path.normcase(os.path.abspath(_expand_path(profiles_dir)))
        )
        if not same:
            hint = f'Detected OrcaSlicer profiles at {_display_path(detected)} — set "profiles_dir" to this in config.json.'
            return hint, detected
    return None, detected


def min_orca_hint(printer_model: str) -> str:
    """`` The <name> needs OrcaSlicer <x> or newer; ...`` for a model with ``min_orca``, else ``""``.

    Appended to the missing-machine-profile errors: an OrcaSlicer older than the
    printer simply has no profiles for it, and the bare "missing profile" does
    not say so.
    """
    from bambu_cli.printer_models import get_model

    model = get_model(printer_model)
    if model is None or not model.min_orca:
        return ""
    return (
        f" The {model.short_name} needs OrcaSlicer {model.min_orca} or newer; "
        "older OrcaSlicer releases have no profiles for it."
    )


def _slicer_executable_problem(path: str | None) -> str | None:
    """Return a human-readable OrcaSlicer path problem, or None when usable."""
    from bambu_cli.config import detect_orca_slicer, orca_install_hint

    if not path or not str(path).strip():
        if not detect_orca_slicer():
            # Nothing installed: installing is the first step, and `plate setup`
            # picks up the paths afterwards, so don't also suggest a config edit.
            return f"OrcaSlicer is not configured. {orca_install_hint()}"
        return 'OrcaSlicer is not configured. Run `plate setup`, or set "orca_slicer" in your config.json.'
    expanded = _expand_path(path)
    display = _display_path(expanded)
    if not os.path.exists(expanded):
        message = f"OrcaSlicer not found at {display}"
        # Nothing anywhere on this machine — a config edit cannot fix that.
        if not detect_orca_slicer():
            message += f". {orca_install_hint()}"
        return message
    if sys.platform != "win32" and not os.access(expanded, os.X_OK):
        return (
            f"OrcaSlicer is not executable at {display}; run `chmod +x {display}` or update orca_slicer in config.json."
        )
    return None


@lru_cache(maxsize=1024)
def _profile_compatible_state(path: str, compatible_printer: str | None) -> str:
    """Return ``"match"``, ``"mismatch"``, or ``"unspecified"`` for *path*."""
    if not compatible_printer:
        return "unspecified"
    try:
        with open(path, encoding="utf-8") as f:
            content = f.read()

        # Fast-path string match when compatible_printers isn't even present.
        if "compatible_printers" not in content:
            return "unspecified"

        data = json.loads(content)
    except (OSError, ValueError):
        return "unspecified"
    if not isinstance(data, dict):
        return "unspecified"
    compatible = data.get("compatible_printers")
    if not isinstance(compatible, list) or not compatible:
        return "unspecified"
    return "match" if compatible_printer in compatible else "mismatch"


def _process_profile_compatible(path: str, compatible_printer: str | None) -> bool:
    return _profile_compatible_state(path, compatible_printer) == "match"


def normalize_quality(quality: object) -> str:
    """Normalize a ``--quality`` value by trimming whitespace and lowercasing."""
    return str(quality).strip().lower()


_NUMERIC_LAYER_HEIGHT_RE = re.compile(r"0\.[0-9]+")


def _is_valid_numeric_layer_height(value: str) -> bool:
    """True when *value* is a positive ``0.<digits>`` layer height string."""
    return bool(_NUMERIC_LAYER_HEIGHT_RE.fullmatch(value)) and float(value) > 0


def quality_map_for(model_code: str) -> dict[str, str]:
    """The preset each ``--quality`` word names for the printer whose preset token is ``model_code``.

    These are the names the P1/X1/A1 line uses. The 2025 printers name some
    presets differently (0.12 is "High Quality", there is no 0.28 mm "Extra
    Draft"); when the named file is not there, ``_discover_process_profile``
    finds the preset of that height the model does have.
    """
    return {
        "draft": f"0.28mm Extra Draft @BBL {model_code}",
        "standard": f"0.20mm Standard @BBL {model_code}",
        "high": f"0.12mm Fine @BBL {model_code}",
        "fine": f"0.12mm Fine @BBL {model_code}",
        "0.28": f"0.28mm Extra Draft @BBL {model_code}",
        "0.20": f"0.20mm Standard @BBL {model_code}",
        "0.12": f"0.12mm Fine @BBL {model_code}",
        "0.16": f"0.16mm Optimal @BBL {model_code}",
        "0.24": f"0.24mm Draft @BBL {model_code}",
    }


def validate_quality_choice(raw_quality: object, model_code: str = "P1P") -> tuple[str | None, list[str], list[str]]:
    """Validate ``--quality``, returning ``(error_message, valid_qualities, suggestions)``."""
    quality_map = quality_map_for(model_code)
    valid_qualities = list(quality_map.keys())
    requested_quality = normalize_quality(raw_quality)
    if requested_quality in quality_map or _is_valid_numeric_layer_height(requested_quality):
        return None, valid_qualities, []
    suggestions = difflib.get_close_matches(requested_quality, valid_qualities, n=3)
    hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
    message = (
        f"Invalid --quality '{display_safe(raw_quality)}'.{hint} "
        "Valid choices: draft, standard, high, fine (or a numeric layer height like 0.12, 0.16, 0.20, 0.24, 0.28)."
    )
    return message, valid_qualities, suggestions


# Quality words to prefer after the requested one when a height has no preset of
# the requested name. The 2025 printers call their 0.16 mm presets "Standard",
# "Balanced Quality" or "High Quality" where older ones say "Optimal".
_EXTRA_QUALITY_WORDS = {"0.16": ("Standard", "Balanced Quality", "High Quality")}


def _discover_process_profile(
    quality_arg: str,
    quality_map: dict[str, str],
    model_code: str = "P1P",
    compatible_printer: str | None = None,
    profiles_dir: str | None = None,
    fallback: bool = True,
) -> str | None:
    """Find the process profile for ``quality_arg`` on this printer.

    With ``fallback=False`` a layer height with no profile returns ``None``
    instead of borrowing the 0.20 mm standard one.

    A file belongs to the model when its name ends in ``@BBL <model_code>``
    exactly (``"A1"`` must not match ``"... @BBL A1M"``), or when its
    ``compatible_printers`` lists ``compatible_printer`` -- how the P1S, X1 and
    X1E borrow the X1C profiles. Among the matches for the layer height the one
    named with the requested quality word ("Standard", "Fine", ...) wins, then
    the model's own profile, then the name; the old first-match-in-directory
    order picked ``0.20mm Bambu Support W @BBL X1C`` (a support-material
    profile) for every standard P1S/X1/X1E slice. Falls back to the 0.20 mm
    standard profile; never borrows another model's profile.
    """
    if profiles_dir is None:
        from bambu_cli.context import current_settings

        profiles_dir = current_settings().profiles_dir
    quality_arg = normalize_quality(quality_arg)
    requested = quality_map.get(quality_arg, f"0.20mm Standard @BBL {model_code}")
    layer_height = quality_arg if quality_arg.startswith("0.") else requested.split(" ")[0]
    if not fallback:
        try:
            # "0.1" must mean 0.10mm, not the prefix of 0.12mm.
            value = float(quality_arg)
            # Profiles come in steps of 0.01 mm. 0.125 must not round to a 0.12 mm profile
            # (or 0.13) that was never asked for: it stays 0.125mm, which no profile has.
            layer_height = f"{value:.2f}mm" if abs(value * 100 - round(value * 100)) < 1e-6 else f"{quality_arg}mm"
        except ValueError:
            pass
    requested_parts = requested.split(" @BBL ")[0].split(" ", 1)
    quality_word = requested_parts[1] if len(requested_parts) > 1 else None
    proc_dir = os.path.join(profiles_dir, "process")
    if not os.path.isdir(proc_dir):
        return None
    try:
        entries = sorted(os.listdir(proc_dir))
    except OSError:
        return None
    files: list[str] = []
    for f in entries:
        if not f.endswith(".json"):
            continue
        if "nozzle" in f and (
            not compatible_printer or not _process_profile_compatible(os.path.join(proc_dir, f), compatible_printer)
        ):
            continue
        files.append(f)

    def owns(name: str) -> bool:
        return name[: -len(".json")].endswith(f"@BBL {model_code}")

    def compat_state(name: str) -> str:
        if not compatible_printer:
            return "unspecified"
        return _profile_compatible_state(os.path.join(proc_dir, name), compatible_printer)

    def usable(name: str) -> bool:
        state = compat_state(name)
        if state == "match":
            return True
        if state == "mismatch":
            return False
        return owns(name)

    def choose(prefix: str, words: tuple[str, ...], *, require_word: bool = False) -> str | None:
        matches = [f for f in files if f.startswith(prefix) and usable(f)]
        if not matches:
            return None

        def compat_rank(name: str) -> int:
            state = compat_state(name)
            return 0 if state == "match" else (1 if state == "unspecified" else 2)

        def word_rank(name: str) -> int:
            for rank, word in enumerate(words):
                if f" {word} @BBL " in name:
                    return rank
            return len(words)

        if require_word and words:
            matches = [f for f in matches if word_rank(f) < len(words)]
            if not matches:
                return None

        return min(matches, key=lambda f: (compat_rank(f), word_rank(f), not owns(f), f))

    # What to try, in order. The requested quality's own height comes first.
    # "draft" then also tries 0.24 mm: the 2025 printers have no 0.28 mm
    # "Extra Draft", so their coarsest preset is "0.24mm Standard". Asking for
    # draft there is a normal request, not a missing profile, so no warning.
    wanted_words = (quality_word,) if quality_word else ()
    attempts = [(layer_height, wanted_words + _EXTRA_QUALITY_WORDS.get(layer_height[:4], ()))]
    if quality_arg == "draft":
        attempts.append(("0.24mm", ("Standard",)))
    for prefix, words in attempts:
        process_file = choose(prefix, words)
        if process_file:
            logger.debug(f"Profile auto-discovered: {process_file}")
            return os.path.join(proc_dir, process_file)
    if not fallback:
        return None
    process_file = choose("0.20mm", ("Standard",))
    if process_file:
        logger.warning(f"⚠️  Requested quality not found, using: {process_file}")
        return os.path.join(proc_dir, process_file)
    # Non-0.4 nozzles (0.2, 0.6, 0.8) have no 0.20 mm presets at all; fall back
    # across compatible presets by quality word (preferring half-nozzle height
    # for Standard, e.g. 0.10mm for 0.2 nozzle).
    if compatible_printer:
        nozzle_match = re.search(r"(\d+\.\d+)\s+nozzle$", compatible_printer)
        half_nozzle = f"{float(nozzle_match.group(1)) / 2:.2f}mm" if nozzle_match else ""
        nozzle_attempts: list[tuple[str, tuple[str, ...], bool]] = []
        if quality_arg == "draft":
            nozzle_attempts.append(("", ("Extra Draft", "Draft"), True))
        elif quality_arg in ("high", "fine"):
            nozzle_attempts.append(("", ("Fine", "High Quality"), True))
        if half_nozzle:
            nozzle_attempts.append((half_nozzle, ("Standard",), False))
        nozzle_attempts.append(("", ("Standard",), True))
        nozzle_attempts.append(("", (), False))
        for prefix, words, require_word in nozzle_attempts:
            process_file = choose(prefix, words, require_word=require_word)
            if process_file:
                if quality_arg != "standard":
                    logger.warning(f"⚠️  Requested quality not found, using: {process_file}")
                else:
                    logger.debug(f"Profile auto-discovered: {process_file}")
                return os.path.join(proc_dir, process_file)
    # No profile for this model at all. Borrowing another model's tuned speeds
    # and accelerations for a different machine is not an option; report it.
    logger.error(f"No slicer profiles for {model_code} found in {proc_dir}")
    return None


def _available_layer_heights(profiles_dir: str, model_code: str, compatible_printer: str | None) -> list[str]:
    """Layer heights (e.g. ``0.12``) that have a process profile for this printer."""
    proc_dir = os.path.join(profiles_dir, "process")
    if not os.path.isdir(proc_dir):
        return []
    heights: set[str] = set()
    try:
        entries = os.listdir(proc_dir)
    except OSError:
        return []
    for name in entries:
        if not name.endswith(".json"):
            continue
        state = (
            _profile_compatible_state(os.path.join(proc_dir, name), compatible_printer)
            if compatible_printer
            else "unspecified"
        )
        if "nozzle" in name and state != "match":
            continue
        match = re.match(r"(\d+\.\d+)mm", name)
        if not match:
            continue
        if state == "match" or (state != "mismatch" and name[: -len(".json")].endswith(f"@BBL {model_code}")):
            heights.add(match.group(1))
    return sorted(heights)


def machine_profile_path(profiles_dir: str, full_model_name: str, nozzle_size: str) -> str:
    """Where the machine profile for this printer and nozzle sits in a loose tree.

    ``profiles_dir`` is the folder ``resolve_profiles_dir`` returned. ``plate
    slice`` and ``plate preflight`` both look here, so a preflight pass means
    the slice will find the same file.
    """
    return os.path.join(profiles_dir, "machine", f"{full_model_name} {nozzle_size} nozzle.json")


# Fields of a profile JSON that describe the preset itself. An included preset
# contributes its settings, never its identity.
_PRESET_BOOKKEEPING_KEYS = frozenset(
    {
        "type",
        "name",
        "from",
        "instantiation",
        "setting_id",
        "filament_id",
        "base_id",
        "description",
        "version",
        "renamed_from",
        "inherits",
        "include",
    }
)


def _load_flattened_profile(path: str) -> dict:
    """Load an OrcaSlicer profile with its ``inherits`` and ``include`` presets merged in.

    OrcaSlicer does not resolve ``inherits`` for a profile loaded from a temp
    file outside its profiles tree. Every inherited value then falls back to a
    generic default without a warning: measured on 2026-09-22, a PETG slice
    lost 50 process settings (acceleration 500 instead of 10000, no
    elephant-foot compensation) and 12 filament settings (``filament_type`` came
    out as PLA, nozzle 200 C). So parents are merged here, child keys winning,
    and ``inherits`` is dropped. A parent is looked up next to its child (same
    kind directory); a missing parent leaves the reference in place, and a
    cycle is an error rather than infinite recursion.

    OrcaSlicer 2.5 added ``include``: a list of presets whose settings are laid
    over the parent's and under the profile's own, in the order listed. Bambu's
    2.5.x machine profiles take their start, end, filament-change, layer-change
    and time-lapse G-code only from such includes, so a missing one is an error
    here: leaving it out would slice with the generic start G-code.
    """
    real_dir = os.path.realpath(os.path.dirname(path))
    parent_dir = os.path.dirname(real_dir)
    # Loose 2.5.x filament presets sit in filament/<model>/ while their @base parent lives in filament/.
    base_dir = (
        parent_dir
        if os.path.basename(parent_dir) == "filament"
        and os.path.basename(real_dir) not in ("process", "machine", "filament")
        else real_dir
    )

    def _is_valid_ref(reference: object) -> bool:
        if not isinstance(reference, str) or not reference.strip():
            return False
        if "\\" in reference or (os.altsep and os.altsep in reference):
            return False
        if reference.startswith("/") or reference.endswith("/") or os.path.isabs(reference):
            return False
        if len(reference) >= 2 and reference[1] == ":" and reference[0].isalpha():
            return False
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in reference):
            return False
        parts = reference.split("/")
        return all(part and part not in (".", "..") for part in parts)

    def _inside_base(candidate: str) -> bool:
        real_candidate = os.path.realpath(candidate)
        try:
            return os.path.commonpath([base_dir, real_candidate]) == base_dir and real_candidate != base_dir
        except ValueError:
            return False

    def _sibling(current: str, reference: object, field: str) -> str:
        if not _is_valid_ref(reference):
            raise ValueError(f"invalid profile {field} reference: {reference!r}")
        assert isinstance(reference, str)
        parts = reference.split("/")
        current_dir = os.path.dirname(current)
        search_dirs = [current_dir]
        if os.path.realpath(current_dir) != base_dir:
            search_dirs.append(base_dir)
        candidates: list[str] = []
        for search_dir in search_dirs:
            direct = os.path.join(search_dir, *parts) + ".json"
            candidates.append(direct)
            if len(parts) > 1:
                mapped = os.path.join(search_dir, f"{reference.replace('/', ' ')}.json")
                candidates.append(mapped)
        for candidate in candidates:
            if not _inside_base(candidate):
                raise ValueError(f"profile {field} escapes profiles directory: {reference!r}")
        for candidate in candidates:
            if os.path.exists(candidate):
                return candidate
        return candidates[0]

    def _resolve(current: str, chain: tuple[str, ...]) -> dict:
        real = os.path.realpath(current)
        if real in chain:
            raise ValueError(f"profile inherits cycle at {os.path.basename(current)}")
        chain = (*chain, real)
        with open(current, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"invalid profile JSON in {os.path.basename(current)}: expected object")
        merged: dict = {}
        parent = data.get("inherits")
        if parent:
            parent_path = _sibling(current, parent, "inherits")
            if os.path.exists(parent_path):
                merged = _resolve(parent_path, chain)
                del data["inherits"]
            else:
                logger.debug(
                    f"Profile {os.path.basename(current)} inherits missing parent {parent!r}; keeping reference"
                )
        includes = data.pop("include", None)
        if includes:
            if not isinstance(includes, list):
                raise ValueError(f"invalid profile include list in {os.path.basename(current)}")
            for reference in includes:
                include_path = _sibling(current, reference, "include")
                if not os.path.exists(include_path):
                    raise ValueError(
                        f"profile {os.path.basename(current)} includes {reference!r}, which is not in the profiles directory"
                    )
                included = _resolve(include_path, chain)
                merged.update({k: v for k, v in included.items() if k not in _PRESET_BOOKKEEPING_KEYS})
        merged.update(data)
        return merged

    return _resolve(path, ())


# What every Bambu printer definition in OrcaSlicer's BBL profiles declares.
FALLBACK_BED_TYPE = "Textured PEI Plate"


def _default_bed_type(profiles_dir: str, full_model_name: str) -> str:
    """The plate OrcaSlicer's GUI assumes for this printer (``default_bed_type``).

    It lives in the printer definition (``machine/Bambu Lab P1P.json``), which a
    CLI slice never loads, so without it OrcaSlicer slices for its own default,
    the Cool Plate -- where Bambu's PETG and ABS profiles set 0 C (unsupported)
    and the bed would not be heated at all.
    """
    path = os.path.join(profiles_dir, "machine", f"{full_model_name}.json")
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f).get("default_bed_type")
    except (OSError, ValueError, AttributeError):
        return FALLBACK_BED_TYPE
    return value if isinstance(value, str) and value else FALLBACK_BED_TYPE


def _create_temp_profiles(
    process: str, filament: str, args: argparse.Namespace, *, bed_type: str | None = None
) -> tuple[IO[str], IO[str]]:
    """Create temporary process and filament profiles with overrides.

    ``bed_type`` becomes the process ``curr_bed_type`` (the plate the filament's
    bed temperature is read for) unless an override sets it.
    """
    infill = getattr(args, "infill", 15)
    pattern = getattr(args, "pattern", "3dhoneycomb")
    supports = getattr(args, "supports", False)
    # None (the default) keeps the filament profile's own temperatures. They used
    # to default to 220/60 and overwrite every filament: PETG and ABS printed at
    # PLA temperatures unless the caller passed --nozzle-temp/--bed-temp.
    nozzle_temp = getattr(args, "nozzle_temp", None)
    bed_temp = getattr(args, "bed_temp", None)
    support_type = getattr(args, "support_type", None)
    support_interface_density = getattr(args, "support_interface_density", None)
    walls = getattr(args, "walls", None)
    wall_type = getattr(args, "wall_type", None)
    top_layers = getattr(args, "top_layers", None)
    bottom_layers = getattr(args, "bottom_layers", None)
    support_interface_pattern = getattr(args, "support_interface_pattern", None)
    accel_wall = getattr(args, "accel_wall", None)
    accel_wall_outer = getattr(args, "accel_wall_outer", None)
    accel_infill = getattr(args, "accel_infill", None)
    accel_travel = getattr(args, "accel_travel", None)
    accel_first_layer = getattr(args, "accel_first_layer", None)

    created: list[IO[str]] = []
    try:
        tmp_process = tempfile.NamedTemporaryFile(  # noqa: SIM115 — handle outlives block; cleaned up by caller
            mode="w", suffix=".json", delete=False, prefix="proc_", encoding="utf-8"
        )
        created.append(tmp_process)
        proc_data = _load_flattened_profile(process)
        if bed_type:
            proc_data["curr_bed_type"] = bed_type
        proc_data["sparse_infill_density"] = f"{infill}%"
        proc_data["sparse_infill_pattern"] = pattern
        proc_data["enable_support"] = "1" if supports else "0"

        if support_type:
            proc_data["support_style"] = support_type
        if support_interface_density is not None:
            proc_data["support_interface_density"] = f"{support_interface_density}%"
        if support_interface_pattern:
            proc_data["support_interface_pattern"] = support_interface_pattern
        if walls is not None:
            proc_data["wall_loops"] = str(walls)
        if wall_type:
            wall_type = _normalize_wall_type(wall_type)
            proc_data["wall_generator"] = "arachne" if wall_type == "normal" else "classic"
        if top_layers is not None:
            proc_data["top_shell_layers"] = str(top_layers)
        if bottom_layers is not None:
            proc_data["bottom_shell_layers"] = str(bottom_layers)

        # Acceleration settings
        if accel_wall is not None:
            proc_data["inner_wall_acceleration"] = str(accel_wall)
        if accel_wall_outer is not None:
            proc_data["outer_wall_acceleration"] = str(accel_wall_outer)
        if accel_infill is not None:
            proc_data["sparse_infill_acceleration"] = str(accel_infill)
        if accel_travel is not None:
            proc_data["travel_acceleration"] = str(accel_travel)
        if accel_first_layer is not None:
            proc_data["initial_layer_acceleration"] = str(accel_first_layer)

        # Named convenience flags (sugar over the generic override machinery).
        layer_height = getattr(args, "layer_height", None)
        if isinstance(layer_height, (int, float)) and not isinstance(layer_height, bool):
            proc_data["layer_height"] = str(layer_height)
        brim = getattr(args, "brim", None)
        if isinstance(brim, (int, float)) and not isinstance(brim, bool):
            proc_data["brim_width"] = str(brim)
            proc_data["brim_type"] = "no_brim" if brim == 0 else "outer_only"
        speed = getattr(args, "speed", None)
        if isinstance(speed, (int, float)) and not isinstance(speed, bool):
            for key in ("outer_wall_speed", "inner_wall_speed", "sparse_infill_speed"):
                proc_data[key] = str(speed)
        first_layer_height = getattr(args, "first_layer_height", None)
        if isinstance(first_layer_height, (int, float)) and not isinstance(first_layer_height, bool):
            proc_data["initial_layer_print_height"] = str(first_layer_height)
        seam_position = getattr(args, "seam_position", None)
        if seam_position:
            proc_data["seam_position"] = seam_position
        ironing = getattr(args, "ironing", None)
        if ironing:
            proc_data["ironing_type"] = "no ironing" if ironing == "none" else ironing
        support_threshold = getattr(args, "support_threshold", None)
        if isinstance(support_threshold, (int, float)) and not isinstance(support_threshold, bool):
            proc_data["support_threshold_angle"] = str(support_threshold)

        # Generic process overrides (--set / --settings-json) win over the named
        # flags above; unknown keys warn but still pass through to OrcaSlicer.
        profiles_dir: str | None = None
        proc_overrides = _generic_section_overrides(args, "process")
        if proc_overrides:
            profiles_dir = _profiles_dir_from_process(process)
            _warn_unknown_keys(proc_overrides, _known_setting_keys(profiles_dir, "process"), "process")
            for key, value in proc_overrides.items():
                proc_data[key] = _coerce_override_value(proc_data.get(key), value)

        json.dump(proc_data, tmp_process)
        tmp_process.close()

        # Copy filament profile and merge overrides
        tmp_filament = tempfile.NamedTemporaryFile(  # noqa: SIM115 — handle outlives block; cleaned up by caller
            mode="w", suffix=".json", delete=False, prefix="fil_", encoding="utf-8"
        )
        created.append(tmp_filament)
        fil_data = _load_flattened_profile(filament)

        if nozzle_temp is not None:
            nozzle_temp_str_list = [str(nozzle_temp)]
            fil_data["nozzle_temperature"] = nozzle_temp_str_list
            fil_data["nozzle_temperature_initial_layer"] = nozzle_temp_str_list

        if bed_temp is not None:
            bed_temp_str_list = [str(bed_temp)]
            from bambu_cli.constants import BED_PLATE_TYPES

            for plate in BED_PLATE_TYPES:
                fil_data[plate] = bed_temp_str_list
                fil_data[f"{plate}_initial_layer"] = bed_temp_str_list

        # Named filament convenience flags (fan_max_speed is a per-extruder list).
        fan_speed = getattr(args, "fan_speed", None)
        if isinstance(fan_speed, (int, float)) and not isinstance(fan_speed, bool):
            fil_data["fan_max_speed"] = [str(fan_speed)]
        flow_ratio = getattr(args, "flow_ratio", None)
        if isinstance(flow_ratio, (int, float)) and not isinstance(flow_ratio, bool):
            # Orca's filament profile key is `filament_flow_ratio` (the bare
            # `flow_ratio` is a process-level setting and would be ignored here).
            fil_data["filament_flow_ratio"] = str(flow_ratio)

        # Generic filament overrides (--set-filament / --settings-json). Temp
        # keys were already range-checked in _validate_slice_options, so a value
        # reaching here is within the printer-safety bounds.
        fil_overrides = _generic_section_overrides(args, "filament")
        if fil_overrides:
            if profiles_dir is None:
                profiles_dir = _profiles_dir_from_process(process)
            _warn_unknown_keys(fil_overrides, _known_setting_keys(profiles_dir, "filament"), "filament")
            for key, value in fil_overrides.items():
                fil_data[key] = _coerce_override_value(fil_data.get(key), value)

        json.dump(fil_data, tmp_filament)
        tmp_filament.close()
    except Exception:
        for tmp in created:
            try:
                tmp.close()
            except Exception:
                pass
            try:
                os.unlink(tmp.name)
            except OSError:
                pass
        raise

    return tmp_process, tmp_filament


# OrcaSlicer's own test for an extruder reset in the layer-change G-code.
_G92_E0_RE = re.compile(r"^[ \t]*[gG]92[ \t]*[eE](0(\.0*)?|\.0+)[ \t]*(;.*)?$", re.MULTILINE)


def _ensure_layer_extruder_reset(machine: dict) -> None:
    """Add ``G92 E0`` to the layer-change G-code when relative extrusion needs it.

    OrcaSlicer refuses to slice with relative E unless a layer-change hook
    resets the extruder. Bambu's X1/P1 profiles include the reset; the A1 and
    A1 mini profiles rely on an exemption the OrcaSlicer CLI does not apply, so
    every A1/A1 mini slice failed. With relative extrusion the reset only zeroes
    a counter; nothing moves.
    """
    if str(machine.get("use_relative_e_distances", "1")).strip("[]'\" ") == "0":
        return
    raw_before = machine.get("before_layer_change_gcode")
    before = raw_before if isinstance(raw_before, str) else ""
    raw_layer = machine.get("layer_change_gcode")
    if raw_layer is not None and not isinstance(raw_layer, str):
        return
    layer = raw_layer or ""
    if _G92_E0_RE.search(f"{before}\n{layer}"):
        return
    machine["layer_change_gcode"] = f"{layer.rstrip(chr(10))}\nG92 E0\n" if layer else "G92 E0\n"


def _create_temp_machine(machine_path: str, profiles_dir: str) -> IO[str]:
    """Create a temp machine profile with its ``inherits`` chain flattened.

    OrcaSlicer resolves ``inherits`` relative to its own preset locations, which
    a temp file outside the profiles dir defeats — so parents are merged in here
    (child keys win) and the ``inherits`` key dropped. A parent missing on disk
    leaves the reference intact for Orca to resolve by name. Open/parse errors
    propagate; the caller reports them as profile-preparation failures.
    """

    resolved = _load_flattened_profile(machine_path)
    _ensure_layer_extruder_reset(resolved)
    tmp_machine = tempfile.NamedTemporaryFile(  # noqa: SIM115 — handle outlives block; cleaned up by caller
        mode="w", suffix=".json", delete=False, prefix="mach_", encoding="utf-8"
    )
    try:
        json.dump(resolved, tmp_machine)
        tmp_machine.close()
    except Exception:
        try:
            tmp_machine.close()
        except Exception:
            pass
        try:
            os.unlink(tmp_machine.name)
        except OSError:
            pass
        raise
    return tmp_machine
