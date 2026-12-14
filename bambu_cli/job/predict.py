"""Dry-run prediction helpers for job remote names and slice args."""

from __future__ import annotations

import argparse
from urllib.parse import urlparse

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.constants import (
    ARCHIVE_DOWNLOAD_EXTENSIONS,
    DOWNLOADABLE_EXTENSIONS,
    PRINT_READY_EXTENSIONS,
    SLICEABLE_EXTENSIONS,
)
from bambu_cli.download import (
    _download_source_extension,
    _download_target_filename,
    _file_extension,
    _portable_basename,
    _sanitize_download_filename,
)
from bambu_cli.printables import is_printables_url
from bambu_cli.printer_models import get_model
from bambu_cli.slicer import _sliced_output_path


def dual_nozzle_refusal(printer_model) -> str | None:
    """Why platecli will not start a print on ``printer_model``, or ``None``.

    The one definition behind every refusal: ``plate print`` and the job
    pipeline (its real run and its ``--dry-run`` prediction) all ask here, so a
    dry run reports exactly what the real run will do. A model that is not in
    the table is not refused here; an unknown model is the slicer's to refuse.
    """
    model = get_model(printer_model)
    if model is None or not model.dual_nozzle:
        return None
    return (
        f"platecli can't start prints on the {model.short_name} yet: dual-nozzle printers need a per-nozzle "
        "AMS mapping that platecli does not build. Upload with plate upload <file> and start the print "
        "on the printer's screen."
    )


def job_would_print(args) -> bool:
    """Whether this job asks to start a print: ``--confirm`` without ``--upload-only``."""
    return bool(_namespace_get(args, "confirm", False)) and not bool(_namespace_get(args, "upload_only", False))


def _ext_would_slice(ext):
    """The one slicing predicate shared by the dry-run predictor and the real run.

    Given the extension of the file that will actually be handed to the
    upload/print pipeline — the downloaded file, the selected ZIP member, or the
    local file — return whether job/send will slice it. The ``--dry-run``
    prediction and the real run both route through this, so ``would_slice`` in a
    dry-run payload cannot disagree with what the real run does. ``ext`` must be a
    single-suffix, lowercased extension from ``_file_extension`` so that, e.g.,
    ``foo.gcode.3mf`` is treated as print-ready ``.3mf`` on both sides.
    """
    return ext in SLICEABLE_EXTENSIONS


def _path_would_slice(path, ext):
    """``_ext_would_slice`` for a file on disk: an unsliced 3MF project is sliced too.

    A 3MF with no ``Metadata/plate_<n>.gcode`` is a model, not a printable, so
    job slices it like an STL instead of failing at plate selection. A 3MF that
    is not a readable package stays on the printer-ready path, whose plate check
    reports it.
    """
    if _ext_would_slice(ext):
        return True
    if ext != ".3mf":
        return False
    from bambu_cli.mesh import is_unsliced_3mf

    return is_unsliced_3mf(path)


def _predicted_download_slice_extension(url, args):
    """Predict the extension a URL download hands to the slicer, matching the doer.

    The real run decides ``would_slice`` from the *downloaded* file's extension
    (orchestrate.py). Offline we cannot resolve Printables pages, redirects, or
    Content-Disposition, so we reuse the downloader's own inference,
    ``_download_source_extension``: it takes an extension from the URL path when
    one is present and otherwise falls back to ``.stl`` — exactly what the real
    download lands for a model source with no determinable extension (Printables
    model pages, ``?id=`` links). Predicting that same ``.stl`` fallback is what
    makes ``would_slice`` agree with the real run instead of defaulting to False.

    ``--name`` is deliberately ignored here: the real download overrides the
    ``--name`` extension with the URL/resolved-name extension
    (``_download_filename_with_extension``), so honoring it in the predictor would
    reintroduce a divergence. Archive (``.zip``) URLs keep their real extension so
    callers can report ``would_extract`` instead.
    """
    return _download_source_extension(url)


def _slice_args_for_job(filepath, args, output_dir):
    """Build a slice command namespace from job-level arguments."""
    return argparse.Namespace(
        file=filepath,
        quality=getattr(args, "quality", "standard"),
        filament=getattr(args, "filament", "PLA Basic"),
        infill=getattr(args, "infill", 15),
        pattern=getattr(args, "pattern", "3dhoneycomb"),
        nozzle_temp=getattr(args, "nozzle_temp", None),
        bed_temp=getattr(args, "bed_temp", None),
        supports=getattr(args, "supports", False),
        support_type=getattr(args, "support_type", None),
        support_interface_density=getattr(args, "support_interface_density", None),
        support_interface_pattern=getattr(args, "support_interface_pattern", None),
        walls=getattr(args, "walls", None),
        wall_type=getattr(args, "wall_type", None),
        top_layers=getattr(args, "top_layers", None),
        bottom_layers=getattr(args, "bottom_layers", None),
        accel_wall=getattr(args, "accel_wall", None),
        accel_wall_outer=getattr(args, "accel_wall_outer", None),
        accel_infill=getattr(args, "accel_infill", None),
        accel_travel=getattr(args, "accel_travel", None),
        accel_first_layer=getattr(args, "accel_first_layer", None),
        copies=getattr(args, "copies", 1),
        output=output_dir,
        threads=getattr(args, "threads", None),
        layer_height=getattr(args, "layer_height", None),
        first_layer_height=getattr(args, "first_layer_height", None),
        brim=getattr(args, "brim", None),
        speed=getattr(args, "speed", None),
        seam_position=getattr(args, "seam_position", None),
        ironing=getattr(args, "ironing", None),
        support_threshold=getattr(args, "support_threshold", None),
        fan_speed=getattr(args, "fan_speed", None),
        flow_ratio=getattr(args, "flow_ratio", None),
        set_process=getattr(args, "set_process", None),
        set_filament=getattr(args, "set_filament", None),
        settings_json=getattr(args, "settings_json", None),
        orient=getattr(args, "orient", None),
        face=getattr(args, "face", None),
        rotate=getattr(args, "rotate", None),
        # Draw the pose in the terminal for a person; a --json run, or a
        # front-end that shows it itself (the TUI), turns it off.
        orient_preview=getattr(args, "orient_preview", not getattr(args, "json", False)),
        _resolved_paths=True,
    )


def _predicted_sliced_remote_name(filepath, copies=1):
    """Return the remote filename Orca output will have after job/send slicing."""

    return _portable_basename(_sliced_output_path(filepath, ".", copies=copies))


def _predicted_url_download_extension(url, args):
    """Infer a direct URL dry-run extension from URL path or explicit --name."""
    source_ext = _file_extension(urlparse(url).path)
    if source_ext in DOWNLOADABLE_EXTENSIONS + ARCHIVE_DOWNLOAD_EXTENSIONS:
        return source_ext
    if _namespace_get(args, "name"):
        return _file_extension(_sanitize_download_filename(_namespace_get(args, "name")))
    return None


def _predicted_url_remote_name(url, args):
    """Best-effort remote filename prediction for side-effect-free URL dry-runs.

    This intentionally only uses the URL path and explicit --name value. It does
    not resolve Printables pages, HTML pages, redirects, or ZIP members because
    doing so would require network I/O or archive extraction.
    """
    if is_printables_url(url):
        return None
    predicted_ext = _predicted_url_download_extension(url, args)
    if predicted_ext in ARCHIVE_DOWNLOAD_EXTENSIONS:
        return None
    if predicted_ext not in DOWNLOADABLE_EXTENSIONS:
        return None
    filename = _download_target_filename(args, url)
    actual_ext = _file_extension(filename)
    if actual_ext in SLICEABLE_EXTENSIONS:
        return _predicted_sliced_remote_name(filename, getattr(args, "copies", 1))
    if actual_ext in PRINT_READY_EXTENSIONS:
        return filename
    return None
