"""The argparse tree: every subcommand, flag, and default `plate` accepts.

Split out of ``bambu_cli.cli`` so that code which needs to *build a namespace*
does not have to import the entrypoint. The interactive wizard and TUI both
construct a `job` namespace from real parser defaults rather than hand-rolling
one; importing ``cli`` to do that dragged the whole entry module — and its
process-terminating ``main()`` — into the domain layer (audit item A1).

``build_parser()`` remains the single source of truth for the command set:
``scripts/cli_help_smoke.py`` and ``tests/ci_workflow_smoke.py`` both walk this
tree instead of hand-maintaining a parallel list. Add a subcommand here and
those follow automatically.

Nothing in this module terminates the process: the parsers raise or call
argparse's own ``self.exit`` so ``bambu_cli.cli`` stays the only module holding
``sys.exit`` (a blocking CI grep).
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import NamedTuple

from bambu_cli.constants import DEFAULT_MAX_DOWNLOAD_MB, DEFAULT_ORIENT_MODE, EXIT_COMMAND_ERROR
from bambu_cli.printer_models import supported_models_text
from bambu_cli.utils import emit_json


def positive_seconds(value):
    """argparse type for a timeout: a positive, finite number of seconds.

    ``float`` alone accepted ``-5``, ``0``, ``nan`` and ``inf``; ``nan``/``inf``
    meant a slice could never time out and a negative value failed deep inside
    a socket call instead of at the command line.
    """
    import math

    from bambu_cli.constants import MAX_TIMEOUT_SECONDS

    try:
        seconds = float(value)
    except (TypeError, ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds (got {value!r})") from None
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive number of seconds (got {value!r})")
    if seconds > MAX_TIMEOUT_SECONDS:
        raise argparse.ArgumentTypeError(f"must be at most {MAX_TIMEOUT_SECONDS} seconds (got {value!r})")
    return seconds


def positive_int(value):
    """argparse type for a 1-based index such as a plate number."""
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise argparse.ArgumentTypeError(f"must be a positive whole number (got {value!r})") from None
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be a positive whole number (got {value!r})")
    return number


class _SilentArgumentParser(argparse.ArgumentParser):
    """A parser whose error()/exit() never terminate the process.

    Used by the JSON-mode / command-guessing helpers below, which parse argv a
    second time purely to introspect it. The stock argparse error() calls
    exit(2) on a type-conversion failure (e.g. `--network-timeout abc`), which
    would bypass JsonArgumentParser.error before it can emit the JSON envelope
    and would classify the failure as exit 2 (EXIT_NETWORK_ERROR). Swallowing
    those aborts lets the real JsonArgumentParser own the error path.
    """

    def error(self, message):  # pragma: no cover -- exercised via helpers below
        raise _SilentParseError(message)

    def exit(self, status=0, message=None):  # pragma: no cover -- see above
        raise _SilentParseError(message or "")


class _SilentParseError(Exception):
    pass


def _argv_json_requested(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    # Textual scan first: even a parse that later fails on a bad typed flag must
    # still route through the JSON envelope when --json is present.
    if "--json" in argv:
        return True
    parser = _SilentArgumentParser(add_help=False, parents=[get_global_parser()])
    try:
        args, _ = parser.parse_known_args(argv)
    except _SilentParseError:
        return False
    return getattr(args, "json", False)


def _guess_command_from_argv(argv=None):
    if argv is None:
        argv = sys.argv[1:]
    parser = _SilentArgumentParser(add_help=False, parents=[get_global_parser()])
    parser.add_argument("command", nargs="?")
    try:
        args, _ = parser.parse_known_args(argv)
    except _SilentParseError:
        return "main"
    return args.command or "main"


class JsonArgumentParser(argparse.ArgumentParser):
    """argparse parser that keeps --json calls machine-readable on parse errors."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("conflict_handler", "resolve")
        # An abbreviated --conf must not reach the --confirm gate: agent policies
        # that look for the literal flag would be bypassed.
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    def error(self, message):
        if not _argv_json_requested():
            self.print_usage(sys.stderr)
            self.exit(EXIT_COMMAND_ERROR, f"{self.prog}: error: {message}\n")
        emit_json(
            {
                "status": "error",
                "command": _guess_command_from_argv(),
                "failed_step": "parse",
                "exit_code": EXIT_COMMAND_ERROR,
                "error": message,
            }
        )
        self.exit(EXIT_COMMAND_ERROR)


def rotation_spec(value):
    """argparse type for ``--rotate``: ``AXIS=DEGREES`` -> ``(axis, degrees)``."""
    from bambu_cli.mesh.orient import parse_rotation

    try:
        return parse_rotation(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _add_orient_args(parser):
    """How the model stands on the bed; shared by slice, job/send, orient and preview."""
    group = parser.add_argument_group(
        "orientation",
        "How the model stands on the bed (STL/OBJ/STEP and unsliced 3MF; a pre-sliced file is never re-oriented). "
        "See the ranked faces with 'plate orient FILE' or 'plate preview FILE'.",
    )
    group.add_argument(
        "--orient",
        choices=["keep", "auto"],
        default=None,
        help="auto: lay it on the best-ranked face, shown before slicing. keep: the pose the file was exported in. "
        f"Default: {DEFAULT_ORIENT_MODE}",
    )
    group.add_argument(
        "--face", type=positive_int, metavar="N", help="Lay the model on ranked face N (see 'plate orient FILE')"
    )
    group.add_argument(
        "--rotate",
        action="append",
        type=rotation_spec,
        metavar="AXIS=DEG",
        help="Then rotate about a bed axis (repeatable, in order), e.g. --rotate x=90 --rotate z=45",
    )


def _add_slice_override_args(parser):
    """Generic OrcaSlicer setting overrides shared by `slice` and `job`/`send`.

    These reach the full profile surface (see `slice --list-settings`) without a
    per-setting flag; the named tuning flags above are ergonomic shortcuts.
    """
    parser.add_argument(
        "--set",
        dest="set_process",
        action="append",
        metavar="KEY=VALUE",
        help="Override any OrcaSlicer process setting (repeatable); see 'slice --list-settings'.",
    )
    parser.add_argument(
        "--set-filament",
        dest="set_filament",
        action="append",
        metavar="KEY=VALUE",
        help="Override any OrcaSlicer filament setting (repeatable).",
    )
    parser.add_argument(
        "--settings-json",
        dest="settings_json",
        metavar="JSON",
        help='Bulk overrides as JSON: {"process": {...}, "filament": {...}} (agent-friendly).',
    )
    parser.add_argument("--layer-height", dest="layer_height", type=float, metavar="MM", help="Layer height in mm.")
    parser.add_argument(
        "--first-layer-height", dest="first_layer_height", type=float, metavar="MM", help="First-layer height in mm."
    )
    parser.add_argument(
        "--brim", dest="brim", type=float, metavar="MM", help="Brim width in mm (0 disables; >0 adds an outer brim)."
    )
    parser.add_argument(
        "--speed",
        dest="speed",
        type=float,
        metavar="MM/S",
        help="Main print speed (mm/s): sets outer/inner wall and sparse-infill speed.",
    )
    parser.add_argument(
        "--seam-position",
        dest="seam_position",
        choices=["nearest", "aligned", "back", "random"],
        help="Where to place layer seams.",
    )
    parser.add_argument(
        "--ironing",
        dest="ironing",
        choices=["none", "top", "topmost", "solid"],
        help="Ironing pass for smoother top surfaces (default none).",
    )
    parser.add_argument(
        "--support-threshold",
        dest="support_threshold",
        type=float,
        metavar="DEG",
        help="Support overhang threshold angle in degrees.",
    )
    parser.add_argument(
        "--fan-speed", dest="fan_speed", type=float, metavar="PCT", help="Maximum part-cooling fan speed (0-100%%)."
    )
    parser.add_argument(
        "--flow-ratio", dest="flow_ratio", type=float, metavar="RATIO", help="Filament flow ratio (e.g. 0.98)."
    )


def _add_job_arguments(parser):
    parser.add_argument("source", help="URL or local path to .stl/.step/.stp/.obj/.3mf/.gcode/.zip")
    parser.add_argument(
        "--confirm",
        action="store_true",
        help=(
            "Start the print after upload. Without it the model is still downloaded, sliced, and "
            "uploaded to the printer (status uploaded_not_printed); only the print start is withheld"
        ),
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="No-side-effect validation; skip download/slice/upload/print"
    )
    parser.add_argument(
        "--expect-plan",
        metavar="FINGERPRINT",
        help=(
            "Run only if this job's plan_fingerprint (from a reviewed --dry-run) matches; otherwise exit 5 "
            "before anything is downloaded, sliced, uploaded or printed"
        ),
    )
    parser.add_argument("--upload-only", action="store_true", help="Upload the printable but do not start the print")
    parser.add_argument(
        "--plate",
        type=positive_int,
        help="Plate of a multi-plate 3MF to print (default: for job/send, the only sliced plate or plate 1; for print, plate 1)",
    )
    parser.add_argument("--name", help="Save downloaded URL as filename before slicing/upload")
    parser.add_argument(
        "--file",
        metavar="FILE_OR_INDEX",
        default=None,
        help="Select a specific file by name, archive path, or 1-based index from a Printables page or ZIP archive",
    )
    parser.add_argument(
        "--list-files",
        action="store_true",
        help="List supported model/print files in a Printables page or ZIP archive and exit without slicing or printing",
    )
    parser.add_argument(
        "--output",
        help="Working/output directory for downloads, ZIP extraction, and sliced .3mf files (default: private temp dir)",
    )
    parser.add_argument(
        "--max-download-mb",
        type=int,
        default=DEFAULT_MAX_DOWNLOAD_MB,
        help=f"Maximum URL download and ZIP extraction size in MB (default: {DEFAULT_MAX_DOWNLOAD_MB})",
    )
    parser.add_argument(
        "--quality",
        default="standard",
        help="draft/standard/high/fine or numeric layer height like 0.12, 0.16, 0.20, 0.24, 0.28 (default: standard)",
    )
    parser.add_argument("--filament", type=str, default="PLA Basic", help="Filament type (e.g. 'PLA Basic', 'PETG')")
    parser.add_argument("--infill", type=int, default=15, help="Infill density %% (default: 15)")
    parser.add_argument("--pattern", default="3dhoneycomb", help="Infill pattern (default: 3dhoneycomb)")
    parser.add_argument(
        "--nozzle-temp", type=int, default=None, help="Nozzle temp °C (default: the filament profile's own)"
    )
    parser.add_argument(
        "--bed-temp",
        type=int,
        default=None,
        help="Bed temp °C for every plate type (default: the filament profile's own)",
    )
    parser.add_argument("--supports", action="store_true", help="Enable supports")
    parser.add_argument("--support-type", choices=["tree", "normal"], help="Support type: tree or normal")
    parser.add_argument("--support-interface-density", type=float, help="Support interface density %%")
    parser.add_argument(
        "--support-interface-pattern",
        choices=["rectilinear", "concentric", "honeycomb"],
        help="Support interface pattern",
    )
    parser.add_argument("--walls", type=int, help="Number of walls/perimeters")
    parser.add_argument(
        "--wall-type", choices=["normal", "classic", "archaic"], help="Wall type: normal (arachne) or classic"
    )
    parser.add_argument("--top-layers", type=int, help="Number of top layers")
    parser.add_argument("--bottom-layers", type=int, help="Number of bottom layers")
    parser.add_argument("--accel-wall", type=int, help="Inner wall acceleration (mm/s²)")
    parser.add_argument("--accel-wall-outer", type=int, help="Outer wall acceleration (mm/s²)")
    parser.add_argument("--accel-infill", type=int, help="Infill acceleration (mm/s²)")
    parser.add_argument("--accel-travel", type=int, help="Travel acceleration (mm/s²)")
    parser.add_argument("--accel-first-layer", type=int, help="First-layer acceleration (mm/s²)")
    parser.add_argument("--copies", type=int, default=1, help="Number of copies to arrange on plate (default: 1)")
    parser.add_argument("--use-ams", action="store_true", help="Enable AMS")
    parser.add_argument(
        "--ams-mapping",
        type=str,
        help="AMS tray mapping: labels (A1-D4) or zero-or-positive indexes (0-15), e.g., 'A1,B2' or '0,5'",
    )
    parser.add_argument("--timelapse", action="store_true", help="Enable timelapse")
    parser.add_argument("--skip-bed-leveling", action="store_true", help="Skip bed leveling")
    parser.add_argument("--skip-flow-cali", action="store_true", help="Skip flow calibration")
    parser.add_argument("--threads", type=int, help="Limit OrcaSlicer CPU threads")
    _add_slice_override_args(parser)
    _add_orient_args(parser)


def first_run_text() -> str:
    """The short guide bare ``plate`` prints when it cannot open the wizard.

    Written for a Bambu owner who has never used a CLI: the four steps from a
    fresh install to a first print, in order, with the two things that trip
    people up said out loud (OrcaSlicer is a second slicer, not Bambu Studio;
    the LAN access code is not the account password and it rotates).
    Deliberately not the argparse dump — that is one ``plate --help`` away.
    """
    # Local import: config probes the filesystem for defaults at import time,
    # and parser construction should stay side-effect free.
    from bambu_cli.config import orca_install_lines

    install = "".join(f"       {line}\n" for line in orca_install_lines())
    return (
        "plate — print to a Bambu Lab printer from your terminal, no cloud account.\n"
        "\n"
        "First time? Four steps, in order:\n"
        "\n"
        "  1. Install OrcaSlicer. plate uses it to slice. It is a separate slicer app,\n"
        "     not Bambu Studio:\n"
        f"{install}"
        "  2. On the printer's touchscreen turn on LAN mode, then note the IP address,\n"
        "     serial number, and LAN access code shown there. That code is not your\n"
        "     Bambu account password, and it changes whenever LAN mode is toggled or\n"
        "     the printer is factory-reset.\n"
        "  3. Run:  plate setup\n"
        "  4. Run:  plate go      (paste a model link; in a terminal, plain `plate` does the same)\n"
        "\n"
        "Every command:       plate --help\n"
        "No printer yet:      plate --sim status      (a fake printer, no hardware needed)\n"
        "Scripts and agents:  plate job <url> --json  (add --confirm only to start the print)\n"
    )


def _build_global_parser(*, include_json: bool = True) -> argparse.ArgumentParser:
    global_parser = argparse.ArgumentParser(add_help=False)
    global_parser.add_argument(
        "-v", "--verbose", action="store_true", default=argparse.SUPPRESS, help="Enable debug logging"
    )
    global_parser.add_argument(
        "--sim",
        action="store_true",
        default=argparse.SUPPRESS,
        help=(
            "Use a fake printer with canned responses: no hardware and no printer config needed. "
            "It is not a protocol test of MQTT/FTPS"
        ),
    )
    if include_json:
        global_parser.add_argument(
            "--json",
            action="store_true",
            default=argparse.SUPPRESS,
            help="Emit JSON for commands that support it; may appear before the subcommand",
        )
    global_parser.add_argument(
        "--network-timeout",
        type=positive_seconds,
        default=argparse.SUPPRESS,
        help="Timeout in seconds for general network communication",
    )
    global_parser.add_argument(
        "--slicer-timeout",
        type=positive_seconds,
        default=argparse.SUPPRESS,
        help="Timeout in seconds for the slicing process",
    )
    global_parser.add_argument(
        "--command-timeout",
        type=positive_seconds,
        default=argparse.SUPPRESS,
        help="Timeout in seconds for printer commands",
    )
    global_parser.add_argument(
        "--upload-timeout", type=positive_seconds, default=argparse.SUPPRESS, help="Timeout in seconds for file uploads"
    )
    global_parser.add_argument(
        "--printer",
        metavar="NAME",
        default=argparse.SUPPRESS,
        help="Target printer profile name from config.json (falls back to PLATE_PRINTER env var); may appear before or after the subcommand",
    )
    global_parser.add_argument(
        "--allow-private-ips",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Allow fetching URLs that resolve to private or local network IP addresses",
    )
    return global_parser


def get_global_parser():
    return _build_global_parser(include_json=True)


class _CommandSpec(NamedTuple):
    help: str
    configure: Callable[[argparse.ArgumentParser], None]
    overrides_json: bool = False


def _configure_noop(_parser: argparse.ArgumentParser) -> None:
    pass


def _configure_status(p_status: argparse.ArgumentParser) -> None:
    p_status.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable status summary with raw printer data under \x27printer\x27",
    )
    p_status.add_argument(
        "--wait", "--monitor", action="store_true", dest="monitor", help="Monitor print status until completion"
    )


def _configure_light(p_light: argparse.ArgumentParser) -> None:
    p_light.add_argument("action", choices=["on", "off"])
    p_light.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable light summary"
    )


def _configure_pause(p_pause: argparse.ArgumentParser) -> None:
    p_pause.add_argument("--confirm", action="store_true", help="Confirm pausing the running print")
    p_pause.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable pause summary"
    )


def _configure_resume(p_resume: argparse.ArgumentParser) -> None:
    p_resume.add_argument("--confirm", action="store_true", help="Confirm resuming the paused print")
    p_resume.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable resume summary"
    )


def _configure_stop(p_stop: argparse.ArgumentParser) -> None:
    p_stop.add_argument("--confirm", action="store_true", help="Confirm stop")


def _configure_ams_status(p_ams_status: argparse.ArgumentParser) -> None:
    p_ams_status.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable AMS summary"
    )


def _configure_ams_set(p_ams_set: argparse.ArgumentParser) -> None:
    p_ams_set.add_argument(
        "--unit",
        type=int,
        default=None,
        help="AMS unit index, 0-3 (optional; inferred from tray label or flat slot)",
    )
    p_ams_set.add_argument(
        "--slot",
        type=str,
        required=True,
        help="AMS tray label (A1-D4) or flat slot index (0-15; 0-3 with --unit)",
    )
    p_ams_set.add_argument("--type", dest="tray_type", required=True, help="Filament type, e.g. PLA or PETG")
    p_ams_set.add_argument("--color", help="Filament colour, 6 or 8 hex digits (RRGGBB or RRGGBBAA)")
    p_ams_set.add_argument(
        "--tray-info-idx",
        help=(
            "Filament profile code the firmware needs with the identity, e.g. GFA01 for Bambu PLA Matte. "
            "Without it the A1 (01.05.00.00) silently ignores the setting; find the code in Bambu Studio's "
            "filament profile (filament_id) for the spool you loaded."
        ),
    )
    p_ams_set.add_argument("--nozzle-temp-min", type=int, help="Minimum nozzle temperature for this filament")
    p_ams_set.add_argument("--nozzle-temp-max", type=int, help="Maximum nozzle temperature for this filament")
    p_ams_set.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable AMS summary"
    )


def _configure_ams_change(p_ams_change: argparse.ArgumentParser) -> None:
    p_ams_change.add_argument(
        "--unit",
        type=int,
        default=None,
        help="AMS unit index, 0-3 (optional; inferred from tray label or flat slot)",
    )
    p_ams_change.add_argument(
        "--slot",
        type=str,
        required=True,
        help="AMS tray label (A1-D4) or flat slot index (0-15; 0-3 with --unit)",
    )
    p_ams_change.add_argument("--temp", type=int, help="Nozzle target temperature to heat before feeding")
    p_ams_change.add_argument("--confirm", action="store_true", help="Confirm switching slots")
    p_ams_change.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable AMS summary"
    )


def _configure_ams_retry_load(p_ams_retry: argparse.ArgumentParser) -> None:
    p_ams_retry.add_argument("--confirm", action="store_true", help="Confirm feeding filament")
    p_ams_retry.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="Emit machine-readable AMS summary"
    )


AMS_COMMAND_SPECS: dict[str, _CommandSpec] = {
    "status": _CommandSpec(
        "Show AMS trays: filament, colour, remaining, active", _configure_ams_status, overrides_json=True
    ),
    "set": _CommandSpec(
        "Edit a slot's filament type, colour and nozzle temps", _configure_ams_set, overrides_json=True
    ),
    "change": _CommandSpec("Switch to another AMS slot (feeds filament)", _configure_ams_change, overrides_json=True),
    "retry-load": _CommandSpec(
        "After a runout pause: retry the load; the printer auto-matches a backup spool",
        _configure_ams_retry_load,
        overrides_json=True,
    ),
}


def _configure_ams_subparsers(
    p_ams: argparse.ArgumentParser,
    *,
    global_parser_no_json: argparse.ArgumentParser,
    ams_action: str | None = None,
) -> None:
    ams_sub = p_ams.add_subparsers(dest="ams_action", required=True)
    if ams_action is not None and ams_action in AMS_COMMAND_SPECS:
        spec = AMS_COMMAND_SPECS[ams_action]
        p_action = ams_sub.add_parser(ams_action, parents=[global_parser_no_json], help=spec.help)
        spec.configure(p_action)
        return
    for action_name, spec in AMS_COMMAND_SPECS.items():
        p_action = ams_sub.add_parser(action_name, parents=[global_parser_no_json], help=spec.help)
        spec.configure(p_action)


def _configure_upload(p_upload: argparse.ArgumentParser) -> None:
    p_upload.add_argument("file", help="Path to .3mf or .gcode file")
    p_upload.add_argument("--dry-run", action="store_true", help="Validate connectivity without uploading")


def _configure_print(p_print: argparse.ArgumentParser) -> None:
    p_print.add_argument("file", help="Filename on printer (e.g. model.3mf)")
    p_print.add_argument("--confirm", action="store_true", help="Confirm print start")
    p_print.add_argument("--dry-run", action="store_true", help="Validate file existence without printing")
    p_print.add_argument("--use-ams", action="store_true", help="Enable AMS")
    p_print.add_argument(
        "--ams-mapping",
        type=str,
        help="AMS tray mapping: labels (A1-D4) or zero-or-positive indexes (0-15), e.g., 'A1,B2' or '0,5'",
    )
    p_print.add_argument("--timelapse", action="store_true", help="Enable timelapse")
    p_print.add_argument("--skip-bed-leveling", action="store_true", help="Skip bed leveling")
    p_print.add_argument("--skip-flow-cali", action="store_true", help="Skip flow calibration")
    p_print.add_argument(
        "--plate",
        type=positive_int,
        help="Plate of a multi-plate 3MF to print (default: for job/send, the only sliced plate or plate 1; for print, plate 1)",
    )


def _configure_go(p_go: argparse.ArgumentParser) -> None:
    p_go.add_argument("source", nargs="?", help="Model URL or local file (skips the first prompt)")
    _add_orient_args(p_go)


def _configure_slice(p_slice: argparse.ArgumentParser) -> None:
    p_slice.add_argument("file", nargs="?", help="Path to .stl, .step, .stp, .obj, or .3mf file")
    p_slice.add_argument(
        "--quality",
        default="standard",
        help="draft/standard/high/fine or numeric layer height like 0.12, 0.16, 0.20, 0.24, 0.28 (default: standard)",
    )
    p_slice.add_argument("--filament", type=str, default="PLA Basic", help="Filament type (e.g. 'PLA Basic', 'PETG')")
    p_slice.add_argument("--infill", type=int, default=15, help="Infill density %% (default: 15)")
    p_slice.add_argument("--pattern", default="3dhoneycomb", help="Infill pattern (default: 3dhoneycomb)")
    p_slice.add_argument(
        "--nozzle-temp", type=int, default=None, help="Nozzle temp °C (default: the filament profile's own)"
    )
    p_slice.add_argument(
        "--bed-temp",
        type=int,
        default=None,
        help="Bed temp °C for every plate type (default: the filament profile's own)",
    )
    p_slice.add_argument("--supports", action="store_true", help="Enable supports")
    p_slice.add_argument("--support-type", choices=["tree", "normal"], help="Support type: tree or normal")
    p_slice.add_argument("--support-interface-density", type=float, help="Support interface density %%")
    p_slice.add_argument(
        "--support-interface-pattern",
        choices=["rectilinear", "concentric", "honeycomb"],
        help="Support interface pattern",
    )
    p_slice.add_argument("--walls", type=int, help="Number of walls/perimeters")
    p_slice.add_argument(
        "--wall-type", choices=["normal", "classic", "archaic"], help="Wall type: normal (arachne) or classic"
    )
    p_slice.add_argument("--top-layers", type=int, help="Number of top layers")
    p_slice.add_argument("--bottom-layers", type=int, help="Number of bottom layers")
    p_slice.add_argument("--accel-wall", type=int, help="Inner wall acceleration (mm/s²)")
    p_slice.add_argument("--accel-wall-outer", type=int, help="Outer wall acceleration (mm/s²)")
    p_slice.add_argument("--accel-infill", type=int, help="Infill acceleration (mm/s²)")
    p_slice.add_argument("--accel-travel", type=int, help="Travel acceleration (mm/s²)")
    p_slice.add_argument("--accel-first-layer", type=int, help="First layer acceleration (mm/s²)")
    p_slice.add_argument("--copies", type=int, default=1, help="Number of copies to arrange on plate (default: 1)")
    p_slice.add_argument("--output", help="Output directory (default: same as input)")
    p_slice.add_argument("--threads", type=int, help="Limit OrcaSlicer CPU threads")
    _add_slice_override_args(p_slice)
    _add_orient_args(p_slice)
    p_slice.add_argument(
        "--list-settings",
        dest="list_settings",
        action="store_true",
        help="List every settable OrcaSlicer process/filament setting and exit (pair with --json for agents).",
    )


def _configure_orient(p_orient: argparse.ArgumentParser) -> None:
    p_orient.add_argument("file", help="Path to .stl, .obj, .step/.stp, or unsliced .3mf file")
    _add_orient_args(p_orient)


def _configure_preview(p_preview: argparse.ArgumentParser) -> None:
    p_preview.add_argument("file", help="Path to .stl, .obj, .step/.stp, or unsliced .3mf file")
    p_preview.add_argument("--output", help="PNG file or directory (default: <model>_preview.png beside the model)")
    _add_orient_args(p_preview)


def _configure_gcode(p_gc: argparse.ArgumentParser) -> None:
    p_gc.add_argument("code", help="G-code command (e.g. 'M104 S220')")
    p_gc.add_argument("--confirm", action="store_true", help="Confirm sending raw G-code to the printer")


def _configure_download(p_dl: argparse.ArgumentParser) -> None:
    p_dl.add_argument("url", help="Printables page, simple HTML page, direct model/print URL, or ZIP URL")
    p_dl.add_argument("--name", help="Save as filename (default: from URL)")
    p_dl.add_argument(
        "--file",
        metavar="FILE_OR_INDEX",
        default=None,
        help="Select a specific file by name, archive path, or 1-based index from a Printables page or ZIP archive",
    )
    p_dl.add_argument(
        "--list-files",
        action="store_true",
        help="List supported model/print files in a Printables page or ZIP archive and exit without saving",
    )
    p_dl.add_argument("--output", help="Output directory (default: system temp dir)")
    p_dl.add_argument(
        "--max-download-mb",
        type=int,
        default=DEFAULT_MAX_DOWNLOAD_MB,
        help=f"Maximum download and ZIP extraction size in MB (default: {DEFAULT_MAX_DOWNLOAD_MB})",
    )


def _configure_delete(p_del: argparse.ArgumentParser) -> None:
    p_del.add_argument("file", help="Filename on printer to delete")
    p_del.add_argument("--confirm", action="store_true", help="Confirm deletion")


def _configure_snapshot(p_snap: argparse.ArgumentParser) -> None:
    p_snap.add_argument(
        "--output",
        help="Output file path; replaces an existing file (default: printer_snapshot.jpg, or a timestamped name if it exists)",
    )
    p_snap.add_argument(
        "--unique",
        action="store_true",
        help=(
            "Use a unique timestamped filename so repeated captures never overwrite/confuse. "
            "Without --output: saves as printer_snapshot_<UTC>Z.jpg. "
            "With --output: inserts the timestamp before the file extension."
        ),
    )
    p_snap.add_argument(
        "--allow-camera-streamer",
        action="store_true",
        dest="allow_camera_streamer",
        help=(
            "Allow the unpinned Docker/RTSP camera streamer when the direct grab fails. "
            "Required for printers whose camera streams RTSP (X1, P2S, H2, X2D). Also settable as camera_allow_streamer in config.json. "
            "Ignored when camera_direct_only is set."
        ),
    )


def _configure_doctor(p_doc: argparse.ArgumentParser) -> None:
    p_doc.add_argument(
        "--output", help="Write the printer capabilities to this JSON file (default: no file is written)"
    )


def _configure_preflight(p_preflight: argparse.ArgumentParser) -> None:
    p_preflight.add_argument("--strict", action="store_true", help="Treat warnings as failures")


def _configure_config(p_config: argparse.ArgumentParser) -> None:
    p_config.add_argument(
        "action",
        choices=["show", "validate", "list", "use", "remove"],
        help=(
            "show: print config path and redacted contents; validate: run config checks; "
            "list: list configured printer profiles; use: set default printer profile; "
            "remove: remove a printer profile"
        ),
    )
    p_config.add_argument(
        "name",
        nargs="?",
        help="Printer profile name (required for 'use' and 'remove')",
    )
    p_config.add_argument("--strict", action="store_true", help="validate: treat warnings as failures")
    p_config.add_argument("--confirm", action="store_true", help="remove: confirm removing the printer profile")


def _configure_setup(p_setup: argparse.ArgumentParser) -> None:
    p_setup.add_argument("--printer-ip", help="Printer IP address or hostname for non-interactive setup")
    p_setup.add_argument("--serial", help="Printer serial number for non-interactive setup")
    p_setup.add_argument(
        "--access-code", help="Printer access code value (prefer --access-code-env to avoid shell history)"
    )
    p_setup.add_argument("--access-code-env", help="Environment variable containing the printer access code")
    p_setup.add_argument(
        "--access-code-file",
        help="Existing access-code file, or destination when paired with --access-code/--access-code-env",
    )
    p_setup.add_argument("--model", help=f"Printer model: {supported_models_text()}")
    p_setup.add_argument("--nozzle", help="Nozzle size: 0.2, 0.4, 0.6, 0.8")
    p_setup.add_argument("--orca-slicer", help="Path to OrcaSlicer executable")
    p_setup.add_argument("--profiles-dir", help="Path to OrcaSlicer BBL profiles directory")
    p_setup.add_argument("--cert-fingerprint", help="SHA-256 fingerprint to pin the printer TLS certificate")
    p_setup.add_argument("--insecure-tls", action="store_true", help="Disable TLS verification entirely (last resort)")
    p_setup.add_argument(
        "--scan-timeout", type=positive_seconds, help="Custom duration for local printer network scanning"
    )
    p_setup.add_argument(
        "--manual",
        action="store_true",
        help="Skip mDNS printer discovery and enter connection details manually in interactive setup",
    )
    p_setup.add_argument(
        "--migrate-access-code",
        action="store_true",
        help="Move inline access_code into access_code_file and update config.json",
    )
    p_setup.add_argument(
        "--force",
        action="store_true",
        help="Overwrite an existing access_code_file whose contents differ (default: refuse)",
    )


COMMAND_SPECS: dict[str, _CommandSpec] = {
    "status": _CommandSpec("Get printer status", _configure_status, overrides_json=True),
    "light": _CommandSpec("Control chamber light", _configure_light, overrides_json=True),
    "pause": _CommandSpec("Pause current print", _configure_pause, overrides_json=True),
    "resume": _CommandSpec("Resume paused print", _configure_resume, overrides_json=True),
    "stop": _CommandSpec("Stop current print", _configure_stop),
    "ams": _CommandSpec("AMS control: status, filament settings, slot switch", _configure_noop),
    "upload": _CommandSpec("Upload file to printer", _configure_upload),
    "files": _CommandSpec("List files on printer", _configure_noop),
    "print": _CommandSpec("Start printing a file on printer", _configure_print),
    "job": _CommandSpec(
        "One-shot URL/local file workflow: download, slice, upload, optionally print", _add_job_arguments
    ),
    "send": _CommandSpec("Alias for job, with agent-friendly URL/local file workflow", _add_job_arguments),
    "tui": _CommandSpec("Live full-screen view of the printer (needs the 'tui' extra)", _configure_noop),
    "go": _CommandSpec(
        "Guided print: paste a model URL or file, answer a few questions, print. "
        "OrcaSlicer still does the slicing; you just never learn its flags",
        _configure_go,
    ),
    "slice": _CommandSpec("Slice a model file into .3mf", _configure_slice),
    "orient": _CommandSpec(
        "Rank the faces a model can lie on and show the pose the flags pick (no slicing)", _configure_orient
    ),
    "preview": _CommandSpec("Draw the model's pose and its ranked faces into a PNG (no slicing)", _configure_preview),
    "gcode": _CommandSpec("Send raw G-code to printer", _configure_gcode),
    "download": _CommandSpec("Download model/print file from URL", _configure_download),
    "delete": _CommandSpec("Delete a file from printer", _configure_delete),
    "snapshot": _CommandSpec("Capture camera snapshot", _configure_snapshot),
    "doctor": _CommandSpec("Run health check and discover printer capabilities", _configure_doctor),
    "preflight": _CommandSpec("Check local install/config readiness without contacting printer", _configure_preflight),
    "config": _CommandSpec(
        "Show, validate, list, switch, or remove printer profiles in config.json", _configure_config
    ),
    "setup": _CommandSpec("Guided or non-interactive setup to discover printer and create config", _configure_setup),
}


def _build_root_parser(global_parser: argparse.ArgumentParser) -> JsonArgumentParser:
    parser = JsonArgumentParser(
        description="Bambu Lab local printer control",
        epilog="Tip: 'plate go' walks you through printing from a URL.",
        parents=[global_parser],
    )
    parser.add_argument("--version", action="store_true", help="Print version and exit")
    return parser


def _register_command(
    sub: argparse._SubParsersAction,
    cmd: str,
    *,
    global_parser: argparse.ArgumentParser,
    global_parser_no_json: argparse.ArgumentParser | None = None,
    ams_action: str | None = None,
) -> argparse.ArgumentParser:
    spec = COMMAND_SPECS[cmd]
    if spec.overrides_json:
        parent = (
            global_parser_no_json if global_parser_no_json is not None else _build_global_parser(include_json=False)
        )
    else:
        parent = global_parser
    subparser = sub.add_parser(cmd, parents=[parent], help=spec.help)
    if cmd == "ams":
        ams_parent = (
            global_parser_no_json if global_parser_no_json is not None else _build_global_parser(include_json=False)
        )
        _configure_ams_subparsers(subparser, global_parser_no_json=ams_parent, ams_action=ams_action)
    else:
        spec.configure(subparser)
    return subparser


def build_parser():
    global_parser = get_global_parser()
    global_parser_no_json = _build_global_parser(include_json=False)
    parser = _build_root_parser(global_parser)
    sub = parser.add_subparsers(dest="cmd", parser_class=JsonArgumentParser)
    for cmd in COMMAND_SPECS:
        _register_command(
            sub,
            cmd,
            global_parser=global_parser,
            global_parser_no_json=global_parser_no_json,
        )
    return parser


def build_parser_for_command(
    cmd: str | None,
    ams_action: str | None = None,
    *,
    _global_parser: argparse.ArgumentParser | None = None,
) -> JsonArgumentParser:
    """Build the root parser plus at most one requested subcommand parser."""
    global_parser = _global_parser if _global_parser is not None else get_global_parser()
    parser = _build_root_parser(global_parser)
    if cmd is None:
        parser.set_defaults(cmd=None)
        return parser
    if cmd not in COMMAND_SPECS:
        raise ValueError(f"Unknown subcommand: {cmd!r}")
    sub = parser.add_subparsers(dest="cmd", parser_class=JsonArgumentParser)
    _register_command(
        sub,
        cmd,
        global_parser=global_parser,
        ams_action=ams_action,
    )
    return parser


def _prescan_command(
    argv: Sequence[str],
    global_parser: argparse.ArgumentParser,
    *,
    include_version: bool = False,
) -> tuple[list[str], list[str]] | None:
    """Non-exiting pre-scan for leading global flags and the remaining tokens."""
    scanner = _SilentArgumentParser(add_help=False, allow_abbrev=False, parents=[global_parser])
    if include_version:
        scanner.add_argument("--version", action="store_true")
    scanner.add_argument("rest", nargs=argparse.REMAINDER)
    try:
        ns, unknown = scanner.parse_known_args(list(argv))
    except _SilentParseError:
        return None
    return list(ns.rest), list(unknown)


def parse_cli_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments lazily by building only the requested subparser.

    Falls back to ``build_parser()`` when top-level help is requested, when
    pre-scanning fails, or when an unknown subcommand or root flag appears.
    """
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    global_parser = get_global_parser()
    scan = _prescan_command(raw_argv, global_parser, include_version=True)
    if scan is None:
        return build_parser().parse_args(raw_argv)
    rest, unknown = scan
    if unknown:
        return build_parser().parse_args(raw_argv)
    if not rest:
        return build_parser_for_command(None, _global_parser=global_parser).parse_args(raw_argv)
    cmd = rest[0]
    if cmd not in COMMAND_SPECS:
        return build_parser().parse_args(raw_argv)
    ams_action: str | None = None
    if cmd == "ams":
        ams_scan = _prescan_command(rest[1:], global_parser, include_version=False)
        if ams_scan is not None:
            ams_rest, ams_unknown = ams_scan
            if not ams_unknown and ams_rest and ams_rest[0] in AMS_COMMAND_SPECS:
                ams_action = ams_rest[0]
    return build_parser_for_command(cmd, ams_action=ams_action, _global_parser=global_parser).parse_args(raw_argv)
