"""Shared immutable constants for platecli.

Single source of truth for exit codes, file-type tables, safety limits, and
default timeouts. Mutable runtime state (printer address, simulation flag,
loaded config) lives on ``RuntimeContext`` (see ``bambu_cli.context``).

``VERSION`` is resolved from package metadata when installed, otherwise from
the repo ``pyproject.toml`` (canonical release version). Edit version only in
``pyproject.toml``.
"""

from __future__ import annotations

import re
from pathlib import Path

from bambu_cli.printer_models import PRINTER_MODELS


def _version_from_pyproject() -> str | None:
    """Read project.version from the source-tree pyproject.toml, if present."""
    root = Path(__file__).resolve().parents[1]
    path = root / "pyproject.toml"
    if not path.is_file():
        return None
    match = re.search(r'^version\s*=\s*"([^"]+)"', path.read_text(encoding="utf-8"), re.MULTILINE)
    return match.group(1) if match else None


def _resolve_version() -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:
        from importlib_metadata import PackageNotFoundError, version  # type: ignore

    try:
        return version("platecli")
    except PackageNotFoundError:
        pass
    return _version_from_pyproject() or "0.0.0+dev"


def __getattr__(name: str) -> str:
    """Lazily resolve and cache ``VERSION`` on first access (PEP 562).

    ``_resolve_version`` costs a real importlib.metadata lookup (or a
    pyproject.toml read/regex fallback), which is unnecessary work for the
    vast majority of invocations that never touch ``VERSION`` (only the
    ``--version`` CLI path does). Resolving lazily via module ``__getattr__``
    avoids paying that cost at import time; caching the result in
    ``globals()`` means subsequent accesses are plain attribute hits and
    never re-enter this function.
    """
    if name == "VERSION":
        value = _resolve_version()
        globals()["VERSION"] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# Exit codes
EXIT_SUCCESS = 0
EXIT_CONFIG_ERROR = 1
EXIT_NETWORK_ERROR = 2
EXIT_FILE_ERROR = 3
EXIT_PRINTER_ERROR = 4
EXIT_COMMAND_ERROR = 5
EXIT_TIMEOUT = 6

# Default timeouts (seconds); override per-run via CLI flags or config keys.
DEFAULT_NETWORK_TIMEOUT = 15.0
DOWNLOAD_TIMEOUT = 60.0
SLICER_TIMEOUT = 120.0
COMMAND_TIMEOUT = 5.0
# Ceiling for user-supplied timeouts: larger values overflow socket/lock calls (Windows caps them far lower).
MAX_TIMEOUT_SECONDS = 86400
PRINT_ACK_TIMEOUT = 10.0
UPLOAD_TIMEOUT = 300.0

# Download safety limits
DEFAULT_MAX_DOWNLOAD_MB = 2048
# A download must average at least this speed, or it is stopped. The overall
# time allowed is DOWNLOAD_TIMEOUT plus the size limit divided by this rate, so
# a server that sends one byte at a time cannot hold a download open for ever.
DOWNLOAD_MIN_RATE_BYTES_PER_S = 128 * 1024

# How slice, job, send, plate go and the TUI lay a model on the plate when no
# --orient/--face/--rotate is given. "auto" lays it on its best-ranked face and
# always shows the pose before printing; "keep" slices it as exported. This one
# name flips every front-end (docs/manual.md, "Orientation", says it in a line).
DEFAULT_ORIENT_MODE = "auto"
MAX_DOWNLOAD_FILENAME_LENGTH = 160
DNS_CACHE_TTL = 300
SLICE_INFO_MAX_READ_BYTES = 65536  # 64 KB limit for .3mf slice_info.config
# Decompressed byte ceilings for ZIP/3MF inspection (guards against decompression bombs).
MAX_GCODE_MEMBER_BYTES = 256 * 1024 * 1024  # 256 MiB per .gcode member
MAX_GCODE_ARCHIVE_BYTES = 512 * 1024 * 1024  # 512 MiB total .gcode per archive
MAX_3MF_ARCHIVE_BYTES = 1024 * 1024 * 1024  # 1 GiB cumulative decompressed 3MF budget

# Bambu printer firmware error codes
BAMBU_ERROR_FILE_NOT_FOUND = 83935248  # 0x0500C010
BAMBU_ERROR_FILE_NOT_FOUND_HEX = "0x0500C010"

#: Where the printer keeps uploaded print files, as an FTPS path. The upload
#: builds its remote path from this and the print-start URL points at the same
#: directory, so the two cannot disagree.
PRINTER_MODEL_DIR = "/model/"

# Physical safety bounds for slice / print options (Bambu-class FDM printers).
# Nozzle: ambient through high-temp engineering filaments (~300 °C); reject absurd values.
# Bed: Bambu heated beds top out near 120 °C; allow headroom to 150.
# AMS: 4 slots per unit; up to 4 units on an AMS hub → indexes 0..15.
MIN_NOZZLE_TEMP_C = 0
MAX_NOZZLE_TEMP_C = 350
MIN_BED_TEMP_C = 0
MAX_BED_TEMP_C = 150
# Chamber: the highest any Bambu printer heats its chamber to (H2 series and X2D 65 °C,
# X1E 60 °C, per Bambuddy's model table). The firmware clamps printers with lower
# ceilings, as with the global nozzle/bed ceilings above.
MIN_CHAMBER_TEMP_C = 0
MAX_CHAMBER_TEMP_C = 65
MAX_AMS_SLOT_INDEX = 15

# File-type tables
BED_PLATE_TYPES = ["cool_plate_temp", "hot_plate_temp", "textured_plate_temp", "eng_plate_temp"]

# Printer-side FTPS storage layouts. The X1/P1 family keeps uploaded files in
# "/model/" (and project_file references file:///sdcard/model/<name>); the A1
# generation has no "/model/" directory at all — files live in the FTP root and
# project_file references ftp:///<name> (verified live on an A1, firmware
# 01.05.00.00). Which layout applies is detected at runtime (see
# BambuPrinter.storage_layout), not chosen by printer model, so unknown models
# and future firmware changes keep working.
FTP_MODEL_DIR = "/model/"
FTP_ROOT_DIR = "/"
MODEL_URL_SCHEME = "file:///sdcard/model/"
ROOT_URL_SCHEME = "ftp:///"
SLICEABLE_EXTENSIONS = (".stl", ".step", ".stp", ".obj")
PRINT_READY_EXTENSIONS = (".3mf", ".gcode")
DOWNLOADABLE_EXTENSIONS = SLICEABLE_EXTENSIONS + PRINT_READY_EXTENSIONS
ARCHIVE_DOWNLOAD_EXTENSIONS = (".zip",)
DOWNLOAD_LINK_EXTENSION_PRIORITY = {
    ".stl": 0,
    ".step": 1,
    ".stp": 1,
    ".obj": 2,
    ".3mf": 3,
    ".gcode": 4,
    ".zip": 5,
}
KNOWN_UNSUPPORTED_DOWNLOAD_EXTENSIONS = {
    ".rar",
    ".7z",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".pdf",
    ".txt",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
}
KNOWN_UNSUPPORTED_CONTENT_TYPES = {
    "application/json",
    "application/pdf",
    "application/x-7z-compressed",
    "application/x-bzip2",
    "application/x-gzip",
    "application/x-rar-compressed",
    "application/x-tar",
    "text/csv",
    "text/plain",
    "text/xml",
}
WINDOWS_RESERVED_FILENAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}

# Command routing sets
PRINTER_CONFIG_COMMANDS = {
    "status",
    "light",
    "pause",
    "resume",
    "stop",
    "ams",
    "upload",
    "files",
    "print",
    "job",
    "send",
    "delete",
    "snapshot",
    "gcode",
    "doctor",
}
LOCAL_COMMANDS = {"slice", "orient", "preview", "download", "preflight", "setup", "config", "go", "tui"}
PRINTER_NETWORK_COMMANDS = PRINTER_CONFIG_COMMANDS - LOCAL_COMMANDS

# Printer models whose camera is captured with the direct port-6000 TLS grab
# rather than the BambuP1Streamer RTSP container (the RTSP-camera models fall
# back to Docker). Derived from the printer table. Lives here rather than in a
# command module so both `doctor` and `preflight` can read it without an upward
# import.
DIRECT_CAMERA_MODELS = tuple(key for key, model in PRINTER_MODELS.items() if model.direct_camera)
