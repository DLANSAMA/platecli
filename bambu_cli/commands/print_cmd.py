"""Start a print of a file already on the printer."""

from bambu_cli.argutils import build_next_command, format_plate_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.config import get_command_timeout, get_network_timeout
from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_CONFIG_ERROR, EXIT_FILE_ERROR
from bambu_cli.context import RuntimeContext
from bambu_cli.download.naming import (
    _is_print_ready_name,
    _name_for_message,
    _print_ready_error_message,
    _safe_remote_name,
)
from bambu_cli.errors import abort
from bambu_cli.job import _parse_print_options, _print_next_command, dual_nozzle_refusal, generate_print_payload
from bambu_cli.logging_utils import logger
from bambu_cli.printer_models import get_model
from bambu_cli.utils import emit_json


def _looks_like_local_path(value: str) -> bool:
    """True when *value* carries a path separator, so it cannot be a printer-side name."""
    return "/" in value or "\\" in value


def _local_path_error(path: str, *, args=None, ctx=None) -> tuple[str, list[str]]:
    """Message + next_command tokens for a local path handed to `print`.

    A model file (STL/STEP/OBJ) needs slicing, so `job` is the one-step fix.
    An already-sliced 3MF/G-code only needs `upload` before `print <name>`.
    """
    shown = _name_for_message(path)
    plate_prefix = format_plate_command(build_next_command([], args=args, ctx=ctx), include_json=False)
    if _is_print_ready_name(path):
        next_command = build_next_command(["upload", shown], args=args, ctx=ctx)
        fix = f"upload it first with `{plate_prefix} upload {shown}`, then `{plate_prefix} print <name> --confirm`"
    else:
        next_command = build_next_command(["job", shown, "--confirm"], args=args, ctx=ctx)
        fix = f"slice, upload and print it in one step with `{plate_prefix} job {shown} --confirm`"
    message = (
        f"`print` starts a file that is already on the printer, by name "
        f"(for example `{plate_prefix} print model.gcode.3mf --confirm`). "
        f"{shown!r} looks like a local path: {fix}."
    )
    return message, next_command


def cmd_print(args, ctx=None):
    """Start printing a file already on the printer."""

    ctx = ctx or RuntimeContext.for_request(args)
    dry_run = getattr(args, "dry_run", False)
    basename = str(args.file or "")

    if _safe_remote_name(basename) is None:
        if _looks_like_local_path(basename):
            # A path with separators is never a printer-side name. Blaming the
            # user for an "unsafe name" hides the real mistake: `print` takes
            # the name of a file already on the printer, and the local file
            # needs `job` (model) or `upload` (sliced) first.
            message, next_command = _local_path_error(basename, args=args, ctx=ctx)
            abort(
                message,
                exit_code=EXIT_FILE_ERROR,
                failed_step="validate",
                next_command=next_command,
                extra={"file": basename},
            )
        message = f"Refusing to print file with unsafe name: {_name_for_message(basename)!r}"
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": basename},
        )
    if not _is_print_ready_name(basename):
        message = _print_ready_error_message(basename, "print")
        abort(
            message,
            exit_code=EXIT_FILE_ERROR,
            failed_step="validate",
            extra={"file": basename},
        )

    ams_mapping, print_option_error = _parse_print_options(args)
    if print_option_error:
        abort(
            print_option_error,
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="validate",
            extra={"file": basename},
        )

    # Before the confirm gate and before any network work: a refused model must
    # not be handed a next_command that would be refused again.
    refusal = dual_nozzle_refusal(ctx.settings.printer_model)
    if refusal:
        abort(refusal, exit_code=EXIT_CONFIG_ERROR, failed_step="config", extra={"file": basename})

    if not args.confirm and not dry_run:
        logger.warning("⚠️  This will START a print. Add --confirm to proceed.")
        if bool(_namespace_get(args, "json", False)):
            from bambu_cli.contracts import Print

            emit_json(
                Print(
                    status="confirmation_required",
                    command="print",
                    file=basename,
                    printed=False,
                    next_command=_print_next_command(args, basename, ctx=ctx),
                )
            )
        abort("", exit_code=EXIT_COMMAND_ERROR)

    plate = getattr(args, "plate", None)
    plate = plate if isinstance(plate, int) and not isinstance(plate, bool) and plate >= 1 else 1
    printer = ctx.printer()
    from bambu_cli.protocols.mqtt import ensure_ready_to_print, execute_print_command

    if dry_run:
        execute_print_command(
            printer,
            None,
            basename,
            dry_run=True,
            network_timeout=get_network_timeout(args),
        )
        ensure_ready_to_print(printer, basename)
    else:
        model = get_model(ctx.settings.printer_model)
        payload = generate_print_payload(
            basename,
            use_ams=getattr(args, "use_ams", False),
            ams_mapping=ams_mapping,
            timelapse=getattr(args, "timelapse", False),
            bed_leveling=not getattr(args, "skip_bed_leveling", False),
            flow_cali=not getattr(args, "skip_flow_cali", False),
            plate=plate,
            model=model,
            # The detected storage layout corrects the model-derived url: the A1
            # generation keeps files in the FTP root, not under /model/.
            url=printer.print_url(basename, model=model, timeout=get_network_timeout(args)),
        )
        if basename.lower().endswith(".gcode"):
            # project_file names Metadata/plate_<n>.gcode inside a 3MF, which a plain
            # .gcode does not have; the separate gcode_file command is documented by
            # the community but reported not to start custom files. Neither path has
            # been verified on a printer, so say so rather than imply it works.
            logger.warning(
                f"⚠️  Starting a plain .gcode file over LAN is not verified on Bambu firmware. If {basename} "
                "does not start, print a sliced .3mf instead or start the file from the printer's screen."
            )
        # Last thing before the start, so the answer is as recent as it can be.
        before = ensure_ready_to_print(printer, basename)
        execute_print_command(
            printer,
            payload,
            basename,
            dry_run=False,
            command_timeout=get_command_timeout(args),
            baseline_error=before.get("print_error"),
        )
    if bool(_namespace_get(args, "json", False)):
        from bambu_cli.contracts import Print

        emit_json(
            Print(
                status="dry_run_ok" if dry_run else "print_started",
                command="print",
                file=basename,
                printed=not dry_run,
                dry_run=bool(dry_run),
                plate=plate,
            )
        )
    return basename
