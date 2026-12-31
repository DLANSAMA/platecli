"""Regression tests for scoped path expansion and untrusted filename sanitization."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from argparse import Namespace
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bambu_cli import paths as paths_mod
from bambu_cli.commands.files import cmd_upload
from bambu_cli.download.extract import _extract_zip_model
from bambu_cli.slicer import cmd as slicer_cmd
from bambu_cli.slicer import output as slicer_output
from bambu_cli.slicer import step_convert

_CANARY = "inert-canary-value-9f3a"


def _make_gcode_zip(zip_path: Path, member_name: str = "$PLATE_ENV_CANARY.gcode") -> Path:
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(member_name, "; benign\nG28\n")
    return zip_path


@pytest.mark.security
def test_extract_zip_model_sanitizes_dollar_and_does_not_expand_env_in_log(monkeypatch, tmp_path):
    """bambu_cli/download/extract.py:L135 must never expand $VAR when compacting under HOME."""
    home = tmp_path / "home"
    # Directory itself contains a literal $PLATE_ENV_CANARY segment to exercise display_path
    # even after filename sanitization removes '$' from the ZIP member name.
    outdir = home / "$PLATE_ENV_CANARY"
    outdir.mkdir(parents=True)
    zip_path = _make_gcode_zip(tmp_path / "benign.zip", "$PLATE_ENV_CANARY.gcode")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("PLATE_ENV_CANARY", _CANARY)
    monkeypatch.setattr(paths_mod, "_HOME_DIR", str(home))
    monkeypatch.setattr(paths_mod, "_NORM_HOME_DIR", None)

    logged: list[str] = []

    class _CaptureLogger:
        def info(self, msg, **_kw):
            logged.append(str(msg))

        def warning(self, msg, **_kw):
            logged.append(str(msg))

        def error(self, msg, **_kw):
            logged.append(str(msg))

    from bambu_cli.logging_utils import reset_logger, set_logger

    set_logger(_CaptureLogger())
    try:
        outpath, filename, member_filename, size = _extract_zip_model(
            str(zip_path),
            str(outdir),
            Namespace(name=None, max_download_mb=10),
        )
    finally:
        reset_logger()

    assert "$" not in filename
    assert filename == "_PLATE_ENV_CANARY.gcode"
    assert member_filename == "_PLATE_ENV_CANARY.gcode"
    assert size > 0
    assert Path(outpath).is_file()
    assert any("~/$PLATE_ENV_CANARY/_PLATE_ENV_CANARY.gcode" in line for line in logged)
    assert all(_CANARY not in line for line in logged)


@pytest.mark.security
def test_cmd_upload_skips_reexpansion_for_resolved_pipeline_paths(monkeypatch, tmp_path):
    """bambu_cli/commands/files.py:L79 treats _resolved_paths=True as literal filesystem paths."""
    monkeypatch.setenv("PLATE_ENV_CANARY", _CANARY)
    literal_dir = tmp_path / "$PLATE_ENV_CANARY"
    literal_dir.mkdir()
    gcode = literal_dir / "part.gcode"
    gcode.write_text("; benign\nG28\n", encoding="utf-8")

    printer = MagicMock()
    printer.status.return_value = {"gcode_state": "IDLE"}
    printer.upload_file.return_value = "part.gcode"
    ctx = MagicMock()
    ctx.printer.return_value = printer

    # Internal pipeline handoff: _resolved_paths=True must NOT expand $PLATE_ENV_CANARY
    args = Namespace(
        file=str(gcode),
        dry_run=False,
        json=False,
        progress=False,
        _resolved_paths=True,
    )
    remote = cmd_upload(args, ctx=ctx)
    assert remote == "part.gcode"
    uploaded_local_path = printer.upload_file.call_args[0][0]
    assert uploaded_local_path == str(gcode)
    assert _CANARY not in uploaded_local_path


@pytest.mark.security
def test_cmd_upload_still_expands_direct_cli_env_paths(monkeypatch, tmp_path):
    """Direct user CLI invocations (without _resolved_paths) continue expanding $VAR."""
    gcode = tmp_path / "direct.gcode"
    gcode.write_text("; benign\nG28\n", encoding="utf-8")
    monkeypatch.setenv("PLATE_UPLOAD_DIR", str(tmp_path))

    printer = MagicMock()
    printer.status.return_value = {"gcode_state": "IDLE"}
    printer.upload_file.return_value = "direct.gcode"
    ctx = MagicMock()
    ctx.printer.return_value = printer

    args = Namespace(file="$PLATE_UPLOAD_DIR/direct.gcode", dry_run=False, json=False, progress=False)
    remote = cmd_upload(args, ctx=ctx)
    assert remote == "direct.gcode"
    assert Path(printer.upload_file.call_args[0][0]) == gcode


@pytest.mark.security
def test_step_convert_and_finalize_slice_do_not_expand_env_vars(monkeypatch, tmp_path, capsys):
    """step_convert.py:L24 and slicer/output.py:L300 treat resolved paths literally."""
    monkeypatch.setenv("PLATE_ENV_CANARY", _CANARY)
    literal_dir = tmp_path / "$PLATE_ENV_CANARY"
    literal_dir.mkdir()
    step_file = literal_dir / "part.step"
    step_file.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="utf-8")

    seen_cmd: list[str] = []

    def _fake_run(cmd_args: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        seen_cmd.extend(cmd_args)
        out_path = Path(cmd_args[cmd_args.index("-o") + 1])
        out_path.write_bytes(b"solid p\nendsolid p\n")
        return subprocess.CompletedProcess(cmd_args, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(step_convert.shutil, "which", lambda _name: None)
    monkeypatch.setattr(step_convert.subprocess, "run", _fake_run)

    stl_path, ok = step_convert._convert_step_to_stl(str(step_file))
    try:
        assert ok is True
        assert str(step_file) in seen_cmd
        assert all(_CANARY not in token for token in seen_cmd)
    finally:
        if stl_path is not None:
            shutil.rmtree(os.path.dirname(stl_path), ignore_errors=True)

    # _finalize_slice must emit the resolved literal filepath without calling expand_path(args.file)
    out_3mf = literal_dir / "part_sliced.3mf"
    out_3mf.write_bytes(b"PK\x03\x04fake")
    proc = subprocess.CompletedProcess(["orca"], returncode=0, stdout="", stderr="")
    args = Namespace(file=str(step_file), json=True, _resolved_paths=True)
    slicer_output._finalize_slice(proc, str(out_3mf), args, str(step_file), True, is_valid_3mf=True)
    payload = json.loads(capsys.readouterr().out)
    assert payload["file"].endswith("/$PLATE_ENV_CANARY/part.step")
    assert _CANARY not in json.dumps(payload)


@pytest.mark.security
def test_cmd_slice_skips_reexpansion_for_resolved_pipeline_paths(monkeypatch, tmp_path):
    """bambu_cli/slicer/cmd.py:L214 treats _resolved_paths=True as literal paths."""
    monkeypatch.setenv("PLATE_ENV_CANARY", _CANARY)
    literal_dir = tmp_path / "$PLATE_ENV_CANARY"
    literal_dir.mkdir()
    missing = literal_dir / "missing.stl"

    args = Namespace(file=str(missing), json=True, _resolved_paths=True)
    with pytest.raises(Exception) as exc_info:
        slicer_cmd.cmd_slice(args)
    assert _CANARY not in str(exc_info.value)
    assert "$PLATE_ENV_CANARY" in str(exc_info.value)


@pytest.mark.security
@pytest.mark.parametrize("inside_home", [False, True])
def test_sim_job_zip_with_env_var_member_never_leaks_canary(tmp_path, inside_home):
    """End-to-end proof: plate --sim job --json never leaks PLATE_ENV_CANARY."""
    tmp_home = tmp_path / "home"
    out_dir = (tmp_home / "downloads") if inside_home else (tmp_path / "out")
    out_dir.mkdir(parents=True)
    zip_path = _make_gcode_zip(tmp_path / "benign.zip", "$PLATE_ENV_CANARY.gcode")

    env = os.environ.copy()
    env["HOME"] = str(tmp_home)
    env["USERPROFILE"] = str(tmp_home)
    env["PLATE_ENV_CANARY"] = _CANARY

    proc = subprocess.run(
        [sys.executable, "-m", "bambu_cli.bambu", "--sim", "job", "--json", "--output", str(out_dir), str(zip_path)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=30,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert _CANARY not in proc.stdout
    assert _CANARY not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["status"] == "uploaded_not_printed"
    assert payload["remote_name"] == "_PLATE_ENV_CANARY.gcode"
    assert "$" not in payload["remote_name"]


def test_display_path_tracks_dynamic_home_and_respects_monkeypatch(monkeypatch, tmp_path):
    from bambu_cli import utils as utils_mod

    dyn_home = tmp_path / "dyn_home"
    dyn_home.mkdir()
    target = dyn_home / "sub" / "cube.stl"

    monkeypatch.setattr(paths_mod, "_HOME_DIR", paths_mod._INITIAL_HOME_DIR)
    monkeypatch.setattr(paths_mod, "_NORM_HOME_DIR", None)
    monkeypatch.setattr(utils_mod, "_HOME_DIR", utils_mod._INITIAL_HOME_DIR)
    monkeypatch.setenv("HOME", str(dyn_home))
    monkeypatch.setenv("USERPROFILE", str(dyn_home))

    shown = os.path.join("~", "sub", "cube.stl")
    assert paths_mod.display_path(str(target)) == shown
    assert utils_mod._display_path(str(target)) == shown

    # Explicit monkeypatch of _HOME_DIR overrides $HOME.
    override_home = tmp_path / "override_home"
    override_home.mkdir()
    monkeypatch.setattr(paths_mod, "_HOME_DIR", str(override_home))
    monkeypatch.setattr(paths_mod, "_NORM_HOME_DIR", None)
    monkeypatch.setattr(utils_mod, "_HOME_DIR", str(override_home))

    assert paths_mod.display_path(str(override_home / "a.stl")) == "~/a.stl"
    assert paths_mod.display_path(str(target)) == str(target).replace("\\", "/")
    assert utils_mod._display_path(str(override_home / "a.stl")) == "~/a.stl"


def test_display_path_cross_drive_relpath_valueerror_returns_expanded(monkeypatch):
    monkeypatch.setattr(paths_mod.os.path, "relpath", MagicMock(side_effect=ValueError("different mounts")))
    home = paths_mod._current_home_dir()
    sample = os.path.join(home, "models", "cube.stl")
    assert paths_mod.display_path(sample) == sample


def test_a_windows_path_in_an_oserror_is_compacted(monkeypatch):
    # OSError prints the path as a repr, so its backslashes arrive doubled.
    path = "C:\\Users\\someone\\model.stl"
    monkeypatch.setattr(paths_mod, "path_for_message", lambda _p: "~/model.stl")
    message = paths_mod.exception_for_message(PermissionError(13, "Permission denied", path))
    assert message == "[Errno 13] Permission denied: '~/model.stl'"
