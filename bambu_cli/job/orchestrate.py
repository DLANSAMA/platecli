"""Job/send command entry and pipeline orchestration."""

from __future__ import annotations

import argparse
import http.client
import os
import shutil
import tempfile
import urllib.error
import zipfile
from dataclasses import dataclass, field
from typing import Any, NoReturn
from urllib.parse import urlparse

from bambu_cli.argutils import build_next_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import (
    ARCHIVE_DOWNLOAD_EXTENSIONS,
    DEFAULT_MAX_DOWNLOAD_MB,
    EXIT_COMMAND_ERROR,
    EXIT_CONFIG_ERROR,
    EXIT_FILE_ERROR,
    EXIT_NETWORK_ERROR,
    PRINT_READY_EXTENSIONS,
    SLICEABLE_EXTENSIONS,
)
from bambu_cli.context import RuntimeContext
from bambu_cli.download import (
    DownloadResult,
    _archive_member_too_large_message,
    _extract_zip_model,
    _file_extension,
    _is_http_url,
    _known_unsupported_download_extension,
    _looks_like_url,
    _max_download_mb_error,
    _name_for_message,
    _normalize_url_input,
    _portable_basename,
    _safe_remote_name,
    _select_zip_model_member,
    _unsupported_download_message,
    _validate_http_url_or_exit,
    emit_file_catalog,
    inspect_source_catalog,
)
from bambu_cli.download.failures import http_failure, network_failure
from bambu_cli.errors import BambuError
from bambu_cli.gcode_limits import (
    FileFingerprint,
    HeaterSummary,
    archive_heater_problem,
    file_heater_problem,
    zip_member_heater_problem,
)
from bambu_cli.job.payload import _format_plate_command, _parse_print_options, _print_next_command
from bambu_cli.job.plan import local_source_sha256, plan_fingerprint
from bambu_cli.job.predict import (
    _ext_would_slice,
    _predicted_download_slice_extension,
    _predicted_sliced_remote_name,
    _predicted_url_remote_name,
    _slice_args_for_job,
    dual_nozzle_refusal,
    job_would_print,
)
from bambu_cli.job.steps import JobSteps
from bambu_cli.job.support import (
    _choose_plate,
    _emit_job_failure,
    _emit_job_ok,
    _exit_code_from_error,
    _job_fail,
    _last_error_for,
    _prepare_job_output_dir,
    _validate_predicted_remote_name_or_fail,
)
from bambu_cli.jsonio import redact_url_credentials as _redact_url_credentials
from bambu_cli.logging_utils import logger
from bambu_cli.mesh import inspect_3mf
from bambu_cli.model_sites import refuse_model_site_url
from bambu_cli.operation import OperationControl, call_with_control
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.printer_models import dual_nozzle_slice_refusal, get_model, model_refusal
from bambu_cli.slicer import SliceResult, _directory_input_message, _is_directory_input, _validate_slice_options
from bambu_cli.slicer.orientation import asks_to_turn, presliced_refusal
from bambu_cli.slicer.profiles import validate_quality_choice
from bambu_cli.ziputil import ZIP_READ_ERRORS, ZipSizeLimitError, open_bounded_member

_ZIP_MEMBER_ERRORS: tuple[type[BaseException], ...] = (ZipSizeLimitError, *ZIP_READ_ERRORS)


@dataclass(frozen=True)
class _Cached3mfInspection:
    """Cached single-pass 3MF inspection tied to a live ``FileFingerprint``."""

    path: str
    would_slice: bool
    plates: list[int]
    heater_problem: str | None
    file_fingerprint: FileFingerprint | None = None


@dataclass
class _JobState:
    """Typed pipeline state carried between ``_run_job`` stages."""

    ctx: RuntimeContext
    args: argparse.Namespace
    steps: JobSteps
    source_arg: str
    source: str
    summary: dict[str, Any]
    orientation_requested: bool = False
    predicted_url_remote_name: str | None = None
    workdir: str | None = None
    source_path: str = ""
    ext: str = ""
    extracted_path: str | None = None
    printable_path: str | None = None
    # Cached single-pass 3MF inspection for state.source_path / state.printable_path
    threemf_cache: _Cached3mfInspection | None = None
    # Every auto-created bambu-job-* dir; ALL are cleaned up in finally, no matter how workdir is reassigned.
    temp_dirs: list[str] = field(default_factory=list)
    control: OperationControl | None = None
    # SHA-256 of the local source when --expect-plan was checked against it.
    reviewed_sha256: str | None = None


def _preverified_3mf_from_args(args: argparse.Namespace, source_path: str) -> _Cached3mfInspection | None:
    """Return a cached inspection from ``args`` only if its live ``FileFingerprint`` matches."""
    verified_path = getattr(args, "heater_verified_path", None)
    verified_fp = getattr(args, "heater_verified_fingerprint", None)
    verified_plates = getattr(args, "heater_verified_plates", None)
    verified_summary = getattr(args, "heater_verified_summary", None)
    if (
        isinstance(verified_path, str)
        and _expand_path(verified_path) == source_path
        and isinstance(verified_fp, FileFingerprint)
        and isinstance(verified_summary, HeaterSummary)
        and isinstance(verified_plates, (list, tuple))
        and verified_plates
        and all(isinstance(p, int) and not isinstance(p, bool) for p in verified_plates)
        and verified_fp.matches(source_path)
    ):
        return _Cached3mfInspection(
            path=source_path,
            would_slice=False,
            plates=list(verified_plates),
            heater_problem=verified_summary.problem,
            file_fingerprint=verified_fp,
        )
    return None


def _inspect_source_3mf(state: _JobState) -> _Cached3mfInspection:
    """Return cached single-pass 3MF inspection for ``state.source_path``."""
    cached = state.threemf_cache
    if (
        cached is not None
        and cached.path == state.source_path
        and cached.file_fingerprint is not None
        and cached.file_fingerprint.matches(state.source_path)
    ):
        return cached
    preverified = _preverified_3mf_from_args(state.args, state.source_path)
    if preverified is not None:
        state.threemf_cache = preverified
        return preverified
    fp_before = FileFingerprint.from_path(state.source_path)
    would_slice, plates, heater_problem = inspect_3mf(
        state.source_path,
        archive_check=archive_heater_problem,
    )
    fp = fp_before if (fp_before is not None and fp_before.matches(state.source_path)) else None
    cached = _Cached3mfInspection(
        path=state.source_path,
        would_slice=would_slice,
        plates=plates,
        heater_problem=heater_problem,
        file_fingerprint=fp,
    )
    state.threemf_cache = cached
    return cached


def _source_would_slice(state: _JobState) -> bool:
    """Return whether ``state.source_path`` needs slicing, using cached 3MF inspection."""
    if _ext_would_slice(state.ext):
        return True
    if state.ext != ".3mf":
        return False
    return _inspect_source_3mf(state).would_slice


def _cmd_job(args, steps, *, control: OperationControl | None = None):
    """Public entry point shim: builds a RuntimeContext and delegates.

    ``steps`` is supplied by the caller — ``bambu_cli.commands.cmd_job`` is the
    composition root that knows the real handlers. This module must not import
    them (see scripts/check_layers.py).
    """

    return _run_job(RuntimeContext.for_request(args), args, steps, control=control)


def _init_job_state(
    ctx: RuntimeContext,
    args: argparse.Namespace,
    steps: JobSteps | None,
    *,
    control: OperationControl | None = None,
) -> _JobState:
    source_arg = args.source
    source = _normalize_url_input(source_arg)
    reported_source = _redact_url_credentials(source_arg)
    reported_normalized_source = _redact_url_credentials(source) if source != source_arg else None
    command_name = _namespace_get(args, "cmd", "job") or "job"
    summary: dict[str, Any] = {
        "command": command_name,
        "source": reported_source,
        "normalized_source": reported_normalized_source,
        "downloaded_path": None,
        "extracted_path": None,
        "archive_entry": None,
        "printable_path": None,
        "remote_name": None,
        "printed": False,
        "uploaded": False,
        "dry_run": bool(getattr(args, "dry_run", False)),
        "upload_only": bool(getattr(args, "upload_only", False)),
        "workdir": None,
        "next_command": None,
        "would_download": False,
        "would_extract": False,
        "would_slice": False,
        "would_upload": False,
        "would_print": False,
    }
    temp_dirs: list[str] = []
    summary["_temp_dirs"] = temp_dirs  # stripped by support._reportable, never emitted
    return _JobState(
        ctx=ctx,
        args=args,
        steps=steps if steps is not None else JobSteps(),
        source_arg=source_arg,
        source=source,
        summary=summary,
        control=control,
        temp_dirs=temp_dirs,
    )


def _validate_url_source(state: _JobState) -> None:
    try:
        _validate_http_url_or_exit(state.source)
    except BambuError as exc:
        _emit_job_failure(
            state.args,
            state.summary,
            "validate",
            _exit_code_from_error(exc),
            f"Invalid URL source: {_redact_url_credentials(state.source)}",
        )
        raise


def _validate_job_inputs(state: _JobState) -> None:
    args = state.args
    summary = state.summary
    if state.source_arg.startswith("-"):
        _job_fail(args, summary, "validate", EXIT_FILE_ERROR, f"Invalid source: {state.source_arg}")

    slice_option_error = _validate_slice_options(args)
    if slice_option_error:
        _job_fail(args, summary, "validate", EXIT_COMMAND_ERROR, slice_option_error)
    raw_quality = getattr(args, "quality", None)
    if raw_quality is not None:
        model_info = get_model(state.ctx.settings.printer_model)
        # With no known model there is no preset to check against; the model
        # check below and the slice step refuse it.
        if model_info is not None:
            quality_error, _, _ = validate_quality_choice(raw_quality, model_code=model_info.token)
            if quality_error:
                _job_fail(args, summary, "validate", EXIT_COMMAND_ERROR, quality_error)
    try:
        state.orientation_requested = asks_to_turn(args)
    except BambuError as exc:
        _job_fail(args, summary, "validate", exc.exit_code, str(exc))

    # Validate print options on every path, not just `--confirm`. `--dry-run` is
    # documented as no-side-effect validation and is the intended agent pre-check, so
    # it must not report success for flags that will later be rejected. `--upload-only`
    # emits a next_command carrying these same flags, so an invalid combination has to
    # fail here rather than when the caller runs the command we just handed them.
    # `_parse_print_options` returns no error when neither flag was supplied.
    _, print_option_error = _parse_print_options(args)
    if print_option_error:
        _job_fail(args, summary, "validate", EXIT_COMMAND_ERROR, print_option_error)

    # No known printer model: refuse before any download, slice or upload when the
    # job would print or might slice (anything except a printer-ready .gcode).
    model_problem = model_refusal(state.ctx.settings.printer_model)
    if model_problem:
        source_ext = _file_extension(urlparse(state.source).path if _looks_like_url(state.source) else state.source)
        if job_would_print(args) or source_ext != ".gcode":
            _job_fail(args, summary, "config", EXIT_CONFIG_ERROR, model_problem)

    # A print this job would start on a printer platecli cannot drive is refused
    # here, before any download, slice or upload, and the dry run predicts the
    # same refusal. Upload-only runs (no --confirm, or --upload-only) stay allowed.
    if job_would_print(args):
        refusal = dual_nozzle_refusal(state.ctx.settings.printer_model)
        if refusal:
            _job_fail(args, summary, "config", EXIT_CONFIG_ERROR, refusal)

    if _looks_like_url(state.source) or _is_http_url(state.source):
        _validate_url_source(state)
        max_download_mb_error = _max_download_mb_error(args)
        if max_download_mb_error:
            _job_fail(args, summary, "validate", EXIT_COMMAND_ERROR, max_download_mb_error)
        state.predicted_url_remote_name = _predicted_url_remote_name(state.source, args)
        _validate_predicted_remote_name_or_fail(
            args,
            summary,
            state.predicted_url_remote_name,
            "Predicted printer filename is unsafe",
        )
        # A URL whose own path names a model to slice is refused before the
        # download. A .3mf, an archive, or a URL with no model extension
        # (``?id=`` links, a Content-Disposition name) is unknown until
        # fetched, so the slice step decides after the download.
        slice_refusal = dual_nozzle_slice_refusal(state.ctx.settings.printer_model)
        url_ext = _file_extension(urlparse(state.source).path)
        if slice_refusal and _ext_would_slice(url_ext) and url_ext != ".3mf":
            _job_fail(args, summary, "slice", EXIT_CONFIG_ERROR, slice_refusal)

    expected_plan = _namespace_get(args, "expect_plan")
    if expected_plan is not None or bool(_namespace_get(args, "json", False)):
        source_sha256 = local_source_sha256(state.source)
        fingerprint = plan_fingerprint(state.ctx, args, state.source, source_sha256=source_sha256)
        if fingerprint is not None:
            summary["plan_fingerprint"] = fingerprint
        elif expected_plan is not None:
            _job_fail(
                args,
                summary,
                "validate",
                EXIT_FILE_ERROR,
                f"Could not read {_path_for_message(_expand_path(state.source))}, so the reviewed plan cannot be "
                "checked. Nothing was sliced, uploaded or printed.",
            )
        if expected_plan is not None:
            state.reviewed_sha256 = source_sha256
    if expected_plan is not None and str(expected_plan).strip().lower() != summary["plan_fingerprint"]:
        _job_fail(
            args,
            summary,
            "validate",
            EXIT_COMMAND_ERROR,
            "The plan changed since it was reviewed: nothing was downloaded, sliced, uploaded or printed. "
            f"Expected plan {str(expected_plan).strip().lower()}, this run is plan {summary['plan_fingerprint']}. "
            "Re-run with --dry-run, review it, and pass the new plan_fingerprint to --expect-plan.",
        )


def _require_reviewed_source(state: _JobState) -> None:
    """With --expect-plan, refuse when the local source changed after the plan was checked."""
    if state.reviewed_sha256 is None or local_source_sha256(state.source) == state.reviewed_sha256:
        return
    done = "The file was uploaded but not printed." if state.summary["uploaded"] else "Nothing was uploaded or printed."
    _job_fail(
        state.args,
        state.summary,
        "validate",
        EXIT_COMMAND_ERROR,
        f"The source file changed while the job was running, so it is no longer the reviewed plan. {done} "
        "Re-run with --dry-run and review it again.",
    )


def _require_printer_ready(state: _JobState, printer: Any) -> None:
    """Before uploading a file this job will print, refuse when the printer is busy."""
    check = state.steps.check_ready
    if check is None:
        return
    try:
        check(printer, _portable_basename(state.printable_path or ""))
    except BambuError as exc:
        detail = _last_error_for("print", state.ctx, exc)
        state.summary["printable_path"] = state.printable_path
        state.summary["next_command"] = build_next_command(["status", "--json"], args=state.args, ctx=state.ctx)
        _emit_job_failure(
            state.args,
            state.summary,
            "print",
            _exit_code_from_error(exc),
            error=detail.get("error") if detail else None,
            detail=detail,
        )
        raise


def _ensure_workdir(state: _JobState, *, allow_temp: bool) -> str | None:
    if not state.workdir:
        state.workdir = _prepare_job_output_dir(state.args, state.summary)
        if not state.workdir and allow_temp:
            state.workdir = tempfile.mkdtemp(prefix="bambu-job-")
            state.temp_dirs.append(state.workdir)
    if state.workdir:
        state.summary["workdir"] = state.workdir
    return state.workdir


def _require_single_plate_for_slice(state: _JobState) -> None:
    if _namespace_get(state.args, "plate") not in (None, 1):
        _job_fail(
            state.args,
            state.summary,
            "validate",
            EXIT_COMMAND_ERROR,
            "--plate only applies to a pre-sliced 3MF; a model platecli slices has a single plate (1).",
        )


def _require_nonempty_local_file(state: _JobState, path: str, *, kind: str) -> None:
    try:
        size = os.path.getsize(path)
    except OSError as exc:
        _job_fail(
            state.args,
            state.summary,
            "validate",
            EXIT_FILE_ERROR,
            f"Could not read file size for {_path_for_message(path)}: {_exception_for_message(exc)}",
        )
    if size <= 0:
        _job_fail(
            state.args,
            state.summary,
            "validate",
            EXIT_FILE_ERROR,
            f"Refusing to dry-run an empty {kind}: {_path_for_message(path)}",
        )


def _complete_dry_run(
    state: _JobState,
    *,
    status: str,
    log_lines: tuple[str, ...],
    updates: dict[str, Any] | None = None,
) -> None:
    for line in log_lines:
        logger.info(line)
    state.summary["status"] = status
    if updates:
        state.summary.update(updates)
    state.summary["would_upload"] = True
    state.summary["would_print"] = bool(getattr(state.args, "confirm", False)) and not bool(
        getattr(state.args, "upload_only", False)
    )
    if getattr(state.args, "json", False):
        _emit_job_ok(state.summary)


def _dry_run_url_source(state: _JobState) -> None:
    args = state.args
    summary = state.summary
    unsupported_ext = _known_unsupported_download_extension(urlparse(state.source).path)
    if unsupported_ext:
        summary["extension"] = unsupported_ext
        _job_fail(args, summary, "validate", EXIT_FILE_ERROR, _unsupported_download_message(unsupported_ext))
    _ensure_workdir(state, allow_temp=False)
    summary["would_download"] = True
    # Predict the extension the download will actually hand to the pipeline, then
    # decide via the SAME predicate the real run uses (`_ext_would_slice`).
    # `_predicted_download_slice_extension` mirrors the downloader's own fallback
    # to ".stl" for sources whose extension is unknowable offline (?id= links),
    # so would_slice matches what the real run does.
    source_ext = _predicted_download_slice_extension(state.source, args)
    if source_ext in ARCHIVE_DOWNLOAD_EXTENSIONS:
        summary["would_extract"] = True
    elif _ext_would_slice(source_ext):
        summary["would_slice"] = True
        _require_single_plate_for_slice(state)
    _complete_dry_run(
        state,
        status="dry_run_url_skipped",
        log_lines=(
            "🔍 Dry Run: URL source detected; skipping download, slicing, upload, and print.",
            "   Re-run without --dry-run to download and prepare the model.",
        ),
        updates={"remote_name": state.predicted_url_remote_name},
    )


def _download_url_source(state: _JobState) -> None:
    args = state.args
    summary = state.summary
    workdir = _ensure_workdir(state, allow_temp=True)
    ephemeral_output = bool(workdir and workdir in state.temp_dirs)
    logger.info("🚦 Job source is a URL; downloading first.")
    summary["would_download"] = True
    download_ns = argparse.Namespace(
        url=state.source,
        output=workdir,
        name=getattr(args, "name", None),
        max_download_mb=getattr(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB),
        json=False,
        progress=not getattr(args, "json", False),
        ephemeral_output=ephemeral_output,
        _resolved_paths=True,
    )
    selected_file = _namespace_get(args, "file", None)
    if selected_file is not None:
        download_ns.file = selected_file
    try:
        download_result = call_with_control(state.steps.get_download(), download_ns, control=state.control)
    except BambuError as exc:
        detail = _last_error_for("download", state.ctx, exc)
        _emit_job_failure(
            args,
            summary,
            "download",
            _exit_code_from_error(exc),
            error=detail.get("error") if detail else None,
            detail=detail,
        )
        raise
    download_path = str(download_result) if isinstance(download_result, DownloadResult) else download_result
    state.source_path = download_path
    summary["downloaded_path"] = download_path
    if isinstance(download_result, DownloadResult) and download_result.archive_entry:
        summary["would_extract"] = True
        summary["extracted_path"] = download_result.extracted_path or download_path
        summary["archive_entry"] = download_result.archive_entry
    state.workdir = state.workdir or os.path.dirname(os.path.abspath(state.source_path))


def _resolve_local_source(state: _JobState) -> None:
    source_path = _expand_path(state.source)
    if getattr(state.args, "name", None):
        logger.warning("⚠️  --name is only used for URL downloads; ignoring it for a local file.")
    if not os.path.exists(source_path):
        _job_fail(
            state.args, state.summary, "validate", EXIT_FILE_ERROR, f"File not found: {_path_for_message(source_path)}"
        )
    if _is_directory_input(source_path):
        _job_fail(state.args, state.summary, "validate", EXIT_FILE_ERROR, _directory_input_message(source_path))
    state.source_path = source_path


def _resolve_source_path(state: _JobState) -> None:
    if _is_http_url(state.source):
        _download_url_source(state)
    else:
        _resolve_local_source(state)

    state.ext = _file_extension(state.source_path)
    if state.ext in ARCHIVE_DOWNLOAD_EXTENSIONS:
        max_download_mb_error = _max_download_mb_error(state.args)
        if max_download_mb_error:
            _job_fail(state.args, state.summary, "validate", EXIT_COMMAND_ERROR, max_download_mb_error)
    if state.ext in SLICEABLE_EXTENSIONS + ARCHIVE_DOWNLOAD_EXTENSIONS or _source_would_slice(state):
        _ensure_workdir(state, allow_temp=not getattr(state.args, "dry_run", False))


def _inspect_zip_member(state: _JobState) -> tuple[zipfile.ZipInfo, str]:
    file_selector = _namespace_get(state.args, "file", None)
    try:
        with zipfile.ZipFile(state.source_path) as archive:
            info, member_filename = _select_zip_model_member(archive, file_selector=file_selector)
    except zipfile.BadZipFile:
        _job_fail(state.args, state.summary, "extract", EXIT_FILE_ERROR, "ZIP archive is invalid or corrupt.")
    except ValueError as exc:
        _job_fail(state.args, state.summary, "extract", EXIT_FILE_ERROR, str(exc))
    except OSError as exc:
        # An unreadable/permission-denied/IO-erroring zip must stay inside
        # the structured job-failure contract (failed_step="extract"), not
        # escape to cli.py's generic handler that drops the job summary.
        _job_fail(
            state.args,
            state.summary,
            "extract",
            EXIT_FILE_ERROR,
            f"Could not read ZIP archive: {_exception_for_message(exc)}",
        )
    if info is None:
        _job_fail(
            state.args,
            state.summary,
            "extract",
            EXIT_FILE_ERROR,
            "ZIP archive did not contain a supported model or printer-ready file.",
        )
    return info, member_filename


def _peek_zip_3mf(state: _JobState, info: zipfile.ZipInfo, max_bytes: int) -> tuple[bool, list[int]]:
    """``(is an unsliced project, sliced plates)`` of a 3MF inside the ZIP source.

    A 3MF's extension does not say whether it is sliced, so a dry run has to look
    inside. The copy is size-capped and deleted at once.
    """
    try:
        with tempfile.TemporaryDirectory(prefix="bambu-peek-") as temp_dir:
            copy = os.path.join(temp_dir, "member.3mf")
            with (
                zipfile.ZipFile(state.source_path) as archive,
                open_bounded_member(archive, info, max_bytes) as member,
                open(copy, "wb") as target,
            ):
                shutil.copyfileobj(member, target)
            project, plates, _ = inspect_3mf(copy)
            return project, plates
    except _ZIP_MEMBER_ERRORS as exc:
        _job_fail(
            state.args,
            state.summary,
            "extract",
            EXIT_FILE_ERROR,
            f"Could not read ZIP member {_portable_basename(info.filename)}: {_exception_for_message(exc)}",
        )


def _dry_run_zip_member(
    state: _JobState,
    info: zipfile.ZipInfo,
    member_filename: str,
    member_ext: str,
    predicted_remote_name: str | None,
) -> None:
    args = state.args
    summary = state.summary
    max_bytes = int(_namespace_get(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)) * 1024 * 1024
    if info.file_size > max_bytes:
        _job_fail(
            args,
            summary,
            "extract",
            EXIT_FILE_ERROR,
            _archive_member_too_large_message(member_filename, info.file_size, max_bytes),
        )
    # Symmetric 0-byte guard with the non-ZIP dry-run branches. A 0-byte
    # member is already filtered by _select_zip_model_member, but guard
    # explicitly so a knowable-offline empty input never reports success.
    if info.file_size <= 0:
        _job_fail(
            args,
            summary,
            "extract",
            EXIT_FILE_ERROR,
            f"Refusing to dry-run an empty ZIP member: {member_filename}",
        )
    project, plates = _peek_zip_3mf(state, info, max_bytes) if member_ext == ".3mf" else (False, [])
    if project:
        # The real run extracts this member and slices it like an STL.
        slice_refusal = dual_nozzle_slice_refusal(state.ctx.settings.printer_model)
        if slice_refusal:
            _job_fail(args, summary, "slice", EXIT_CONFIG_ERROR, slice_refusal)
        _require_single_plate_for_slice(state)
        predicted_remote_name = _predicted_sliced_remote_name(member_filename, getattr(args, "copies", 1))
    elif member_ext == ".3mf":
        summary["plate"] = _choose_plate(args, summary, member_filename, plates=plates)
    # --copies only multiplies models during slicing; a printer-ready member prints once.
    if not project and member_ext in PRINT_READY_EXTENSIONS and getattr(args, "copies", 1) != 1:
        logger.warning(
            "⚠️  --copies only applies when job slices a model; this printer-ready ZIP member will print once."
        )
        summary["copies_ignored"] = True
    # The real run's upload refuses a hot member; the dry run must say so too.
    heater = None if project else zip_member_heater_problem(state.source_path, info)
    if heater:
        _job_fail(
            args,
            summary,
            "validate",
            EXIT_FILE_ERROR,
            f"Refusing to upload {os.path.basename(member_filename)}: {heater}",
        )
    _complete_dry_run(
        state,
        status="dry_run_local_skipped",
        log_lines=(
            "🔍 Dry Run: ZIP archive contains a supported file; skipping extraction, slicing, upload, and print.",
        ),
        updates={
            "archive_entry": member_filename,
            "would_slice": project or _ext_would_slice(member_ext),
            "remote_name": predicted_remote_name,
        },
    )


def _handle_zip_source(state: _JobState) -> bool:
    """Validate and optionally extract a local ZIP source. Returns True when dry-run completed."""
    args = state.args
    summary = state.summary
    summary["would_extract"] = True
    logger.info("🚦 Job source is a ZIP archive; extracting a model file before continuing.")
    info, member_filename = _inspect_zip_member(state)
    member_ext = _file_extension(member_filename)
    # A member that will be sliced is refused before extraction, so the dry
    # run (which never extracts) and the real run fail the same way. A .3mf
    # member is unknown until extracted; the slice step decides that one.
    slice_refusal = dual_nozzle_slice_refusal(state.ctx.settings.printer_model)
    if slice_refusal and _ext_would_slice(member_ext) and member_ext != ".3mf":
        _job_fail(args, summary, "slice", EXIT_CONFIG_ERROR, slice_refusal)
    if member_ext in SLICEABLE_EXTENSIONS:
        predicted_remote_name = _predicted_sliced_remote_name(member_filename, getattr(args, "copies", 1))
    elif member_ext in PRINT_READY_EXTENSIONS:
        predicted_remote_name = member_filename
    else:
        predicted_remote_name = None
    _validate_predicted_remote_name_or_fail(
        args,
        summary,
        predicted_remote_name,
        "ZIP member would produce unsafe printer filename",
    )
    if getattr(args, "dry_run", False):
        _dry_run_zip_member(state, info, member_filename, member_ext, predicted_remote_name)
        return True
    try:
        extracted_path, _extracted_filename, archive_entry, _ = _extract_zip_model(
            state.source_path,
            state.workdir,
            argparse.Namespace(
                name=None,
                max_download_mb=getattr(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB),
                file=_namespace_get(args, "file", None),
            ),
        )
    except ValueError as exc:
        _job_fail(args, summary, "extract", EXIT_FILE_ERROR, str(exc))
    except OSError as exc:
        # Disk-full / permission error while writing the extracted member
        # must also route through the structured failure contract.
        _job_fail(
            args,
            summary,
            "extract",
            EXIT_FILE_ERROR,
            f"Could not extract ZIP member: {_exception_for_message(exc)}",
        )
    state.source_path = extracted_path
    state.ext = _file_extension(state.source_path)
    state.threemf_cache = None
    state.extracted_path = extracted_path
    summary["extracted_path"] = extracted_path
    summary["archive_entry"] = archive_entry
    return False


def _prepare_sliceable_source(state: _JobState) -> bool:
    """Validate and slice a model source. Returns True when dry-run completed."""
    args = state.args
    summary = state.summary
    slice_refusal = dual_nozzle_slice_refusal(state.ctx.settings.printer_model)
    if slice_refusal:
        _job_fail(args, summary, "slice", EXIT_CONFIG_ERROR, slice_refusal)
    summary["would_slice"] = True
    _require_single_plate_for_slice(state)
    predicted_remote_name = _predicted_sliced_remote_name(state.source_path, getattr(args, "copies", 1))
    if _safe_remote_name(predicted_remote_name) is None:
        _job_fail(
            args,
            summary,
            "validate",
            EXIT_FILE_ERROR,
            f"Sliced output would have unsafe printer filename: {_name_for_message(predicted_remote_name)!r}",
        )
    logger.info("🚦 Job source is a model file; slicing before upload.")
    if getattr(args, "dry_run", False):
        # Symmetry with the printer-ready dry-run branch: a 0-byte/unreadable
        # model is knowable offline and the real run deterministically fails
        # (OrcaSlicer errors on an empty STL), so dry-run must not report
        # success for it.
        _require_nonempty_local_file(state, state.source_path, kind="model file")
        _complete_dry_run(
            state,
            status="dry_run_local_skipped",
            log_lines=("🔍 Dry Run: local model is valid; skipping slicing, upload, and print.",),
            updates={"printable_path": state.source_path, "remote_name": predicted_remote_name},
        )
        return True
    try:
        slice_ns = _slice_args_for_job(state.source_path, args, state.workdir)
        slice_result = call_with_control(state.steps.get_slice(), slice_ns, control=state.control)
    except BambuError as exc:
        summary["printable_path"] = state.source_path
        detail = _last_error_for("slice", state.ctx, exc)
        _emit_job_failure(
            args,
            summary,
            "slice",
            _exit_code_from_error(exc),
            error=detail.get("error") if detail else None,
            detail=detail,
        )
        raise
    if isinstance(slice_result, SliceResult):
        state.printable_path = str(slice_result)
        if slice_result.orientation:
            summary["orientation"] = slice_result.orientation
        if slice_result.plates and len(slice_result.plates) > 1:
            summary["plates"] = list(slice_result.plates)
        if (
            slice_result.plates
            and slice_result.heater_summary is not None
            and slice_result.file_fingerprint is not None
        ):
            state.threemf_cache = _Cached3mfInspection(
                path=state.printable_path,
                would_slice=False,
                plates=list(slice_result.plates),
                heater_problem=slice_result.heater_summary.problem,
                file_fingerprint=slice_result.file_fingerprint,
            )
    else:
        state.printable_path = slice_result
    return False


def _prepare_presliced_source(state: _JobState) -> bool:
    """Validate a printer-ready source. Returns True when dry-run completed."""
    args = state.args
    summary = state.summary
    if state.orientation_requested:
        # The pose of a sliced file is fixed in its G-code; turning it
        # would need a re-slice, which job never does behind your back.
        _job_fail(
            args,
            summary,
            "validate",
            EXIT_COMMAND_ERROR,
            str(presliced_refusal(_portable_basename(state.source_path))),
        )
    remote_candidate = _portable_basename(state.source_path)
    if _safe_remote_name(remote_candidate) is None:
        _job_fail(
            args,
            summary,
            "validate",
            EXIT_FILE_ERROR,
            f"Refusing to upload file with unsafe name: {_name_for_message(remote_candidate)!r}",
        )
    summary["remote_name"] = remote_candidate
    inspection = _inspect_source_3mf(state) if state.ext == ".3mf" else None
    if inspection is not None:
        summary["plate"] = _choose_plate(args, summary, state.source_path, plates=inspection.plates)
    if not _is_http_url(state.source) and not state.extracted_path and getattr(args, "output", None):
        logger.warning(
            "⚠️  --output is only used when job/send downloads, extracts, or slices; ignoring it for a printer-ready local file."
        )
    if getattr(args, "copies", 1) != 1:
        # --copies only multiplies models during slicing; a printer-ready
        # .3mf/.gcode already fixes its plate layout, so it prints once.
        # Warn (and flag in the dry-run summary) instead of silently
        # printing 1 when N were requested.
        logger.warning("⚠️  --copies only applies when job slices a model; this printer-ready file will print once.")
        summary["copies_ignored"] = True
    logger.info("🚦 Job source is already printer-ready; upload will use it directly.")
    if getattr(args, "dry_run", False):
        _require_nonempty_local_file(state, state.source_path, kind="printer-ready file")
        heater = inspection.heater_problem if inspection is not None else file_heater_problem(state.source_path)
        if heater:
            # The real run's upload refuses this file; the dry run must say so.
            _job_fail(
                args,
                summary,
                "validate",
                EXIT_FILE_ERROR,
                f"Refusing to upload {os.path.basename(state.source_path)}: {heater}",
            )
        _complete_dry_run(
            state,
            status="dry_run_local_skipped",
            log_lines=("🔍 Dry Run: printer-ready file is valid; skipping upload and print.",),
            updates={"printable_path": state.source_path},
        )
        return True
    state.printable_path = state.source_path
    return False


def _upload_printable(state: _JobState) -> str:
    args = state.args
    summary = state.summary
    summary["printable_path"] = state.printable_path
    summary["would_upload"] = True
    upload_ns = argparse.Namespace(
        file=state.printable_path,
        dry_run=False,
        json=False,
        progress=not getattr(args, "json", False),
        _resolved_paths=True,
        upload_timeout=_namespace_get(args, "upload_timeout", None),
        network_timeout=_namespace_get(args, "network_timeout", None),
    )
    cached = state.threemf_cache
    if (
        cached is not None
        and cached.path == state.printable_path
        and not cached.would_slice
        and cached.plates
        and cached.heater_problem is None
        and cached.file_fingerprint is not None
        and state.printable_path is not None
        and cached.file_fingerprint.matches(state.printable_path)
    ):
        upload_ns.heater_verified_path = state.printable_path
        upload_ns.heater_verified_fingerprint = cached.file_fingerprint
    if state.control is not None:
        state.control.report("Uploading", 0, os.path.basename(state.printable_path or ""))
    try:
        remote_name = call_with_control(state.steps.get_upload(), upload_ns, control=state.control)
    except BambuError as exc:
        detail = _last_error_for("upload", state.ctx, exc)
        _emit_job_failure(
            args,
            summary,
            "upload",
            _exit_code_from_error(exc),
            error=detail.get("error") if detail else None,
            detail=detail,
        )
        raise
    summary["remote_name"] = remote_name
    summary["uploaded"] = True
    printer = getattr(state.ctx, "_printer", None)
    if printer is not None and printer.last_size_verified is not None:
        summary["size_verified"] = printer.last_size_verified
    replaced = getattr(printer, "last_upload_replaced", None)
    if isinstance(replaced, bool):
        summary["replaced"] = replaced
    return remote_name


def _dispatch_print(state: _JobState, remote_name: str) -> str | None:
    args = state.args
    summary = state.summary
    if getattr(args, "upload_only", False):
        next_cmd = _format_plate_command(
            _print_next_command(args, remote_name, plate=summary.get("plate"), include_json=False, ctx=state.ctx)
        )
        logger.info(f"✅ Job uploaded {remote_name}; print not started because --upload-only was set. Run: {next_cmd}")
        if getattr(args, "json", False):
            summary["status"] = "uploaded"
            summary["next_command"] = _print_next_command(args, remote_name, plate=summary.get("plate"), ctx=state.ctx)
            _emit_job_ok(summary)
        return state.printable_path

    if not getattr(args, "confirm", False):
        next_cmd = _format_plate_command(
            _print_next_command(args, remote_name, plate=summary.get("plate"), include_json=False, ctx=state.ctx)
        )
        logger.warning(f"⚠️  Job uploaded {remote_name}, but print was not started. To print it now, run: {next_cmd}")
        if getattr(args, "json", False):
            summary["status"] = "uploaded_not_printed"
            summary["next_command"] = _print_next_command(args, remote_name, plate=summary.get("plate"), ctx=state.ctx)
            _emit_job_ok(summary)
        return state.printable_path

    if summary.get("size_verified") is False:
        # The heater check read the local file; a truncated copy is not that file.
        summary["next_command"] = _print_next_command(args, remote_name, plate=summary.get("plate"), ctx=state.ctx)
        _job_fail(
            args,
            summary,
            "upload",
            EXIT_NETWORK_ERROR,
            f"Uploaded {remote_name}, but the printer would not confirm its size, so the print was not started. "
            "Check the file on the printer, then start it with 'plate print'.",
        )
    _require_reviewed_source(state)
    plates = summary.get("plates")
    if plates:
        # One start prints one plate: "printed" would hide that the rest was not.
        summary["next_command"] = _print_next_command(args, remote_name, plate=plates[0], ctx=state.ctx)
        _job_fail(
            args,
            summary,
            "print",
            EXIT_COMMAND_ERROR,
            f"Uploaded {remote_name}, but the copies do not fit on one plate: it has {len(plates)} plates and a "
            "print runs one at a time, so none was started. Start each with 'plate print --plate N'.",
        )
    summary["would_print"] = True
    if state.control is not None:
        state.control.report("Starting the print", None, remote_name)
    try:
        state.steps.get_print()(
            argparse.Namespace(
                file=remote_name,
                confirm=True,
                dry_run=False,
                use_ams=getattr(args, "use_ams", False),
                ams_mapping=getattr(args, "ams_mapping", None),
                timelapse=getattr(args, "timelapse", False),
                skip_bed_leveling=getattr(args, "skip_bed_leveling", False),
                skip_flow_cali=getattr(args, "skip_flow_cali", False),
                plate=summary.get("plate") or getattr(args, "plate", None),
                printer=_namespace_get(args, "printer"),
                command_timeout=_namespace_get(args, "command_timeout", None),
                network_timeout=_namespace_get(args, "network_timeout", None),
                json=False,
            )
        )
    except BambuError as exc:
        detail = _last_error_for("print", state.ctx, exc)
        if detail and detail.get("sent") is True:
            # The print command went out unacknowledged: it may be printing,
            # so "printed: false" would invite a retry and a second print.
            summary["printed"] = None
        summary["next_command"] = build_next_command(["status", "--json"], args=args, ctx=state.ctx)
        summary["recovery_hint"] = (
            "Upload succeeded but print start was not confirmed. Check printer status before retrying."
        )
        _emit_job_failure(
            args,
            summary,
            "print",
            _exit_code_from_error(exc),
            error=detail.get("error") if detail else None,
            detail=detail,
        )
        raise
    summary["printed"] = True
    summary["status"] = "printed"
    if getattr(args, "json", False):
        _emit_job_ok(summary)
    return state.printable_path


def _handle_list_files(state: _JobState) -> None:
    """List supported files in a ZIP archive and exit without slicing/printing."""
    args = state.args
    summary = state.summary
    if state.source_arg.startswith("-"):
        _job_fail(args, summary, "validate", EXIT_FILE_ERROR, f"Invalid source: {state.source_arg}")
    if _looks_like_url(state.source) or _is_http_url(state.source):
        _validate_url_source(state)
        max_download_mb_error = _max_download_mb_error(args)
        if max_download_mb_error:
            _job_fail(args, summary, "validate", EXIT_COMMAND_ERROR, max_download_mb_error)
        if _is_http_url(state.source):
            unsupported_ext = _known_unsupported_download_extension(urlparse(state.source).path)
            if unsupported_ext:
                summary["extension"] = unsupported_ext
                _job_fail(args, summary, "validate", EXIT_FILE_ERROR, _unsupported_download_message(unsupported_ext))
    try:
        catalog = inspect_source_catalog(
            state.source,
            max_download_mb=int(_namespace_get(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)),
        )
    except BambuError as exc:
        _emit_job_failure(
            args,
            summary,
            getattr(exc, "failed_step", None) or "resolve",
            _exit_code_from_error(exc),
            error=str(exc),
        )
        raise
    except urllib.error.HTTPError as exc:
        failure = http_failure(exc)
        _fail_job_with_failure(args, summary, failure)
    except (urllib.error.URLError, http.client.HTTPException) as exc:
        failure = network_failure(exc, allow_private_ips=state.ctx.settings.allow_private_ips)
        _fail_job_with_failure(args, summary, failure)
    except (ValueError, OSError) as exc:
        _job_fail(args, summary, "extract", EXIT_FILE_ERROR, _exception_for_message(exc))
    emit_file_catalog(args, summary["command"], catalog)


def _fail_job_with_failure(args, summary, failure) -> NoReturn:
    """Fail the job with a shared download failure report (see ``download.failures``)."""
    if failure.hint:
        logger.info(f"   {failure.hint}")
    summary.update(failure.extra)
    _job_fail(args, summary, failure.failed_step, failure.exit_code, failure.message)


def _refuse_model_site_source(state: _JobState) -> None:
    """A model-site link is never fetched: fail before any network access, dry run or not."""
    try:
        refuse_model_site_url(state.source, state.summary["command"])
    except BambuError as exc:
        state.summary["detail"] = exc.detail
        _emit_job_failure(state.args, state.summary, "validate", exc.exit_code, str(exc))
        raise


def _run_job(ctx, args, steps=None, *, control: OperationControl | None = None):
    """Agent-friendly one-shot workflow: URL/local file -> slice if needed -> upload -> optional print."""
    state = _init_job_state(ctx, args, steps, control=control)
    _refuse_model_site_source(state)
    if _namespace_get(args, "list_files", False):
        _handle_list_files(state)
        return None
    _validate_job_inputs(state)

    held_printer = ready_printer = None
    try:
        if getattr(args, "dry_run", False) and _is_http_url(state.source):
            _dry_run_url_source(state)
            return None

        _resolve_source_path(state)
        if state.ext in ARCHIVE_DOWNLOAD_EXTENSIONS and _handle_zip_source(state):
            return state.source_path

        if _source_would_slice(state):
            if _prepare_sliceable_source(state):
                return state.source_path
        elif state.ext in PRINT_READY_EXTENSIONS:
            if _prepare_presliced_source(state):
                return state.source_path
        else:
            supported = ", ".join(SLICEABLE_EXTENSIONS + PRINT_READY_EXTENSIONS + ARCHIVE_DOWNLOAD_EXTENSIONS)
            _job_fail(
                args,
                state.summary,
                "validate",
                EXIT_FILE_ERROR,
                f"Unsupported source file type '{state.ext or 'none'}'. Supported types: {supported}",
            )

        if (
            getattr(args, "confirm", False)
            and not getattr(args, "upload_only", False)
            and not getattr(args, "dry_run", False)
        ):
            try:
                candidate = ctx.printer()
                ready_printer = candidate if callable(getattr(candidate, "hold_mqtt", None)) else None
                hold_mqtt = getattr(candidate, "hold_mqtt", None)
                # A connection somebody else holds (the TUI) is theirs to close.
                if callable(hold_mqtt) and not getattr(candidate, "mqtt_held", False):
                    hold_mqtt()
                    held_printer = candidate
            except (BambuError, RuntimeError):
                held_printer = ready_printer = None
            if ready_printer is not None:
                _require_printer_ready(state, ready_printer)

        _require_reviewed_source(state)
        remote_name = _upload_printable(state)
        return _dispatch_print(state, remote_name)
    finally:
        if held_printer is not None:
            release_mqtt = getattr(held_printer, "release_mqtt", None)
            if callable(release_mqtt):
                try:
                    release_mqtt()
                except Exception:
                    pass
        if os.environ.get("BAMBU_KEEP_WORKDIR") != "1":
            for temp_dir in state.temp_dirs:
                if temp_dir and os.path.exists(temp_dir):
                    shutil.rmtree(temp_dir, ignore_errors=True)
