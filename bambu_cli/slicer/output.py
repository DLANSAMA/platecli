from __future__ import annotations

import argparse
import os
import re
import subprocess
import zipfile
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import TYPE_CHECKING, Any

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
from bambu_cli.errors import FileError, SliceError
from bambu_cli.fsutil import _remove_partial_file
from bambu_cli.gcode_limits import (
    MAX_GCODE_ARCHIVE_BYTES,
    MAX_GCODE_MEMBER_BYTES,
    FileFingerprint,
    HeaterSummary,
    inspect_gcode_stream,
)
from bambu_cli.jsonio import redact_url_credentials
from bambu_cli.logging_utils import logger, safe_log_error
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import emit_json
from bambu_cli.ziputil import ZIP_READ_ERRORS, ZipBudget, ZipSizeLimitError, open_bounded_member

if TYPE_CHECKING:
    from bambu_cli.contracts import Slice

_GL_NOISE_MARKERS = ("glfw", "glew", "init opengl failed", "skip thumbnail")
_SLICER_DIAGNOSTIC_TAIL_LIMIT = 10
_PLATE_GCODE_RE = re.compile(r"^Metadata/plate_(\d+)\.gcode$")
_CRC_CHUNK_BYTES = 1 << 20


def _sanitize_slicer_line(line: str) -> str:
    """Sanitize a single OrcaSlicer output line for safe stderr logging and JSON."""
    clean = display_safe(line.strip())
    if not clean:
        return ""
    clean = str(redact_url_credentials(clean))
    home = os.path.expanduser("~")
    home_norm = home.rstrip("/\\")
    if home_norm and len(home_norm) > 1:
        home_posix = home_norm.replace("\\", "/")
        prefixes = dict.fromkeys(
            (
                home_norm + os.sep,
                home_norm + "/",
                home_posix + "/",
            )
        )
        for prefix in prefixes:
            if prefix in clean:
                clean = clean.replace(prefix, "~/")
        if clean in (home, home_norm, home_posix):
            clean = "~"
    return clean


def _extract_slicer_diagnostics(stdout_stderr: str, max_tail: int = _SLICER_DIAGNOSTIC_TAIL_LIMIT) -> list[str]:
    """Return matched OrcaSlicer error lines, or a bounded non-GL output tail."""
    lines = stdout_stderr.splitlines()
    matched: list[str] = []
    for line in lines:
        lower_line = line.lower()
        if "[error]" in lower_line or "nothing to be sliced" in lower_line or "error:" in lower_line:
            msg = line.split("] ")[-1].strip() if "] " in line else line.strip()
            sanitized = _sanitize_slicer_line(msg)
            if sanitized:
                matched.append(sanitized)
    if matched:
        return matched

    tail: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        lower_line = stripped.lower()
        if any(marker in lower_line for marker in _GL_NOISE_MARKERS):
            continue
        sanitized = _sanitize_slicer_line(stripped)
        if sanitized:
            tail.append(sanitized)
    return tail[-max_tail:] if max_tail > 0 else []


class SliceOutcome(Enum):
    SUCCESS = auto()
    BENIGN_GL_WARNING = auto()
    STALE_OUTPUT = auto()
    EMPTY_OUTPUT = auto()
    CORRUPT_3MF = auto()
    SLICER_ERROR = auto()


class SliceResult(str):
    """Sliced output path carrying typed orientation and resolved-profile metadata.

    Subclasses ``str`` so callers and tests treating ``cmd_slice``'s return
    value as a path string keep working unchanged, while orchestrators read
    ``result.orientation`` and resolved profile attributes directly instead of
    mutated attributes on the input ``argparse.Namespace``.
    """

    orientation: dict[str, Any] | None
    quality: str | None
    layer_height: str | None
    process_profile: str | None
    filament_profile: str | None
    plates: tuple[int, ...] | None
    heater_summary: HeaterSummary | None
    file_fingerprint: FileFingerprint | None

    def __new__(
        cls,
        path: str,
        *,
        orientation: dict[str, Any] | None = None,
        quality: str | None = None,
        layer_height: str | None = None,
        process_profile: str | None = None,
        filament_profile: str | None = None,
        plates: tuple[int, ...] | None = None,
        heater_summary: HeaterSummary | None = None,
        file_fingerprint: FileFingerprint | None = None,
    ) -> SliceResult:
        obj = super().__new__(cls, path)
        obj.orientation = orientation
        obj.quality = quality
        obj.layer_height = layer_height
        obj.process_profile = process_profile
        obj.filament_profile = filament_profile
        obj.plates = plates
        obj.heater_summary = heater_summary
        obj.file_fingerprint = file_fingerprint
        return obj


@dataclass(frozen=True)
class _Sliced3mfValidation:
    """Single-pass validation and heater inspection result for a sliced 3MF."""

    valid: bool
    plates: tuple[int, ...] = ()
    heater_summary: HeaterSummary | None = None


def _classify_slice_result(
    returncode: int,
    stdout_stderr: str,
    fresh: bool,
    file_exists: bool,
    file_size: int,
    is_valid_3mf: bool,
) -> SliceOutcome:
    """Pure classifier for OrcaSlicer execution outcome.

    Evaluates return code, process output text, freshness, and file validity
    to categorize the slice outcome into a discrete SliceOutcome enum.
    """
    if file_exists and not fresh:
        return SliceOutcome.STALE_OUTPUT

    blob = (stdout_stderr or "").lower()
    gl_noise = any(k in blob for k in _GL_NOISE_MARKERS)
    real_err = ("nothing to be sliced" in blob) or ("slicing error" in blob)

    if returncode != 0:
        if file_exists and fresh and file_size > 0 and gl_noise and not real_err and is_valid_3mf:
            return SliceOutcome.BENIGN_GL_WARNING
        return SliceOutcome.SLICER_ERROR

    # returncode == 0
    if not file_exists:
        return SliceOutcome.SLICER_ERROR
    if file_size <= 0:
        return SliceOutcome.EMPTY_OUTPUT
    if not is_valid_3mf:
        return SliceOutcome.CORRUPT_3MF
    return SliceOutcome.SUCCESS


def _validate_sliced_3mf(path: str) -> _Sliced3mfValidation:
    """Validate a sliced 3MF archive and inspect its G-code heaters in one pass.

    A sliced Bambu/Orca .3mf is an OPC zip package. We require:
    - openable as a zip archive with no CRC errors across every member
    - ``[Content_Types].xml`` (OPC package marker)
    - either ``3D/3dmodel.model`` (core 3MF model) or a ``Metadata/plate_*.gcode``
      plate (what the printer print payload references)

    Each ``.gcode`` member is streamed once through ``inspect_gcode_stream``
    under ``ZipBudget`` so ``ZipExtFile`` checks CRC-32 during the same read
    while collecting heater safety and peak-temperature metadata. All other
    members are streamed to EOF to verify their CRC-32.
    """
    try:
        if not zipfile.is_zipfile(path):
            return _Sliced3mfValidation(valid=False)
        with zipfile.ZipFile(path, "r") as zf:
            names = set(zf.namelist())
            if "[Content_Types].xml" not in names:
                return _Sliced3mfValidation(valid=False)
            has_model = "3D/3dmodel.model" in names
            has_plate = any(n.startswith("Metadata/plate_") and n.endswith(".gcode") for n in names)
            if not (has_model or has_plate):
                return _Sliced3mfValidation(valid=False)

            plate_set: set[int] = set()
            for name in names:
                match = _PLATE_GCODE_RE.match(name.replace("\\", "/"))
                if match:
                    plate_set.add(int(match.group(1)))
            plates = tuple(sorted(plate_set))

            budget = ZipBudget(MAX_GCODE_ARCHIVE_BYTES)
            problem: str | None = None
            peaks: dict[str, float] = {}
            peaks_readable = True
            gcode_budget_exhausted = False

            for info in zf.infolist():
                if info.filename.lower().endswith(".gcode"):
                    if gcode_budget_exhausted:
                        continue
                    try:
                        with open_bounded_member(zf, info, MAX_GCODE_MEMBER_BYTES, budget=budget) as fh:
                            member_problem, member_readable = inspect_gcode_stream(
                                fh,
                                info.filename,
                                peaks,
                                drain_on_line_too_long=True,
                            )
                    except ZipSizeLimitError as exc:
                        if problem is None:
                            problem = str(exc)
                        peaks_readable = False
                        gcode_budget_exhausted = True
                        continue
                    if problem is None and member_problem is not None:
                        problem = member_problem
                    if not member_readable:
                        peaks_readable = False
                else:
                    with zf.open(info, "r") as member_fh:
                        while member_fh.read(_CRC_CHUNK_BYTES):
                            pass
    except ZIP_READ_ERRORS + (TypeError, ValueError):
        return _Sliced3mfValidation(valid=False)

    heater_summary = HeaterSummary(
        problem=problem,
        peak_nozzle_c=peaks.get("nozzle") if peaks_readable else None,
        peak_bed_c=peaks.get("bed") if peaks_readable else None,
        peaks_readable=peaks_readable,
    )
    return _Sliced3mfValidation(valid=True, plates=plates, heater_summary=heater_summary)


def _is_valid_sliced_3mf(path: str) -> bool:
    """Return True if *path* is a non-corrupt 3MF zip with expected members."""
    return _validate_sliced_3mf(path).valid


_DEFAULT_IS_VALID_SLICED_3MF = _is_valid_sliced_3mf


def _validate_3mf_for_slice(path: str) -> _Sliced3mfValidation:
    """Run single-pass validation, honoring overrides of ``_is_valid_sliced_3mf``."""
    if _is_valid_sliced_3mf is not _DEFAULT_IS_VALID_SLICED_3MF:
        return _Sliced3mfValidation(valid=bool(_is_valid_sliced_3mf(path)))
    return _validate_sliced_3mf(path)


def _output_snapshot(outpath: str) -> tuple[bool, float, int] | None:
    """Capture (exists, mtime_ns, size) of *outpath* before a slice run.

    Returned to ``_finalize_slice`` so a pre-existing sliced .3mf that OrcaSlicer
    did NOT rewrite this run is rejected instead of being accepted as fresh
    output (which could then be uploaded/printed as a stale model).
    """
    try:
        st = os.stat(outpath)
    except OSError:
        return None
    return (True, st.st_mtime_ns, st.st_size)


def _was_written_this_run(outpath: str, pre_snapshot: tuple[bool, float, int] | None) -> bool:
    """True if *outpath* is new or was modified since *pre_snapshot* was taken."""
    if pre_snapshot is None:
        return True  # nothing existed before the run; any file now is fresh
    try:
        st = os.stat(outpath)
    except OSError:
        return False
    _, pre_mtime_ns, pre_size = pre_snapshot
    # A real re-slice rewrites the file: mtime advances (and usually size changes).
    return st.st_mtime_ns != pre_mtime_ns or st.st_size != pre_size


def _resolve_3mf_validation(
    outpath: str,
    *,
    file_exists: bool,
    file_size: int,
    fresh: bool,
    validation: _Sliced3mfValidation | None,
    is_valid_3mf: bool | None,
) -> tuple[bool, _Sliced3mfValidation | None]:
    """Resolve whether *outpath* is a valid sliced 3MF and any single-pass metadata."""
    if not (file_exists and file_size > 0 and fresh):
        return False, None
    if validation is not None:
        is_valid = validation.valid if is_valid_3mf is None else is_valid_3mf
        return is_valid, validation
    if is_valid_3mf is None:
        resolved = _validate_3mf_for_slice(outpath)
        return resolved.valid, resolved
    return is_valid_3mf, None


@dataclass(frozen=True)
class _SliceFailureSpec:
    """Pure specification of a failed slice outcome before cleanup, logging, or raising."""

    exc_cls: type[FileError] | type[SliceError]
    message: str
    exit_code: int
    extra: dict[str, Any]
    remove_partial: bool = False
    diagnostic_lines: list[str] = field(default_factory=list)
    logged: bool = False


def _build_slice_failure(
    outcome: SliceOutcome,
    *,
    outpath: str,
    filepath: str,
    returncode: int,
    file_size: int,
    stdout_stderr: str,
) -> _SliceFailureSpec:
    """Map a failing ``SliceOutcome`` to its exception spec and cleanup flags."""
    if outcome == SliceOutcome.STALE_OUTPUT:
        return _SliceFailureSpec(
            exc_cls=SliceError,
            message=f"Slicing did not write a new output file; refusing to reuse the stale {_path_for_message(outpath)}",
            exit_code=EXIT_COMMAND_ERROR,
            extra={"file": filepath, "output": outpath, "returncode": returncode},
            remove_partial=False,
            diagnostic_lines=[],
            logged=False,
        )
    if outcome == SliceOutcome.EMPTY_OUTPUT:
        return _SliceFailureSpec(
            exc_cls=FileError,
            message=f"Slicing produced an empty output file: {_path_for_message(outpath)}",
            exit_code=EXIT_FILE_ERROR,
            extra={"file": filepath, "output": outpath, "bytes": file_size},
            remove_partial=True,
            diagnostic_lines=[],
            logged=False,
        )
    if outcome == SliceOutcome.CORRUPT_3MF:
        return _SliceFailureSpec(
            exc_cls=FileError,
            message=f"Slicing produced a corrupt or incomplete .3mf: {_path_for_message(outpath)}",
            exit_code=EXIT_FILE_ERROR,
            extra={"file": filepath, "output": outpath, "bytes": file_size},
            remove_partial=True,
            diagnostic_lines=[],
            logged=False,
        )
    if outcome == SliceOutcome.SLICER_ERROR:
        diagnostic_lines = _extract_slicer_diagnostics(stdout_stderr)
        extra: dict[str, Any] = {"file": filepath, "output": outpath, "returncode": returncode}
        if diagnostic_lines:
            extra["slicer_output"] = diagnostic_lines
        return _SliceFailureSpec(
            exc_cls=SliceError,
            message=f"Slicing failed (RC={returncode})",
            exit_code=EXIT_COMMAND_ERROR,
            extra=extra,
            remove_partial=False,
            diagnostic_lines=diagnostic_lines,
            logged=True,
        )
    raise ValueError(f"Expected a failure outcome, got {outcome!r}")


def _build_slice_contract(
    *,
    filepath: str,
    outpath: str,
    file_size: int,
    step_converted: bool,
    orientation: dict[str, Any] | None = None,
    quality: str | None = None,
    layer_height: str | None = None,
    process_profile: str | None = None,
    filament_profile: str | None = None,
) -> Slice:
    """Construct the ``Slice`` JSON contract payload for a successful slice."""
    from bambu_cli.contracts import Orientation, Slice

    return Slice(
        status="sliced",
        command="slice",
        file=filepath,
        path=outpath,
        filename=os.path.basename(outpath),
        bytes=file_size,
        step_converted=step_converted,
        orientation=Orientation.from_summary(orientation),
        quality=quality,
        layer_height=layer_height,
        process_profile=process_profile,
        filament_profile=filament_profile,
    )


def _build_slice_result(
    outpath: str,
    *,
    orientation: dict[str, Any] | None = None,
    quality: str | None = None,
    layer_height: str | None = None,
    process_profile: str | None = None,
    filament_profile: str | None = None,
    validation: _Sliced3mfValidation | None = None,
    file_fingerprint: FileFingerprint | None = None,
) -> SliceResult:
    """Construct the ``SliceResult`` return value, attaching plates/heaters iff validation passed."""
    plates: tuple[int, ...] | None = None
    heater_summary: HeaterSummary | None = None
    if validation is not None and validation.valid and validation.heater_summary is not None:
        plates = validation.plates
        heater_summary = validation.heater_summary
    return SliceResult(
        outpath,
        orientation=orientation,
        quality=quality,
        layer_height=layer_height,
        process_profile=process_profile,
        filament_profile=filament_profile,
        plates=plates,
        heater_summary=heater_summary,
        file_fingerprint=file_fingerprint,
    )


def _finalize_slice(
    result: subprocess.CompletedProcess[str] | None,
    outpath: str,
    args: argparse.Namespace,
    filepath: str,
    step_converted: bool,
    pre_snapshot: tuple[bool, float, int] | None = None,
    orientation: dict | None = None,
    *,
    quality: str | None = None,
    layer_height: str | None = None,
    process_profile: str | None = None,
    filament_profile: str | None = None,
    is_valid_3mf: bool | None = None,
    validation: _Sliced3mfValidation | None = None,
) -> SliceResult:
    """Evaluate the OrcaSlicer result, emit success/error output, and return the .3mf path."""
    _fresh = _was_written_this_run(outpath, pre_snapshot)
    file_exists = os.path.exists(outpath)
    file_size = 0
    if file_exists:
        try:
            file_size = os.path.getsize(outpath)
        except OSError as exc:
            message = f"Could not read sliced output file: {_exception_for_message(exc)}"
            raise FileError(
                message,
                exit_code=EXIT_FILE_ERROR,
                failed_step="slicer",
                extra={"file": filepath, "output": outpath},
            ) from exc

    is_valid, validation = _resolve_3mf_validation(
        outpath,
        file_exists=file_exists,
        file_size=file_size,
        fresh=_fresh,
        validation=validation,
        is_valid_3mf=is_valid_3mf,
    )
    rc = result.returncode if result is not None else -1
    stdout_stderr = ((result.stdout or "") + (result.stderr or "")) if result is not None else ""

    outcome = _classify_slice_result(
        returncode=rc,
        stdout_stderr=stdout_stderr,
        fresh=_fresh,
        file_exists=file_exists,
        file_size=file_size,
        is_valid_3mf=is_valid,
    )

    if outcome not in (SliceOutcome.SUCCESS, SliceOutcome.BENIGN_GL_WARNING):
        failure = _build_slice_failure(
            outcome,
            outpath=outpath,
            filepath=filepath,
            returncode=rc,
            file_size=file_size,
            stdout_stderr=stdout_stderr,
        )
        if failure.remove_partial:
            _remove_partial_file(outpath)
        if failure.logged:
            safe_log_error(failure.message)
            for msg in failure.diagnostic_lines:
                safe_log_error(f"   {msg}")
            if not failure.diagnostic_lines:
                logger.info("   Check OrcaSlicer profiles or syntax.")
        raise failure.exc_cls(
            failure.message,
            exit_code=failure.exit_code,
            failed_step="slicer",
            extra=failure.extra,
            logged=failure.logged,
        )

    if outcome == SliceOutcome.BENIGN_GL_WARNING:
        logger.warning(
            "   OrcaSlicer exited non-zero on a headless GL/thumbnail step, but a valid .3mf was produced — continuing."
        )
    logger.info(f"✅ Sliced: {_path_for_message(outpath)} ({file_size // 1024}KB)")
    if bool(_namespace_get(args, "json", False)):
        emit_json(
            _build_slice_contract(
                filepath=filepath,
                outpath=outpath,
                file_size=file_size,
                step_converted=step_converted,
                orientation=orientation,
                quality=quality,
                layer_height=layer_height,
                process_profile=process_profile,
                filament_profile=filament_profile,
            )
        )
    file_fingerprint: FileFingerprint | None = None
    if validation is not None and validation.valid and validation.heater_summary is not None:
        file_fingerprint = FileFingerprint.from_path(outpath)
    return _build_slice_result(
        outpath,
        orientation=orientation,
        quality=quality,
        layer_height=layer_height,
        process_profile=process_profile,
        filament_profile=filament_profile,
        validation=validation,
        file_fingerprint=file_fingerprint,
    )
