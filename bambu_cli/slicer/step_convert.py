"""STEP/STP → STL conversion via gmsh."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable

from bambu_cli.logging_utils import logger
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.slicer.options import _safe_temp_prefix

GMSH_MESH_SCALE = "0.5"


def _convert_step_to_stl(
    filepath: str,
    *,
    which: Callable[[str], str | None] | None = None,
    run: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    mkdtemp: Callable[..., str] | None = None,
) -> tuple[str | None, bool]:  # pragma: no cover -- gmsh external process; platform matrix
    """Convert STEP to STL using gmsh."""
    _which = shutil.which if which is None else which
    _run = subprocess.run if run is None else run
    _mkdtemp = tempfile.mkdtemp if mkdtemp is None else mkdtemp

    filepath = os.path.abspath(filepath)
    stem = _safe_temp_prefix(os.path.splitext(os.path.basename(filepath))[0], fallback="converted")

    # Create a secure, owner-restricted temporary directory
    tmpdir = _mkdtemp(prefix="bambu_step_")
    stl_path = os.path.join(tmpdir, f"{stem}.stl")

    logger.info("🔄 Converting STEP → STL (OrcaSlicer CLI requires STL)...")
    success = False
    try:
        cmd_args = ["gmsh", filepath, "-2", "-format", "stl", "-o", stl_path, "-clscale", GMSH_MESH_SCALE]
        if sys.platform != "win32" and _which("nice"):
            cmd_args = ["nice", "-n", "10"] + cmd_args
        conv = _run(cmd_args, capture_output=True, text=True, timeout=60)
        if conv.returncode != 0 or not os.path.exists(stl_path):
            if conv.stdout or conv.stderr:
                logger.error(f"STEP conversion failed (RC={conv.returncode}).")
                if conv.stdout:
                    logger.error(f"Stdout:\n{conv.stdout}")
                if conv.stderr:
                    logger.error(f"Stderr:\n{conv.stderr}")
            logger.error("STEP conversion failed.")
            return None, False

        raw_size = os.path.getsize(stl_path)
        if raw_size <= 0:
            logger.error("STEP conversion produced an empty STL file.")
            return None, False
        size = raw_size // 1024
    except FileNotFoundError:
        logger.error("STEP conversion failed. Please install gmsh for your platform.")
        return None, False
    except subprocess.TimeoutExpired:
        logger.error("STEP conversion timed out.")
        return None, False
    except OSError as exc:
        logger.error(f"STEP conversion failed: {_exception_for_message(exc)}")
        return None, False
    else:
        success = True
        logger.info(f"   Converted: {os.path.basename(stl_path)} ({size}KB)")
        return stl_path, True
    finally:
        # On any failure path above, the tmpdir (and whatever gmsh left behind in it,
        # partial STL included) is removed. On success, ownership of tmpdir transfers
        # to the caller, which is responsible for cleaning it up once done.
        if not success:
            shutil.rmtree(tmpdir, ignore_errors=True)
