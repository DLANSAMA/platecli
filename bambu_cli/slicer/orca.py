"""OrcaSlicer CLI argv assembly and subprocess execution."""

from __future__ import annotations

import argparse
import codecs
import io
import os
import platform
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from typing import TYPE_CHECKING

from bambu_cli.logging_utils import logger
from bambu_cli.operation import OperationCancelled, OperationControl

if TYPE_CHECKING:
    from bambu_cli.context import Settings


def _build_orcaslicer_cmd(
    settings: Settings,
    args: argparse.Namespace,
    machine: str,
    tmp_process_name: str,
    tmp_filament_name: str,
    outfile: str,
    outdir: str,
    copies: int,
    filepath: str,
    *,
    arrange: bool | None = None,
) -> list[str]:
    """Assemble the OrcaSlicer CLI argv, prefixing xvfb/nice wrappers as needed.

    ``arrange`` forces OrcaSlicer's arrange on (a 3MF whose object platecli
    re-oriented has a new footprint that may cross the bed edge) or leaves the
    default rule in charge when ``None``.
    """
    cmd: list[str] = []
    if platform.system() == "Linux":
        # Prefer a real display (gives working GPU GL + thumbnails). Only fall back
        # to a virtual framebuffer when no display is present (e.g. headless/agent runs).
        has_display = bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
        if not has_display:
            if shutil.which("xvfb-run"):
                cmd.extend(["xvfb-run", "-a", "-s", "-screen 0 1280x1024x24 +extension GLX +render"])
            else:
                logger.warning(
                    "⚠️  No DISPLAY and xvfb-run not found; OrcaSlicer may fail headless. "
                    "Install it: `sudo pacman -S xorg-server-xvfb` (Arch/CachyOS) or `sudo apt install xvfb` (Debian/Ubuntu)."
                )

    cmd.extend(
        [
            settings.orca_slicer,
            "--load-settings",
            f"{machine};{tmp_process_name}",
            "--load-filaments",
            tmp_filament_name,
            "--slice",
            "0",
            "--export-3mf",
            outfile,
            "--outputdir",
            outdir,
        ]
    )
    # platecli decides the pose before OrcaSlicer runs (slicer/orientation.py);
    # OrcaSlicer must not re-orient it on its own.
    cmd.extend(["--orient", "0"])
    if arrange or copies > 1 or not filepath.lower().endswith(".3mf"):
        # Loose meshes (STL/STEP/OBJ) may sit off-plate, so let Orca arrange
        # them; a single-copy 3MF project keeps its embedded plate placement.
        cmd.extend(["--arrange", "1"])
    if getattr(args, "threads", None) is not None:
        cmd.extend(["--threads", str(args.threads)])
    if sys.platform != "win32" and shutil.which("nice"):
        cmd = ["nice", "-n", "10"] + cmd
    cmd.extend([filepath] * copies)
    return cmd


def _run_orcaslicer(  # pragma: no cover -- external process + rich TTY UI; cmd_slice mocks at unit layer
    cmd: list[str],
    slicer_timeout: float,
    show_progress: bool,
    filepath: str,
    *,
    control: OperationControl | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run OrcaSlicer, pumping stdout/stderr through an optional Rich progress bar.

    Raises subprocess.TimeoutExpired when the slice exceeds slicer_timeout, and
    propagates OSError from Popen. Returns a text CompletedProcess on exit.
    """
    # Interactive visual feedback logging (A0530-UI-05)
    logger.info("   Running OrcaSlicer background worker...")
    # On POSIX the argv is prefixed with wrappers (xvfb-run is a shell script that
    # backgrounds Xvfb; nice execs). Start a new session so the whole tree shares a
    # process group we can SIGKILL on timeout — otherwise proc.kill() only reaps the
    # top wrapper and leaves OrcaSlicer + Xvfb running as orphans. Windows prepends
    # no wrapper and has no killpg; a plain kill() there is sufficient.
    _new_session = sys.platform != "win32"
    proc: subprocess.Popen[bytes] | None = None
    progress = None
    task_id = None
    started_readers: list[threading.Thread] = []
    completed = False

    def _kill_proc_tree() -> None:
        """SIGKILL the whole process group on POSIX; fall back to proc.kill()."""
        if proc is None:
            return
        if _new_session:
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
                try:
                    os.killpg(pid, signal.SIGKILL)
                    return
                except (ProcessLookupError, PermissionError, OSError):
                    pass
        try:
            proc.kill()
        except OSError:
            pass

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    chunk_queue: queue.Queue[tuple[str, str]] = queue.Queue()

    def _pump(stream: io.BufferedReader | None, name: str) -> None:
        if stream is None:
            return
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while True:
            try:
                chunk = stream.read1(4096)
            except (OSError, ValueError):
                break
            if not chunk:
                break
            text = decoder.decode(chunk, final=False)
            if text:
                chunk_queue.put((name, text))
        tail = decoder.decode(b"", final=True)
        if tail:
            chunk_queue.put((name, tail))

    def _handle_stdout_line(line_str: str) -> None:
        pct_match = re.search(r"(\d+)%", line_str)
        if pct_match:
            pct = max(0, min(100, int(pct_match.group(1))))
            if progress and task_id is not None:
                progress.update(task_id, completed=pct)
            if control is not None:
                control.report("Slicing", pct, os.path.basename(filepath))
        if any(pat in line_str.lower() for pat in ("progress", "%", "slicing", "exporting")):
            logger.info(f"   [OrcaSlicer] {line_str}")
        elif line_str:
            logger.debug(f"   [OrcaSlicer] {line_str}")

    stdout_carry = ""

    def _consume(name: str, text: str) -> None:
        nonlocal stdout_carry
        if name == "stderr":
            stderr_lines.append(text)
            return
        stdout_lines.append(text)
        # OrcaSlicer emits progress lines terminated by \r as well as \n
        parts = re.split(r"[\r\n]", stdout_carry + text)
        stdout_carry = parts.pop()
        for part in parts:
            line_str = part.strip()
            if line_str:
                _handle_stdout_line(line_str)

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            start_new_session=_new_session,
        )

        try:
            if show_progress:
                from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn

                progress = Progress(
                    TextColumn("[bold blue]{task.description}", justify="right"),
                    BarColumn(bar_width=None),
                    "[progress.percentage]{task.percentage:>3.1f}%",
                    "•",
                    TimeElapsedColumn(),
                    transient=True,
                )
                progress.start()
                task_id = progress.add_task(f"Slicing {os.path.basename(filepath)}", total=100)
        except ImportError:
            pass

        readers = [
            threading.Thread(target=_pump, args=(proc.stdout, "stdout"), daemon=True),
            threading.Thread(target=_pump, args=(proc.stderr, "stderr"), daemon=True),
        ]
        for t in readers:
            t.start()
            started_readers.append(t)

        start_time = time.monotonic()
        while True:
            if control is not None and control.is_cancelled:
                raise OperationCancelled("Slicing cancelled.")
            remaining = slicer_timeout - (time.monotonic() - start_time)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, slicer_timeout)
            try:
                name, text = chunk_queue.get(timeout=min(0.1, remaining))
                _consume(name, text)
            except queue.Empty:
                pass
            if control is not None and control.is_cancelled:
                raise OperationCancelled("Slicing cancelled.")
            if time.monotonic() - start_time > slicer_timeout:
                raise subprocess.TimeoutExpired(cmd, slicer_timeout)
            if proc.poll() is not None:
                while True:
                    try:
                        name, text = chunk_queue.get_nowait()
                    except queue.Empty:
                        break
                    _consume(name, text)
                if control is not None and control.is_cancelled:
                    raise OperationCancelled("Slicing cancelled.")
                if not any(t.is_alive() for t in started_readers):
                    break
                remaining = slicer_timeout - (time.monotonic() - start_time)
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, slicer_timeout)
                join_timeout = min(0.05, remaining)
                for t in started_readers:
                    if t.is_alive():
                        t.join(timeout=join_timeout)
                        if control is not None and control.is_cancelled:
                            raise OperationCancelled("Slicing cancelled.")
                if not any(t.is_alive() for t in started_readers):
                    break
        # Final drain after both readers exit
        while True:
            try:
                name, text = chunk_queue.get_nowait()
            except queue.Empty:
                break
            _consume(name, text)
        if stdout_carry.strip():
            _handle_stdout_line(stdout_carry.strip())
        proc.wait(timeout=2)
        completed = True
        return subprocess.CompletedProcess(
            cmd,
            returncode=proc.returncode,
            stdout="".join(stdout_lines),
            stderr="".join(stderr_lines),
        )
    finally:
        if progress is not None:
            try:
                progress.stop()
            except Exception:
                pass
        if proc is not None:
            try:
                if not completed:
                    if _new_session or proc.poll() is None:
                        _kill_proc_tree()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        _kill_proc_tree()
                        try:
                            proc.wait(timeout=1)
                        except Exception:
                            pass
                    except Exception:
                        pass
            finally:
                for stream in (proc.stdout, proc.stderr):
                    try:
                        if stream is not None:
                            stream.close()
                    except Exception:
                        pass
                for t in started_readers:
                    t.join(timeout=0.5)
