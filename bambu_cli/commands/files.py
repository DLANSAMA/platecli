"""File ops: upload, list, delete on the printer."""

import os
import re
import sys

from bambu_cli.argutils import build_next_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.config import get_network_timeout, get_upload_timeout
from bambu_cli.constants import (
    EXIT_COMMAND_ERROR,
    EXIT_FILE_ERROR,
    EXIT_NETWORK_ERROR,
    EXIT_PRINTER_ERROR,
    FTP_MODEL_DIR,
)
from bambu_cli.context import RuntimeContext
from bambu_cli.download.naming import (
    _is_print_ready_name,
    _name_for_message,
    _print_ready_error_message,
    _safe_remote_name,
)
from bambu_cli.errors import AuthError, BambuError, TLSError, abort
from bambu_cli.fsutil import _portable_basename
from bambu_cli.gcode_limits import FileFingerprint, file_heater_problem
from bambu_cli.logging_utils import logger
from bambu_cli.operation import OperationControl
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import emit_json

# What the firmware reports as the file when it prints a plate of a 3MF: it does
# not say which 3MF.
_PLATE_MEMBER_RE = re.compile(r"plate_\d+")


def _print_name_key(name):
    """``model.gcode.3mf`` / ``model.3mf`` / ``model`` all compare as ``model``."""
    base = _portable_basename(str(name or "")).lower()
    for suffix in (".3mf", ".gcode"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base


def _printing_state(printer, filename):
    """What the printer's own status says about ``filename``.

    Returns one of:

    - ``"this"``: an active print of ``filename``.
    - ``"unnamed"``: an active print that names no file. Deltas can add up to a
      "complete" report with neither ``gcode_file`` nor ``subtask_name``, and
      "not this file" cannot be told apart from that.
    - ``"other"``: idle, or printing a different file.
    - ``"unknown"``: no complete, fresh status could be read.

    A fresh, complete status is required: mid-print the printer streams deltas
    that carry neither ``gcode_state`` nor the file name, and a cached or
    partial report must not let the guard pass while printing. TLS-pin and
    login failures are real errors and propagate.
    """
    from bambu_cli.protocols.mqtt_cmd import READY_GCODE_STATES

    try:
        data = printer.status(retries=1, require_complete=True, fresh=True)
    except (AuthError, TLSError):
        raise
    except Exception as exc:  # noqa: BLE001 -- any other failure means "cannot tell"
        logger.debug(f"Could not read the printer's current job: {exc}")
        return "unknown"
    state = str(data.get("gcode_state") or "").strip().upper() if isinstance(data, dict) else ""
    if not state:
        return "unknown"
    if state in READY_GCODE_STATES:
        return "other"
    # Any other state, a new one included, counts as printing.
    names = {_print_name_key(data.get("subtask_name")), _print_name_key(data.get("gcode_file"))} - {""}
    if not any(not _PLATE_MEMBER_RE.fullmatch(name) for name in names):
        return "unnamed"
    return "this" if _print_name_key(filename) in names else "other"


def _refuse_if_printing(printer, filename, *, verb, exists=None, extra=None):
    """Abort unless it is known that ``filename`` is not the file being printed.

    Fails closed: when the status cannot be read the command is refused. The
    one exception is an upload (``exists`` given: a callable answering whether
    the file is on the printer) when the printer says there is no such file:
    with no existing file there is nothing to pull out from under a print.
    """
    state = _printing_state(printer, filename)
    if state == "other":
        return
    extra = extra or {}
    if state == "unknown":
        if exists is not None:
            try:
                there = exists()
            except (AuthError, TLSError):
                raise
            except Exception as exc:  # noqa: BLE001 -- unknown stays unknown
                logger.debug(f"Could not check whether {filename} is on the printer: {exc}")
                there = None
            if there is False:
                return
        abort(
            f"Could not read the printer's status, so it is unknown whether it is printing {filename}. "
            f"Not {verb} it. Try again when the printer answers.",
            exit_code=EXIT_PRINTER_ERROR,
            failed_step="upload" if exists is not None else "delete",
            extra={**extra, "printer_status": "unknown"},
        )
    what = (
        f"is printing {filename}"
        if state == "this"
        else f"is printing but did not say which file, so it may be {filename}"
    )
    abort(
        f"The printer {what} right now; {verb} it would pull that file out from under the print. "
        "Wait for the print to finish" + (", or upload under a different name." if exists is not None else "."),
        exit_code=EXIT_PRINTER_ERROR,
        failed_step="upload" if exists is not None else "delete",
        extra=extra,
    )


def cmd_upload(args, ctx=None, *, control: OperationControl | None = None):
    """Upload a file to the printer via FTPS with binary retry/resume."""
    ctx = ctx or RuntimeContext.for_request(args)
    filepath = str(args.file) if _namespace_get(args, "_resolved_paths", False) is True else _expand_path(args.file)
    if filepath.startswith("-"):
        message = f"Invalid filepath: {_path_for_message(filepath)}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath},
        )
    if not os.path.exists(filepath):
        message = f"File not found: {_path_for_message(filepath)}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath},
        )
    from bambu_cli.slicer.options import _directory_input_message, _is_directory_input

    if _is_directory_input(filepath):
        message = _directory_input_message(filepath)
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath},
        )

    filename = _portable_basename(filepath)
    if filename.startswith("-") or _safe_remote_name(filename) is None:
        message = f"Refusing to upload file with unsafe name: {_name_for_message(filename)!r}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath, "remote_name": filename},
        )
    if not _is_print_ready_name(filename):
        message = _print_ready_error_message(filename, "upload")
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath, "remote_name": filename},
        )
    try:
        filesize = os.path.getsize(filepath)
    except OSError as exc:
        message = f"Could not read file size for {_path_for_message(filepath)}: {_exception_for_message(exc)}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath, "remote_name": filename},
        )
    if filesize <= 0:
        message = f"Refusing to upload empty file: {_path_for_message(filepath)}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath, "remote_name": filename, "bytes": filesize},
        )
    verified_path = getattr(args, "heater_verified_path", None)
    verified_fp = getattr(args, "heater_verified_fingerprint", None)
    if (
        isinstance(verified_path, str)
        and _expand_path(verified_path) == filepath
        and isinstance(verified_fp, FileFingerprint)
        and verified_fp.matches(filepath)
    ):
        heater = None
    else:
        heater = file_heater_problem(filepath)
    if heater:
        # A pre-sliced 3MF from a download or another slicer carries G-code
        # platecli never generated; hold it to the limits slicing obeys.
        message = f"Refusing to upload {filename}: {heater}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filepath, "remote_name": filename},
        )
    if getattr(args, "dry_run", False):
        logger.info(f"🔍 Dry Run: Validating printer connectivity for {filename}...")
        printer = ctx.printer()
        try:
            # Uploads go over FTPS, so the dry-run must exercise FTPS, not MQTT.
            with printer.get_ftp_client(timeout=get_network_timeout(args)):
                pass
            logger.info("   ✅ Printer reachable.")
        except BambuError as exc:
            exc.extra = {"file": filepath, "remote_name": filename, **exc.extra}
            exc.failed_step = "dry_run"
            raise
        except Exception as exc:
            import ssl

            # Surface the real cause: a cert-pin mismatch (ssl.SSLError from
            # verify_cert_fingerprint), a bad access code (530 error_perm), and a
            # printer that is simply off all reach this bare except, but they are
            # NOT the same failure — reporting a fixed "Could not reach printer"
            # hides a security-relevant TLS pin failure behind an off-printer
            # diagnosis. Mirror doctor.py's FTPS probe: include the exception.
            detail = _exception_for_message(exc)
            message = f"Dry run failed: could not reach printer: {detail}"
            if isinstance(exc, ssl.SSLError):
                message += (
                    " (a TLS error can mean the camera/FTPS certificate no longer matches a "
                    "configured cert_fingerprint pin — verify the printer's certificate)"
                )
            abort(
                message,
                exit_code=EXIT_NETWORK_ERROR,
                failed_step="dry_run",
                extra={"file": filepath, "remote_name": filename},
            )

        logger.info(f"   ✅ Local file {_path_for_message(filepath)} exists ({filesize // 1024}KB)")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Upload

            emit_json(
                Upload(
                    status="dry_run_ok",
                    command="upload",
                    file=filepath,
                    remote_name=filename,
                    bytes=filesize,
                    uploaded=False,
                )
            )
        return filename

    printer = ctx.printer()
    try:
        _refuse_if_printing(
            printer,
            filename,
            verb="replacing",
            exists=lambda: printer.remote_file_exists(printer.remote_file_path(filename)),
            extra={"file": filepath, "remote_name": filename},
        )
    except BambuError as exc:
        exc.extra = {"file": filepath, "remote_name": filename, **exc.extra}
        raise
    logger.info(f"📤 Uploading {filename} ({filesize // 1024}KB)...")

    progress = None
    task_id = None
    upload_callback = None
    on_resume = None
    uploaded_bytes = 0
    try:
        if control is not None:
            control.report("Uploading", 0, filename)

            def _control_cb(block):
                nonlocal uploaded_bytes
                uploaded_bytes = min(filesize, uploaded_bytes + len(block))
                pct = int((uploaded_bytes / filesize) * 100) if filesize > 0 else None
                control.report("Uploading", pct, filename)

            def _control_resume(n):
                nonlocal uploaded_bytes
                uploaded_bytes = max(0, min(filesize, int(n)))
                pct = int((uploaded_bytes / filesize) * 100) if filesize > 0 else None
                control.report("Uploading", pct, filename)

            upload_callback = _control_cb
            on_resume = _control_resume
        else:
            try:
                if not getattr(args, "json", False) and getattr(args, "progress", True) and sys.stdout.isatty():
                    from rich.progress import DownloadColumn, Progress, TimeRemainingColumn, TransferSpeedColumn

                    started_progress = Progress(
                        "[progress.description]{task.description}",
                        "[progress.percentage]{task.percentage:>3.0f}%",
                        DownloadColumn(),
                        TransferSpeedColumn(),
                        TimeRemainingColumn(),
                        transient=True,
                    )
                    started_progress.start()
                    progress = started_progress
                    task_id = progress.add_task(f"Uploading {filename}...", total=filesize)

                    def _cb(block):
                        nonlocal uploaded_bytes
                        next_bytes = min(filesize, uploaded_bytes + len(block))
                        delta = max(0, next_bytes - uploaded_bytes)
                        uploaded_bytes = next_bytes
                        if delta:
                            progress.update(task_id, advance=delta)

                    def _on_resume(n):
                        nonlocal uploaded_bytes
                        uploaded_bytes = max(0, min(filesize, int(n)))
                        progress.update(task_id, completed=uploaded_bytes)

                    upload_callback = _cb
                    on_resume = _on_resume
            except ImportError:
                pass

        success = printer.upload_file(
            filepath,
            printer.remote_file_path(filename),
            timeout=get_upload_timeout(args),
            progress_callback=upload_callback,
            on_resume=on_resume,
        )
    except BambuError as exc:
        exc.extra = {"file": filepath, "remote_name": filename, **exc.extra}
        raise
    finally:
        if progress is not None:
            progress.stop()

    if success:
        replaced = getattr(printer, "last_upload_replaced", None)
        if replaced is not True and replaced is not False:
            replaced = None
        logger.info(f"✅ Uploaded {filename} to printer")
        if replaced:
            logger.warning(f"⚠️  Replaced the existing {filename} on the printer.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Upload

            emit_json(
                Upload(
                    status="uploaded",
                    command="upload",
                    file=filepath,
                    remote_name=filename,
                    bytes=filesize,
                    uploaded=True,
                    size_verified=printer.last_size_verified,
                    replaced=replaced,
                )
            )
        return filename
    else:
        reason = getattr(printer, "last_upload_error", None)
        attempts = getattr(printer, "last_upload_attempts", 0)
        if not isinstance(attempts, int) or isinstance(attempts, bool):
            attempts = 0
        if not isinstance(reason, str) or not reason.strip():
            reason = None
        if reason and attempts:
            unit = "attempt" if attempts == 1 else "attempts"
            message = f"Upload failed after {attempts} {unit}: {reason}"
        elif reason:
            message = f"Upload failed: {reason}"
        elif attempts:
            unit = "attempt" if attempts == 1 else "attempts"
            message = f"Upload failed after {attempts} {unit}."
        else:
            message = "Upload failed."
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="upload",
            extra={"file": filepath, "remote_name": filename},
        )


def cmd_files(args, ctx=None):
    """List files on the printer."""
    ctx = ctx or RuntimeContext.for_request(args)
    json_mode = bool(_namespace_get(args, "json", False))
    try:
        printer = ctx.printer()
        model_dir = printer.storage_layout()
        files = printer.list_files(model_dir)
        if files is None:
            raise Exception("Failed to list files via printer API")
        if model_dir != FTP_MODEL_DIR:
            # The FTP root also holds system directories (recorder, logger,
            # cache, ipcam, ...) and OTA bundles that /model/ never had; show
            # print-ready files only so the listing stays meaningful.
            files = [f for f in files if _is_print_ready_name(_portable_basename(f))]
        # Half-finished uploads (see BambuPrinter.upload_file) are not files.
        from bambu_cli.printer import is_upload_temp_name

        files = [f for f in files if not is_upload_temp_name(f)]
        remote_files = [{"name": _portable_basename(path), "path": path} for path in files]
        if json_mode:
            from bambu_cli.contracts import Files, RemoteFile

            emit_json(
                Files(
                    status="ok",
                    command="files",
                    count=len(remote_files),
                    files=[RemoteFile(name=item["name"], path=item["path"]) for item in remote_files],
                )
            )
            return
        if not files:
            logger.info("No files on printer.")
            return
        logger.info("📁 Files on printer:")
        for f in files:
            # Names come from the printer's FTP listing; never let one write
            # terminal control sequences (OSC 52 clipboard, screen clears).
            logger.info(f"   {display_safe(f)}")
    except BambuError as exc:
        exc.extra = {"files": [], **exc.extra}
        raise
    except Exception as e:
        message = f"Error listing files: {e}"
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="ftps",
            extra={"files": []},
        )


def cmd_delete(args, ctx=None):
    """Delete a file from the printer via FTPS."""
    ctx = ctx or RuntimeContext.for_request(args)
    filename = str(args.file or "")
    if filename.startswith("-") or _safe_remote_name(filename) is None:
        message = f"Refusing to delete file with unsafe name: {_name_for_message(filename)!r}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": filename, "deleted": False},
        )
    if not args.confirm:
        logger.warning(f"⚠️  This will DELETE '{filename}' from the printer. Add --confirm to proceed.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Delete

            emit_json(
                Delete(
                    status="confirmation_required",
                    command="delete",
                    file=filename,
                    deleted=False,
                    next_command=build_next_command(["delete", filename, "--confirm", "--json"], args=args, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)

    try:
        printer = ctx.printer()
        _refuse_if_printing(printer, filename, verb="deleting", extra={"file": filename, "deleted": False})
        if printer.delete_file(printer.remote_file_path(filename)):
            logger.info(f"🗑️  Deleted {filename} from printer")
            if bool(_namespace_get(args, "json", False)):
                from bambu_cli.contracts import Delete

                emit_json(Delete(status="deleted", command="delete", file=filename, deleted=True))
        else:
            raise Exception("Delete operation failed in printer client.")
    except BambuError as exc:
        exc.extra = {"file": filename, "deleted": False, **exc.extra}
        raise
    except Exception as e:
        message = f"Delete failed: {e}"
        abort(
            message,
            exit_code=EXIT_NETWORK_ERROR,
            failed_step="ftps",
            extra={"file": filename, "deleted": False},
        )
