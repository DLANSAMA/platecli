"""The `slice` command: orchestrate convert → profiles → OrcaSlicer → finalize."""

from __future__ import annotations

import argparse
import difflib
import os
import re
import shutil
import subprocess
import tempfile

from bambu_cli.argutils import build_next_command, format_plate_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.config import MODEL_MAPPING, get_slicer_timeout, supported_models_text
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR, EXIT_FILE_ERROR, EXIT_TIMEOUT
from bambu_cli.context import current_settings, get_current, require_printer_model
from bambu_cli.errors import BambuError, FileError
from bambu_cli.logging_utils import logger
from bambu_cli.mesh import is_3mf_sliced
from bambu_cli.operation import OperationControl, call_with_control
from bambu_cli.paths import display_path as _display_path
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.printer_models import dual_nozzle_slice_refusal
from bambu_cli.slicer import output as _slicer_output
from bambu_cli.slicer.options import (
    _directory_input_message,
    _is_directory_input,
    _sliced_output_path,
    _validate_slice_options,
    setting_catalog,
)
from bambu_cli.slicer.orca import _build_orcaslicer_cmd, _run_orcaslicer
from bambu_cli.slicer.orientation import apply_orientation, asks_to_turn, presliced_refusal
from bambu_cli.slicer.output import _finalize_slice, _output_snapshot
from bambu_cli.slicer.packed_profiles import packed_cache_path, resolve_profiles_dir
from bambu_cli.slicer.profiles import (
    _available_layer_heights,
    _create_temp_machine,
    _create_temp_profiles,
    _default_bed_type,
    _discover_process_profile,
    _profile_compatible_state,
    _profiles_dir_diagnostic,
    _slicer_executable_problem,
    machine_profile_path,
    min_orca_hint,
    normalize_quality,
    quality_map_for,
    validate_quality_choice,
)
from bambu_cli.slicer.step_convert import _convert_step_to_stl
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import _ensure_output_dir, emit_json_error


def _produced_is_accepted(result, produced: str, is_valid_3mf: bool | None = None) -> bool:
    """True when the work-dir file is a result ``_finalize_slice`` would accept."""
    from bambu_cli.slicer.output import SliceOutcome, _classify_slice_result

    size = os.path.getsize(produced)
    if size <= 0:
        valid = False
    elif is_valid_3mf is not None:
        valid = is_valid_3mf
    else:
        valid = _slicer_output._is_valid_sliced_3mf(produced)
    outcome = _classify_slice_result(
        returncode=result.returncode if result is not None else -1,
        stdout_stderr=((result.stdout or "") + (result.stderr or "")) if result is not None else "",
        fresh=True,
        file_exists=True,
        file_size=size,
        is_valid_3mf=valid,
    )
    return outcome in (SliceOutcome.SUCCESS, SliceOutcome.BENIGN_GL_WARNING)


def _filament_display_name(filename: str) -> str:
    base = os.path.basename(filename)
    stem = base[: -len(".json")] if base.endswith(".json") else base
    return stem.replace(" @base", "").strip()


def _suggest_filaments(requested: str, available: list[str], n: int = 3) -> list[str]:
    """Return close-matching filament display names for *requested*."""
    query = str(requested).strip().lower()
    if not query or not available:
        return []
    key_to_names: dict[str, list[str]] = {}
    for name in available:
        lower = name.lower()
        key_to_names.setdefault(lower, []).append(name)
        if lower.startswith("bambu "):
            short = lower[len("bambu ") :]
            if short:
                key_to_names.setdefault(short, []).append(name)
    matched_keys = difflib.get_close_matches(query, list(key_to_names.keys()), n=max(n * 2, 6))
    suggestions: list[str] = []
    seen: set[str] = set()
    for key in matched_keys:
        for name in key_to_names[key]:
            if name not in seen:
                seen.add(name)
                suggestions.append(name)
                if len(suggestions) >= n:
                    return suggestions
    return suggestions


class _AmbiguousFilament(Exception):
    """A filament name that fits several different materials, with the names to choose from."""

    def __init__(self, requested: str, choices: list[str]) -> None:
        super().__init__(requested)
        self.requested = requested
        self.choices = choices


_FILAMENT_TAG_RE = re.compile(r"\s+@(?:bbl\b.*|\d+(?:\.\d+)?\s+nozzle)$", re.IGNORECASE)
_FILAMENT_WORD_RE = re.compile(r"[a-z0-9]+\+*")  # "PLA+" is not "PLA"
# OrcaSlicer's internal parents ("fdm_filament_pet"): inherited from, never printed with.
_FILAMENT_TEMPLATE_PREFIX = "fdm_"


def _filament_words(text: str) -> list[str]:
    return _FILAMENT_WORD_RE.findall(text.lower())


def _words_inside(needle: list[str], haystack: list[str]) -> bool:
    """True when *needle* appears in *haystack* as whole words, in order and side by side."""
    n = len(needle)
    return bool(n) and any(haystack[i : i + n] == needle for i in range(len(haystack) - n + 1))


def _resolve_filament_profile(
    filament_dir: str,
    requested_filament_name: str,
    model_code: str | None = None,
    compatible_printer: str | None = None,
) -> tuple[str | None, list[str]]:
    """Resolve *requested_filament_name* inside *filament_dir*.

    Scans top-level ``*.json`` files and 1-level ``<model>/*.json`` folders
    (used by loose OrcaSlicer 2.5.x source installs). When *model_code* or
    *compatible_printer* is given and the request does not explicitly ask for
    ``@base`` or ``@BBL``, prefers profiles whose ``compatible_printers``
    explicitly matches *compatible_printer* and the printer-specific
    ``@BBL <model_code>`` preset over ``@base``.

    A name matches whole words only (``PET`` does not match ``PETG``). When it
    fits several different materials, ``<name>`` or ``Bambu <name>`` wins if
    there is one, then ``<name> Basic`` (so ``PETG`` is ``Bambu PETG Basic``);
    otherwise :class:`_AmbiguousFilament` lists the choices instead of guessing.
    A name with ``@`` in it is matched as written against the file name.

    Returns ``(matched_path_or_none, available_profile_names)``.
    """
    if not os.path.isdir(filament_dir):
        return None, []

    all_json: list[str] = []
    try:
        entries = sorted(os.listdir(filament_dir))
    except OSError:
        return None, []
    for entry in entries:
        full = os.path.join(filament_dir, entry)
        if entry.startswith(_FILAMENT_TEMPLATE_PREFIX):
            continue
        if entry.endswith(".json"):
            if os.path.isfile(full):
                all_json.append(entry)
        elif not entry.startswith(".") and os.path.isdir(full):
            try:
                sub_entries = sorted(os.listdir(full))
            except OSError:
                continue
            for sub in sub_entries:
                if sub.startswith(_FILAMENT_TEMPLATE_PREFIX):
                    continue
                if sub.endswith(".json") and os.path.isfile(os.path.join(full, sub)):
                    all_json.append(os.path.join(entry, sub))

    available_names = sorted({_filament_display_name(f) for f in all_json if _filament_display_name(f)})
    requested_filament = str(requested_filament_name).strip().lower()
    explicit_tag = "@base" in requested_filament or "@bbl" in requested_filament
    if not requested_filament:
        files: list[str] = []
    elif "@" in requested_filament:
        files = [f for f in all_json if requested_filament in os.path.basename(f).lower()]
    else:
        wanted = _filament_words(requested_filament)
        files = [f for f in all_json if _words_inside(wanted, _filament_words(_filament_display_name(f)))]
    model_tag = f" @bbl {model_code.strip().lower()}" if model_code and model_code.strip() else ""
    exact_stems = {requested_filament, f"bambu {requested_filament}"}

    def _filament_rank(rel_path: str) -> tuple[bool, int, bool, bool, int, str]:
        base_name = os.path.basename(rel_path)
        base_lower = base_name.lower()
        display = _filament_display_name(base_name).lower()
        stem_no_tag = re.sub(r"\s+@(?:bbl\b.*|\d+(?:\.\d+)?\s+nozzle)$", "", display).strip()
        if explicit_tag:
            compat_rank = 1
            is_model = False
        else:
            if compatible_printer:
                state = _profile_compatible_state(os.path.join(filament_dir, rel_path), compatible_printer)
                compat_rank = 0 if state == "match" else (1 if state == "unspecified" else 2)
            else:
                compat_rank = 1
            is_model = bool(model_tag and base_lower[: -len(".json")].endswith(model_tag))
        is_base = "@base" in base_lower
        return (stem_no_tag not in exact_stems, compat_rank, not is_model, not is_base, len(base_name), rel_path)

    if files:
        candidates = files
        if "@" not in requested_filament:
            stems = {_FILAMENT_TAG_RE.sub("", _filament_display_name(f)).strip().lower() for f in files}
            if len(stems) > 1:
                plain = " ".join(_filament_words(requested_filament))
                for wanted_stems in ({plain, f"bambu {plain}"}, {f"{plain} basic", f"bambu {plain} basic"}):
                    chosen = [
                        f
                        for f in files
                        if " ".join(_filament_words(_FILAMENT_TAG_RE.sub("", _filament_display_name(f))))
                        in wanted_stems
                    ]
                    if chosen:
                        candidates = chosen
                        break
                else:
                    names = sorted({_FILAMENT_TAG_RE.sub("", _filament_display_name(f)).strip() for f in files})
                    raise _AmbiguousFilament(str(requested_filament_name), names)
        best = min(candidates, key=_filament_rank)
        if len(files) > 1:
            logger.warning(
                f"⚠️  Filament '{display_safe(requested_filament_name)}' matched {len(files)} profiles; using {best}"
            )
        return os.path.join(filament_dir, best), available_names

    return None, available_names


def _list_settings(args: argparse.Namespace, settings) -> str:
    """Discovery: dump every settable OrcaSlicer process/filament key + example.

    This is the agent-facing surface — an agent reads this once to learn the full
    override vocabulary, then drives it via ``--set`` / ``--set-filament``.
    """
    from bambu_cli.utils import emit_json

    profiles_dir = settings.profiles_dir
    # A packed install (OrcaSlicer 2.5.x) is read from its unpacked copy; the
    # payload still names the folder the user configured.
    try:
        resolved_profiles_dir = resolve_profiles_dir(profiles_dir)
    except BambuError as exc:
        emit_json_error(
            args,
            "slice",
            exc.exit_code,
            str(exc),
            failed_step="profiles",
            profiles_dir=profiles_dir,
            **exc.extra,
        )
    catalog = setting_catalog(resolved_profiles_dir)
    process = catalog["process"]
    filament = catalog["filament"]
    if not process and not filament:
        logger.warning(
            f"⚠️  No OrcaSlicer profiles found under {_path_for_message(profiles_dir)}; "
            "set 'profiles_dir' in config.json (see 'preflight')."
        )
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import FilamentSettings, ProcessSettings, SliceListSettings

        emit_json(
            SliceListSettings(
                status="ok",
                command="slice",
                action="list_settings",
                profiles_dir=profiles_dir,
                process=ProcessSettings(count=len(process), settings=process),
                filament=FilamentSettings(count=len(filament), settings=filament),
            )
        )
    else:
        # The settings list is DATA, so it goes to stdout while the header and the
        # closing hint stay on stderr as human chrome. Two reasons this is not a
        # logger.info like the rest of the CLI: `logger` writes to stderr, so
        # `slice --list-settings | grep layer_height` silently matched nothing; and
        # Rich wrapped long values (e.g. the `description` key) mid-line, which
        # breaks grep even when stderr is captured. Plain print keeps one setting
        # per line and unwrapped.
        logger.info(f"🔧 Settable OrcaSlicer settings ({len(process)} process, {len(filament)} filament):")
        for key in sorted(process):
            print(f"[process] {key} = {process[key]}")
        for key in sorted(filament):
            print(f"[filament] {key} = {filament[key]}")
        logger.info("   Override any of these with --set KEY=VALUE / --set-filament KEY=VALUE.")
    return profiles_dir


def cmd_slice(
    args: argparse.Namespace,
    *,
    control: OperationControl | None = None,
) -> str:
    """Slice an STL/STEP file into a printable .3mf using OrcaSlicer."""
    settings = current_settings()
    if bool(_namespace_get(args, "list_settings", False)):
        return _list_settings(args, settings)
    if not _namespace_get(args, "file", None):
        # `file` is argparse-optional so `slice --list-settings` needs no model;
        # a normal slice still requires it. Report failed_step="parse" to keep the
        # agent contract identical to argparse's own missing-required-arg error.
        message = "the following arguments are required: file"
        emit_json_error(args, "slice", EXIT_COMMAND_ERROR, message, failed_step="parse")
    resolved_paths = _namespace_get(args, "_resolved_paths", False) is True
    filepath = str(args.file) if resolved_paths else _expand_path(args.file)
    source_filepath = filepath
    if filepath.startswith("-"):
        message = f"Invalid filepath: {_path_for_message(filepath)}"
        emit_json_error(args, "slice", EXIT_FILE_ERROR, message, failed_step="validate", file=source_filepath)
    if not os.path.exists(filepath):
        message = f"File not found: {_path_for_message(filepath)}"
        emit_json_error(args, "slice", EXIT_FILE_ERROR, message, failed_step="validate", file=source_filepath)
    if _is_directory_input(filepath):
        message = _directory_input_message(filepath)
        emit_json_error(args, "slice", EXIT_FILE_ERROR, message, failed_step="validate", file=source_filepath)

    slice_option_error = _validate_slice_options(args)
    if slice_option_error:
        emit_json_error(
            args, "slice", EXIT_COMMAND_ERROR, slice_option_error, failed_step="validate", file=source_filepath
        )
    try:
        # Contradictory flags, or a pose change asked of a pre-sliced 3MF, fail
        # here, before any profile work or STEP conversion. The default (auto)
        # never refuses: a pre-sliced file without flags is sliced as it is.
        if asks_to_turn(args) and filepath.lower().endswith(".3mf") and is_3mf_sliced(filepath):
            raise presliced_refusal(os.path.basename(filepath))
    except BambuError as exc:
        emit_json_error(args, "slice", exc.exit_code, str(exc), failed_step="validate", file=source_filepath)
    copies = getattr(args, "copies", 1)
    orientation_summary: dict | None = None

    step_converted = False
    owns_step_temp = False
    tmp_process = None
    tmp_filament = None
    tmp_machine = None
    result = None
    work_dir = None

    try:
        # Never slice for a missing or guessed printer: G-code built for another
        # model's bed and start sequence can drive the head into the frame.
        if not settings.printer_model:
            try:
                require_printer_model(settings)
            except BambuError as exc:
                emit_json_error(
                    args,
                    "slice",
                    exc.exit_code,
                    str(exc),
                    failed_step="config",
                    file=source_filepath,
                    model=settings.printer_model,
                )
        model_info = MODEL_MAPPING.get(settings.printer_model)
        if model_info is None:
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                f"Unknown printer model '{settings.printer_model}' in config.json. "
                f'Supported models: {supported_models_text()}. Set "model" to one of them '
                "(plate setup --model ...); platecli will not slice for a guessed printer.",
                failed_step="config",
                file=source_filepath,
                model=settings.printer_model,
            )
        dual_refusal = dual_nozzle_slice_refusal(settings.printer_model)
        if dual_refusal:
            # platecli builds single-nozzle jobs only; refuse before any work.
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                dual_refusal,
                failed_step="config",
                file=source_filepath,
                model=settings.printer_model,
            )

        # Auto-convert STEP → STL (OrcaSlicer CLI doesn't support STEP)
        if filepath.lower().endswith((".step", ".stp")):
            provided_stl = getattr(args, "_converted_step_stl", None)
            if (
                isinstance(provided_stl, str)
                and provided_stl
                and os.path.isfile(provided_stl)
                and os.access(provided_stl, os.R_OK)
            ):
                filepath = provided_stl
                step_converted = True
            else:
                new_filepath, success = _convert_step_to_stl(filepath)
                if not success:
                    emit_json_error(
                        args,
                        "slice",
                        EXIT_COMMAND_ERROR,
                        "STEP/STP conversion failed.",
                        failed_step="convert",
                        file=source_filepath,
                    )
                filepath = new_filepath
                step_converted = True
                owns_step_temp = True

        model_code = model_info["token"]
        full_model_name = model_info["full_name"]

        quality_map = quality_map_for(model_code)
        raw_quality = _namespace_get(args, "quality", "standard")
        if raw_quality is None:
            raw_quality = "standard"
        requested_quality = normalize_quality(raw_quality)
        quality_error, valid_qualities, suggestions = validate_quality_choice(raw_quality, model_code=model_code)
        if quality_error:
            emit_json_error(
                args,
                "slice",
                EXIT_COMMAND_ERROR,
                quality_error,
                failed_step="validate",
                file=source_filepath,
                quality=str(raw_quality),
                valid_qualities=valid_qualities,
                suggestions=suggestions,
            )
        numeric_quality = requested_quality not in quality_map
        layer = quality_map.get(requested_quality, f"0.20mm Standard @BBL {model_code}")
        process_file = f"{layer}.json"

        raw_output = _namespace_get(args, "output", None)
        if raw_output:
            outdir = str(raw_output) if resolved_paths else _expand_path(raw_output)
        else:
            outdir = os.path.dirname(os.path.abspath(source_filepath))
        if outdir.startswith("-"):
            message = f"Invalid output directory: {_path_for_message(outdir)}"
            emit_json_error(
                args, "slice", EXIT_COMMAND_ERROR, message, failed_step="validate", file=source_filepath, output=outdir
            )
        try:
            _ensure_output_dir(outdir)
        except BambuError as exc:
            emit_json_error(
                args,
                "slice",
                (getattr(exc, "exit_code", None) or EXIT_FILE_ERROR),
                f"Could not prepare output directory: {_path_for_message(outdir)}",
                failed_step="validate",
                file=source_filepath,
                output=outdir,
            )
        outpath = _sliced_output_path(source_filepath, outdir, copies)
        outfile = os.path.basename(outpath)

        # The machine profile carries the bed size and start G-code, so there is
        # deliberately no fallback to another model or nozzle size: a missing
        # profile is reported below as a config error.
        #
        # Every lookup below reads `profiles_dir`: the configured folder for a
        # loose tree, the unpacked copy for a packed install (OrcaSlicer 2.5.x).
        # Error payloads keep naming settings.profiles_dir, what the user set.
        try:
            profiles_dir = resolve_profiles_dir(settings.profiles_dir)
        except BambuError as exc:
            emit_json_error(
                args,
                "slice",
                exc.exit_code,
                str(exc),
                failed_step="profiles",
                file=source_filepath,
                profiles_dir=settings.profiles_dir,
                **exc.extra,
            )
        packed_cache = packed_cache_path(settings.profiles_dir)
        machine = machine_profile_path(profiles_dir, full_model_name, settings.nozzle_size)
        process = os.path.join(profiles_dir, "process", process_file)

        compatible_printer = f"{full_model_name} {settings.nozzle_size} nozzle"
        filament_dir = os.path.join(profiles_dir, "filament")
        requested_filament_name = _namespace_get(args, "filament", "PLA Basic") or "PLA Basic"
        try:
            filament, available_filaments = _resolve_filament_profile(
                filament_dir,
                requested_filament_name,
                model_code=model_code,
                compatible_printer=compatible_printer,
            )
        except _AmbiguousFilament as exc:
            shown = exc.choices[:8] + (["..."] if len(exc.choices) > 8 else [])
            emit_json_error(
                args,
                "slice",
                EXIT_COMMAND_ERROR,
                f"Filament '{display_safe(requested_filament_name)}' fits several profiles. "
                f"Name one: {', '.join(shown)}.",
                failed_step="validate",
                file=source_filepath,
                filament=str(requested_filament_name),
                suggestions=exc.choices,
            )

        slicer_problem = _slicer_executable_problem(settings.orca_slicer)
        if slicer_problem:
            from bambu_cli.config import detect_orca_slicer

            message = slicer_problem
            # The envelope needs detected_orca, so resolve it before emitting; the human
            # log lines come afterwards so a failing handler cannot eat the envelope.
            detected_orca = detect_orca_slicer()
            if detected_orca and detected_orca != settings.orca_slicer:
                logger.info(
                    f'Detected OrcaSlicer at {_display_path(detected_orca)} — set "orca_slicer" to this in config.json.'
                )
            # With no install anywhere, `message` already says to install it and run
            # `plate setup`; a "update config.json / tools/" hint would contradict that.
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                message,
                failed_step="slicer",
                file=source_filepath,
                orca_slicer=settings.orca_slicer,
                detected_orca_slicer=detected_orca,
            )

        if not os.path.exists(machine):
            hint, detected_profiles = _profiles_dir_diagnostic(settings.profiles_dir)
            if hint:
                logger.info(hint)
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                f"Missing machine profile for {full_model_name} with a {settings.nozzle_size} mm nozzle: "
                f"{_path_for_message(machine)}"
                + (f" (unpacked from {_path_for_message(packed_cache)})" if packed_cache else "")
                + '. Check "model" and "nozzle" in config.json, or point '
                "profiles_dir at an OrcaSlicer install that has this printer." + min_orca_hint(settings.printer_model),
                failed_step="profiles",
                file=source_filepath,
                profile="machine",
                path=machine,
                profiles_dir=settings.profiles_dir,
                detected_profiles_dir=detected_profiles,
            )

        process_incompatible = (
            os.path.exists(process) and _profile_compatible_state(process, compatible_printer) == "mismatch"
        )
        if numeric_quality or not os.path.exists(process) or process_incompatible:
            discovered_process = _discover_process_profile(
                requested_quality,
                quality_map,
                model_code=model_code,
                compatible_printer=compatible_printer,
                profiles_dir=profiles_dir,
                fallback=not numeric_quality,
            )
            if not discovered_process and numeric_quality:
                heights = _available_layer_heights(profiles_dir, model_code, compatible_printer)
                emit_json_error(
                    args,
                    "slice",
                    EXIT_COMMAND_ERROR,
                    f"No {requested_quality} mm process profile for {full_model_name}. "
                    f"Available layer heights: {', '.join(heights) if heights else 'none found'}.",
                    failed_step="validate",
                    file=source_filepath,
                    quality=str(requested_quality),
                    available_layer_heights=heights,
                )
            if not discovered_process:
                hint, detected_profiles = _profiles_dir_diagnostic(settings.profiles_dir)
                if hint:
                    logger.info(hint)
                emit_json_error(
                    args,
                    "slice",
                    EXIT_CONFIG_ERROR,
                    "No slicer process profile found.",
                    failed_step="profiles",
                    file=source_filepath,
                    profiles_dir=settings.profiles_dir,
                    detected_profiles_dir=detected_profiles,
                )
            assert discovered_process is not None  # for type checkers; emit_json_error is NoReturn above
            process = discovered_process
            # Name the preset that is actually sliced with: the summary reads its layer height.
            layer = os.path.basename(process)[: -len(".json")]

        if not filament:
            if available_filaments:
                suggestions = _suggest_filaments(requested_filament_name, available_filaments)
                hint = f" Did you mean: {', '.join(suggestions)}?" if suggestions else ""
                emit_json_error(
                    args,
                    "slice",
                    EXIT_COMMAND_ERROR,
                    f"No filament profile matching '{display_safe(requested_filament_name)}' found in "
                    f"{_path_for_message(filament_dir)}.{hint}",
                    failed_step="validate",
                    file=source_filepath,
                    filament=str(requested_filament_name),
                    suggestions=suggestions,
                )
            hint, detected_profiles = _profiles_dir_diagnostic(settings.profiles_dir)
            if hint:
                logger.info(hint)
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                f"No filament profiles found in {_path_for_message(filament_dir)} "
                f"(requested filament '{display_safe(requested_filament_name)}').",
                failed_step="profiles",
                file=source_filepath,
                profile="filament",
                filament=str(requested_filament_name),
                path=filament_dir,
                profiles_dir=settings.profiles_dir,
                detected_profiles_dir=detected_profiles,
            )

        for path, name in [(machine, "machine"), (filament, "filament")]:
            if not os.path.exists(path):
                message = f"Missing {name} profile: {_path_for_message(path)}"
                # detected_profiles feeds the envelope, so diagnose first, emit, then log.
                hint, detected_profiles = _profiles_dir_diagnostic(settings.profiles_dir)
                if hint:
                    logger.info(hint)
                emit_json_error(
                    args,
                    "slice",
                    EXIT_CONFIG_ERROR,
                    message,
                    failed_step="profiles",
                    file=source_filepath,
                    profile=name,
                    path=path,
                    profiles_dir=settings.profiles_dir,
                    detected_profiles_dir=detected_profiles,
                )

        try:
            tmp_process, tmp_filament = _create_temp_profiles(
                process, filament, args, bed_type=_default_bed_type(profiles_dir, full_model_name)
            )
            tmp_machine = _create_temp_machine(machine, profiles_dir)
        except Exception as exc:
            message = f"Failed to prepare OrcaSlicer profiles: {_exception_for_message(exc)}"
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                message,
                failed_step="profiles",
                file=source_filepath,
            )

        # OrcaSlicer also writes plate_1.gcode and result.json into --outputdir,
        # which was the user's folder (by default the model's own), clobbering
        # same-named files there. It gets a private directory on the same
        # filesystem instead, and only the 3MF is moved out.
        try:
            work_dir = tempfile.mkdtemp(prefix=".plate-slice-", dir=outdir)
        except OSError as exc:
            emit_json_error(
                args,
                "slice",
                EXIT_FILE_ERROR,
                f"Could not prepare output directory: {_path_for_message(outdir)}: {_exception_for_message(exc)}",
                failed_step="validate",
                file=source_filepath,
                output=outdir,
            )
        try:
            oriented = apply_orientation(args, filepath, work_dir, display_name=os.path.basename(source_filepath))
        except BambuError as exc:
            emit_json_error(
                args, "slice", exc.exit_code, str(exc), failed_step=exc.failed_step or "orient", file=source_filepath
            )
        orientation_summary = oriented.summary
        # Compatibility mirror for callers/tests inspecting the input namespace;
        # production orchestrators read ``SliceResult.orientation`` instead.
        args.orientation_result = orientation_summary
        cmd = _build_orcaslicer_cmd(
            settings,
            args,
            tmp_machine.name,
            tmp_process.name,
            tmp_filament.name,
            outfile,
            work_dir,
            copies,
            oriented.path,
            arrange=oriented.reoriented_3mf or None,
        )

        layer_height = layer.split(" ")[0]
        infill = getattr(args, "infill", 15)
        pattern = getattr(args, "pattern", "3dhoneycomb")
        nozzle_temp = getattr(args, "nozzle_temp", None)
        bed_temp = getattr(args, "bed_temp", None)
        supports = getattr(args, "supports", False)

        filament_name = os.path.basename(filament).replace(".json", "").replace(" @base", "").strip()

        settings_summary = (
            f"{filament_name}, {layer_height} layer, {infill}% {pattern}, "
            f"nozzle {'profile' if nozzle_temp is None else f'{nozzle_temp}°C'}, "
            f"bed {'profile' if bed_temp is None else f'{bed_temp}°C'}"
        )
        if copies > 1:
            settings_summary += f", {copies} copies"
        if supports:
            settings_summary += ", supports ON"
            if getattr(args, "support_type", None):
                settings_summary += f" ({args.support_type})"
        if getattr(args, "walls", None):
            settings_summary += f", {args.walls} walls"
        logger.info(f"✂️  Slicing {os.path.basename(filepath)} ({settings_summary})...")

        # Dynamically get timeouts (A0530-NET-07)
        slicer_timeout = get_slicer_timeout(args)

        # Snapshot any pre-existing output BEFORE the run so _finalize_slice can
        # tell a freshly-written .3mf from a stale one left by an earlier run
        # (re-slices target the same deterministic outpath).
        pre_snapshot = _output_snapshot(outpath)

        if control is not None:
            control.check_cancelled("Slicing cancelled.")
            control.report("Slicing", 0, os.path.basename(filepath))

        try:
            result = call_with_control(
                _run_orcaslicer,
                cmd,
                slicer_timeout,
                show_progress=not getattr(args, "json", False) and control is None,
                filepath=filepath,
                control=control,
            )
        except subprocess.TimeoutExpired:
            message = f"Slicing timed out after {slicer_timeout} seconds"
            emit_json_error(
                args,
                "slice",
                EXIT_TIMEOUT,
                message,
                failed_step="slicer",
                file=source_filepath,
                output=outpath,
            )
        except OSError as exc:
            message = f"Failed to run OrcaSlicer: {_exception_for_message(exc)}"
            emit_json_error(
                args,
                "slice",
                EXIT_CONFIG_ERROR,
                message,
                failed_step="slicer",
                file=source_filepath,
                orca_slicer=settings.orca_slicer,
                output=outpath,
            )
        validated_output: bool | None = None
        validation: _slicer_output._Sliced3mfValidation | None = None
        produced = os.path.join(work_dir, outfile)
        if os.path.isfile(produced):
            produced_validation: _slicer_output._Sliced3mfValidation | None = None
            # A real error in the output is reported by _finalize_slice before anything
            # about the file, so a corrupt or empty file does not get to hide it here.
            reported_error = result is not None and bool(
                _slicer_output._slicer_error_lines((result.stdout or "") + (result.stderr or ""))
            )
            if pre_snapshot is not None and result is not None and result.returncode == 0 and not reported_error:
                try:
                    produced_size = os.path.getsize(produced)
                except OSError as exc:
                    raise FileError(
                        f"Could not read sliced output file: {_exception_for_message(exc)}",
                        exit_code=EXIT_FILE_ERROR,
                        failed_step="slicer",
                        extra={"file": source_filepath, "output": outpath},
                    ) from exc
                if produced_size <= 0:
                    raise FileError(
                        f"Slicing produced an empty output file: {_path_for_message(outpath)}",
                        exit_code=EXIT_FILE_ERROR,
                        failed_step="slicer",
                        extra={"file": source_filepath, "output": outpath, "bytes": produced_size},
                    )
                produced_validation = _slicer_output._validate_3mf_for_slice(produced)
                if not produced_validation.valid:
                    raise FileError(
                        f"Slicing produced a corrupt or incomplete .3mf: {_path_for_message(outpath)}",
                        exit_code=EXIT_FILE_ERROR,
                        failed_step="slicer",
                        extra={"file": source_filepath, "output": outpath, "bytes": produced_size},
                    )
            # Only a file OrcaSlicer actually wrote replaces outpath, so
            # _finalize_slice's freshness check still catches a stale one. A
            # failed run must not overwrite an earlier good output; with none
            # to protect, the file moves anyway so _finalize_slice can report
            # exactly what was wrong with it.
            if os.path.exists(outpath):
                if produced_validation is None:
                    try:
                        produced_size = os.path.getsize(produced)
                    except OSError as exc:
                        try:
                            os.unlink(produced)
                        except OSError:
                            pass
                        raise FileError(
                            f"Could not read sliced output file: {_exception_for_message(exc)}",
                            exit_code=EXIT_FILE_ERROR,
                            failed_step="slicer",
                            extra={"file": source_filepath, "output": outpath},
                        ) from exc
                    produced_validation = (
                        _slicer_output._validate_3mf_for_slice(produced)
                        if produced_size > 0
                        else _slicer_output._Sliced3mfValidation(valid=False)
                    )
                try:
                    accepted = _produced_is_accepted(result, produced, is_valid_3mf=produced_validation.valid)
                except OSError as exc:
                    try:
                        os.unlink(produced)
                    except OSError:
                        pass
                    raise FileError(
                        f"Could not read sliced output file: {_exception_for_message(exc)}",
                        exit_code=EXIT_FILE_ERROR,
                        failed_step="slicer",
                        extra={"file": source_filepath, "output": outpath},
                    ) from exc
                if not accepted:
                    try:
                        os.unlink(produced)
                    except OSError as exc:
                        raise FileError(
                            f"Could not remove rejected sliced output file: {_exception_for_message(exc)}",
                            exit_code=EXIT_FILE_ERROR,
                            failed_step="slicer",
                            extra={"file": source_filepath, "output": outpath},
                        ) from exc
                else:
                    try:
                        os.replace(produced, outpath)
                    except OSError as exc:
                        try:
                            os.unlink(produced)
                        except OSError:
                            pass
                        raise FileError(
                            f"Could not write sliced output file: {_exception_for_message(exc)}",
                            exit_code=EXIT_FILE_ERROR,
                            failed_step="slicer",
                            extra={"file": source_filepath, "output": outpath},
                        ) from exc
                    validated_output = produced_validation.valid
                    validation = produced_validation
            else:
                try:
                    os.replace(produced, outpath)
                except OSError as exc:
                    try:
                        os.unlink(produced)
                    except OSError:
                        pass
                    raise FileError(
                        f"Could not write sliced output file: {_exception_for_message(exc)}",
                        exit_code=EXIT_FILE_ERROR,
                        failed_step="slicer",
                        extra={"file": source_filepath, "output": outpath},
                    ) from exc
                validated_output = produced_validation.valid if produced_validation is not None else None
                validation = produced_validation
    finally:
        if work_dir is not None:
            shutil.rmtree(work_dir, ignore_errors=True)
        for tmp_file in (tmp_process, tmp_filament, tmp_machine):
            if tmp_file is not None and hasattr(tmp_file, "name"):
                try:
                    os.unlink(tmp_file.name)
                except OSError:
                    pass
        if owns_step_temp and filepath and os.path.exists(filepath):
            # filepath here is always the bambu_step_* tmpdir's converted STL (see
            # _convert_step_to_stl); rmtree the whole tmpdir so leftover gmsh artifacts
            # don't cause a leak the way a bare os.rmdir(empty-dir-only) would.
            shutil.rmtree(os.path.dirname(filepath), ignore_errors=True)

    try:
        return _finalize_slice(
            result,
            outpath,
            args,
            source_filepath,
            step_converted,
            pre_snapshot=pre_snapshot,
            orientation=orientation_summary,
            quality=requested_quality,
            layer_height=layer_height,
            process_profile=layer,
            filament_profile=filament_name,
            is_valid_3mf=validated_output,
            validation=validation,
        )
    except BambuError as exc:
        # A model kept (--orient keep) in a pose that cannot stand, on a point
        # or an edge, is the likeliest reason OrcaSlicer refused it: say what to run.
        kept_unstable = (
            orientation_summary is not None
            and orientation_summary.get("mode") == "keep"
            and orientation_summary.get("stable") is False
        )
        if kept_unstable and not exc.next_command:
            ctx = get_current()
            exc.next_command = build_next_command(["slice", source_filepath, "--orient", "auto"], args=args, ctx=ctx)
            hint_tokens = build_next_command(
                ["slice", os.path.basename(source_filepath), "--orient", "auto"],
                args=args,
                ctx=ctx,
            )
            logger.info(f"   Try: {format_plate_command(hint_tokens, include_json=False)}")
        raise
