"""Print payload generation and AMS/print-option parsing."""

from __future__ import annotations

import json
import secrets
from collections.abc import Sequence
from urllib.parse import quote

from bambu_cli.argutils import build_next_command, format_plate_command
from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import PRINTER_MODEL_DIR
from bambu_cli.printer_models import PrinterModel


def _print_next_command(args, basename, plate=None, *, include_json=True, ctx=None):
    """The ``print`` command that finishes a job; ``plate`` overrides ``args.plate``."""
    command = ["print", basename, "--confirm"]
    if include_json:
        command.append("--json")
    if _namespace_get(args, "use_ams", False):
        command.append("--use-ams")
    ams_mapping = _namespace_get(args, "ams_mapping")
    if ams_mapping:
        command.extend(["--ams-mapping", str(ams_mapping)])
    if _namespace_get(args, "timelapse", False):
        command.append("--timelapse")
    if _namespace_get(args, "skip_bed_leveling", False):
        command.append("--skip-bed-leveling")
    if _namespace_get(args, "skip_flow_cali", False):
        command.append("--skip-flow-cali")
    plate = plate or _namespace_get(args, "plate")
    if plate and plate != 1:  # plate 1 is print's default; do not add noise
        command.extend(["--plate", str(plate)])
    return build_next_command(command, args=args, ctx=ctx)


def _format_plate_command(tokens: Sequence[str], *, include_json: bool = True) -> str:
    """Format subcommand tokens as a shell-quoted ``plate`` command string."""
    return format_plate_command(tokens, include_json=include_json)


def generate_print_payload(
    basename,
    use_ams=False,
    ams_mapping=None,
    timelapse=False,
    bed_leveling=True,
    flow_cali=True,
    plate=1,
    *,
    model: PrinterModel | None = None,
    url=None,
):
    """Generate the JSON payload for the print command.

    ``plate`` picks ``Metadata/plate_<n>.gcode`` inside the 3MF. It was always
    plate 1, which the printer rejects when only another plate is sliced.

    ``model`` is the configured printer's row in ``printer_models``. Models
    with ``sdcard_url`` (X1/P1/A1 per the table) keep the payload the P1
    printers were tested with. Newer printers refuse ``file:///sdcard/...``
    and want ``ftp:///...``; they also decide bed leveling and flow calibration
    from ``auto_bed_leveling`` / ``extrude_cali_flag`` and calibrate anyway
    when those are missing, so those are sent as integers, with vibration
    calibration off.

    The url normally follows the printer model. An explicit ``url`` overrides
    it — that is how the storage-layout detection (``printer.print_url``)
    corrects the table for firmware reality: the A1 keeps its files in the FTP
    root and takes the url path literally (no ``%20`` decoding), so its url is
    ``ftp:///<raw name>`` — verified live; see ``BambuPrinter.print_url``.
    """
    encoded_basename = quote(basename, safe="")
    newer_firmware = model is not None and not model.sdcard_url
    if url is None:
        url = (
            f"ftp://{PRINTER_MODEL_DIR}{encoded_basename}"
            if newer_firmware
            else (f"file:///sdcard{PRINTER_MODEL_DIR}{encoded_basename}")
        )
    print_cmd = {
        # Random, not a counter: the printer answers on a topic every LAN client
        # reads, and this id is how our start's answer is told from another's.
        "sequence_id": str(100_000_000 + secrets.randbelow(900_000_000)),
        "command": "project_file",
        "param": f"Metadata/plate_{int(plate)}.gcode",
        "subtask_name": basename,
        "url": url,
        "bed_type": "auto",
        "timelapse": timelapse,
        "bed_leveling": bed_leveling,
        "flow_cali": flow_cali,
        "vibration_cali": not newer_firmware,
        "layer_inspect": False,
        "use_ams": use_ams,
        "profile_id": "0",
        "project_id": "0",
        "subtask_id": "0",
        "task_id": "0",
    }
    if newer_firmware:
        print_cmd["auto_bed_leveling"] = 1 if bed_leveling else 0
        print_cmd["extrude_cali_flag"] = 1 if flow_cali else 0

    if use_ams and ams_mapping is not None:
        print_cmd["ams_mapping"] = ams_mapping

    payload = json.dumps({"print": print_cmd})
    return payload


def _parse_print_options(args):
    """Validate print-only options and return the parsed AMS mapping."""
    from bambu_cli.ams import TrayAddressError, parse_tray_address
    from bambu_cli.constants import MAX_AMS_SLOT_INDEX

    raw_mapping = getattr(args, "ams_mapping", None)
    use_ams = getattr(args, "use_ams", False)
    if use_ams and not raw_mapping:
        # Do not silently omit ams_mapping and let firmware pick a default tray.
        return (
            None,
            "--use-ams requires --ams-mapping (comma-separated tray labels like 'A1,B2' or slot indexes like '0,5')",
        )
    if not raw_mapping:
        return None, None
    if not use_ams:
        return None, "--ams-mapping requires --use-ams"
    parts = [x.strip() for x in str(raw_mapping).strip("[]").split(",")]
    mapping: list[int] = []
    for part in parts:
        try:
            _, _, absolute_index = parse_tray_address(part)
        except TrayAddressError as exc:
            if exc.kind == "ht":
                return (
                    None,
                    "AMS HT trays (128-135) and labels (HT-A-HT-H) can't be used in --ams-mapping yet: "
                    "platecli does not know how a print command numbers them. Start this print from the "
                    "printer's screen or Bambu Studio, or load the filament in an AMS slot (A1-D4 / 0-15) "
                    "or the external spool.",
                )
            if exc.kind == "negative":
                return (
                    None,
                    "Invalid AMS mapping format. Slot indexes must be zero or positive integers "
                    f"(0-{MAX_AMS_SLOT_INDEX}) or tray labels (A1-D4), e.g., 'A1,B2' or '0,5'",
                )
            if exc.kind == "range":
                return (
                    None,
                    f"Invalid AMS mapping: slot indexes must be between 0 and {MAX_AMS_SLOT_INDEX} "
                    f"(4 slots per AMS unit, up to 4 units; got {part!r})",
                )
            return (
                None,
                "Invalid AMS mapping format. Use comma-separated tray labels (A1-D4) or "
                f"integers (0-{MAX_AMS_SLOT_INDEX}), e.g., 'A1,B2' or '0,5'",
            )
        mapping.append(absolute_index)
    return mapping, None
