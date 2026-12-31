"""Behavioral regression tests targeting slicer/output.py boundary and safety mutants."""

from __future__ import annotations

import errno
import json
import logging
import os
import subprocess
import zipfile
from argparse import Namespace
from unittest.mock import patch

import pytest

from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
from bambu_cli.errors import FileError, SliceError
from bambu_cli.paths import path_for_message
from bambu_cli.slicer import output as O


def _write_stored_3mf(path, entries: list[tuple[str, bytes]]) -> None:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as zf:
        for name, data in entries:
            zf.writestr(name, data)


def _corrupt_member_byte(path, old: bytes, new: bytes) -> None:
    assert len(old) == len(new)
    raw = path.read_bytes()
    assert raw.count(old) == 1
    path.write_bytes(raw.replace(old, new, 1))


# --- _sanitize_slicer_line & _extract_slicer_diagnostics -------------------


def test_sanitize_slicer_line_home_boundary_and_trailing_separator(monkeypatch):
    # Trailing separator on home must be stripped before matching prefixes.
    monkeypatch.setattr(os.path, "expanduser", lambda p: "/home/alice/" if p == "~" else p)
    assert O._sanitize_slicer_line("open /home/alice/model.stl") == "open ~/model.stl"
    assert O._sanitize_slicer_line("/home/alice") == "~"
    assert O._sanitize_slicer_line("/home/alice/") == "~/"

    # Single-char home_norm (len == 1) is NOT compacted, whereas len == 2 IS compacted.
    monkeypatch.setattr(os.path, "expanduser", lambda p: "X" if p == "~" else p)
    assert O._sanitize_slicer_line("X/model.stl") == "X/model.stl"

    monkeypatch.setattr(os.path, "expanduser", lambda p: "/a" if p == "~" else p)
    assert O._sanitize_slicer_line("/a/model.stl") == "~/model.stl"

    # Trailing 'X' in home path must not be stripped by rstrip.
    monkeypatch.setattr(os.path, "expanduser", lambda p: "/home/X" if p == "~" else p)
    assert O._sanitize_slicer_line("/home/X/model.stl") == "~/model.stl"
    assert O._sanitize_slicer_line("/home/X") == "~"


def test_extract_slicer_diagnostics_brackets_gl_case_and_tail_one():
    multi_bracket = "[2026-01-01] [error] [core] Invalid mesh geometry"
    assert O._extract_slicer_diagnostics(multi_bracket) == ["Invalid mesh geometry"]

    unmatched_with_gl = "\n".join(
        [
            "GLFW Window Error",
            "Init OpenGL Failed",
            "GLEW missing",
            "Skip Thumbnail step",
            "actual slicer failure",
        ]
    )
    assert O._extract_slicer_diagnostics(unmatched_with_gl) == ["actual slicer failure"]
    assert O._extract_slicer_diagnostics("first\nsecond", max_tail=1) == ["second"]


# --- _classify_slice_result & _resolve_3mf_validation ----------------------


def test_classify_slice_result_one_byte_boundaries():
    assert (
        O._classify_slice_result(
            returncode=1,
            stdout_stderr="glfw init failed",
            fresh=True,
            file_exists=True,
            file_size=1,
            is_valid_3mf=True,
        )
        == O.SliceOutcome.BENIGN_GL_WARNING
    )
    assert (
        O._classify_slice_result(
            returncode=0,
            stdout_stderr="",
            fresh=True,
            file_exists=True,
            file_size=1,
            is_valid_3mf=True,
        )
        == O.SliceOutcome.SUCCESS
    )
    assert (
        O._classify_slice_result(
            returncode=0,
            stdout_stderr="",
            fresh=True,
            file_exists=True,
            file_size=1,
            is_valid_3mf=False,
        )
        == O.SliceOutcome.CORRUPT_3MF
    )


def test_resolve_3mf_validation_accepts_one_byte_and_forwards_custom_validator(tmp_path):
    target = str(tmp_path / "one.3mf")
    assert O._resolve_3mf_validation(
        target,
        file_exists=True,
        file_size=1,
        fresh=True,
        validation=None,
        is_valid_3mf=True,
    ) == (True, None)

    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=lambda p: p == target):
        res = O._validate_3mf_for_slice(target)
        assert res.valid is True


# --- _validate_sliced_3mf archive budget, CRC, and heater ordering ---------


def test_validate_sliced_3mf_enforces_cumulative_gcode_archive_budget(tmp_path, monkeypatch):
    monkeypatch.setattr(O, "MAX_GCODE_MEMBER_BYTES", 100)
    monkeypatch.setattr(O, "MAX_GCODE_ARCHIVE_BYTES", 140)

    archive = tmp_path / "cumulative.3mf"
    _write_stored_3mf(
        archive,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", b"G28\n" + (b"G1 X1 Y1\n" * 9)),  # 85 bytes <= 100
            ("Metadata/plate_2.gcode", b"G28\n" + (b"G1 X2 Y2\n" * 9)),  # 85 bytes <= 100, total 170 > 140
        ],
    )
    res = O._validate_sliced_3mf(str(archive))
    assert res.valid is True
    assert res.heater_summary is not None
    assert res.heater_summary.peaks_readable is False
    assert res.heater_summary.peak_nozzle_c is None
    assert res.heater_summary.problem is not None and "limit" in res.heater_summary.problem.lower()


def test_validate_sliced_3mf_budget_exhausted_skips_remaining_gcode_but_checks_other_crcs(tmp_path, monkeypatch):
    monkeypatch.setattr(O, "MAX_GCODE_MEMBER_BYTES", 32)

    # plate_1 exceeds member cap -> budget exhausted skips corrupt plate_2.gcode,
    # while non-gcode 3D/3dmodel.model is still checked.
    skip_gcode = tmp_path / "skip_gcode.3mf"
    _write_stored_3mf(
        skip_gcode,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", b"G28\n" + (b"G1 X1 Y1\n" * 8)),
            ("Metadata/plate_2.gcode", b"G28\nCORRUPT_PLATE2_BYTES\n"),
            ("3D/3dmodel.model", b"<model>VALID_MODEL</model>"),
        ],
    )
    _corrupt_member_byte(skip_gcode, b"CORRUPT_PLATE2_BYTES", b"XXXXXXX_PLATE2_BYTES")
    assert O._validate_sliced_3mf(str(skip_gcode)).valid is True

    # Corrupt non-gcode member AFTER budget exhaustion must still fail validation.
    bad_model = tmp_path / "bad_model.3mf"
    _write_stored_3mf(
        bad_model,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", b"G28\n" + (b"G1 X1 Y1\n" * 8)),
            ("Metadata/plate_2.gcode", b"G28\n"),
            ("3D/3dmodel.model", b"<model>CORRUPT_MODEL_BYTES</model>"),
        ],
    )
    _corrupt_member_byte(bad_model, b"CORRUPT_MODEL_BYTES", b"XXXXXXX_MODEL_BYTES")
    assert O._validate_sliced_3mf(str(bad_model)).valid is False


def test_validate_sliced_3mf_preserves_first_problem_with_filename_and_drains_long_lines(tmp_path, monkeypatch):
    multi = tmp_path / "two_problems.3mf"
    _write_stored_3mf(
        multi,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", b"M104 S410\n"),
            ("Metadata/plate_2.gcode", b"M104 S420\n"),
        ],
    )
    res_multi = O._validate_sliced_3mf(str(multi))
    assert res_multi.valid is True
    assert res_multi.heater_summary is not None
    assert res_multi.heater_summary.problem is not None
    assert "Metadata/plate_1.gcode" in res_multi.heater_summary.problem
    assert "410" in res_multi.heater_summary.problem

    # Overlong line exceeding ZipExtFile's read-ahead buffer (4096 bytes) followed by
    # corrupted tail bytes must still drain to EOF and trigger CRC failure.
    monkeypatch.setattr("bambu_cli.gcode_limits._CHUNK", 64)
    monkeypatch.setattr("bambu_cli.gcode_limits.MAX_LINE_BYTES", 128)
    corrupt_tail = tmp_path / "long_corrupt.3mf"
    _write_stored_3mf(
        corrupt_tail,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", (b"G1 X1 " * 1000) + b"\nTAIL_CRC_PAYLOAD\n"),
        ],
    )
    _corrupt_member_byte(corrupt_tail, b"TAIL_CRC_PAYLOAD", b"XXXX_CRC_PAYLOAD")
    assert O._validate_sliced_3mf(str(corrupt_tail)).valid is False


# --- _build_slice_failure & _finalize_slice --------------------------------


@pytest.mark.parametrize(
    ("outcome", "expected_cls", "expected_exit"),
    [
        (O.SliceOutcome.STALE_OUTPUT, SliceError, EXIT_COMMAND_ERROR),
        (O.SliceOutcome.EMPTY_OUTPUT, FileError, EXIT_FILE_ERROR),
        (O.SliceOutcome.CORRUPT_3MF, FileError, EXIT_FILE_ERROR),
    ],
)
def test_build_slice_failure_includes_formatted_output_path(tmp_path, outcome, expected_cls, expected_exit):
    outpath = str(tmp_path / "part_sliced.3mf")
    filepath = str(tmp_path / "part.stl")
    spec = O._build_slice_failure(
        outcome,
        outpath=outpath,
        filepath=filepath,
        returncode=0,
        file_size=12,
        stdout_stderr="",
    )
    assert spec.exc_cls is expected_cls
    assert spec.exit_code == expected_exit
    assert path_for_message(outpath) in spec.message
    assert "None" not in spec.message


def test_finalize_slice_getsize_oserror_populates_full_error_context(tmp_path):
    outpath = tmp_path / "out.3mf"
    outpath.write_bytes(b"placeholder")
    filepath = str(tmp_path / "in.stl")
    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    err = OSError(errno.EACCES, "permission denied", str(outpath))
    with patch("os.path.getsize", side_effect=err), pytest.raises(FileError) as exc_info:
        O._finalize_slice(proc, str(outpath), Namespace(file=filepath), filepath, False)

    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert exc_info.value.failed_step == "slicer"
    assert exc_info.value.extra == {"file": filepath, "output": str(outpath)}
    assert "permission denied" in str(exc_info.value)
    assert "None" not in str(exc_info.value)


def test_finalize_slice_error_logging_and_extra_fields(tmp_path, caplog):
    outpath = str(tmp_path / "out.3mf")
    filepath = str(tmp_path / "model.stl")

    # None stdout/stderr -> no "slicer_output", no "XXXX", logs fallback info hint.
    proc_none = subprocess.CompletedProcess(["orca"], 2, stdout=None, stderr=None)
    with caplog.at_level(logging.INFO, logger="bambu"), pytest.raises(SliceError) as exc_none:
        O._finalize_slice(proc_none, outpath, Namespace(file=filepath), filepath, False)
    assert exc_none.value.exit_code == EXIT_COMMAND_ERROR
    assert exc_none.value.failed_step == "slicer"
    assert exc_none.value.extra == {"file": filepath, "output": outpath, "returncode": 2}
    assert "slicer_output" not in exc_none.value.extra
    messages_none = [r.getMessage() for r in caplog.records]
    assert any("Slicing failed (RC=2)" in m for m in messages_none)
    assert any(m.strip() == "Check OrcaSlicer profiles or syntax." for m in messages_none)

    # Diagnostic lines present -> fallback info hint is NOT logged.
    caplog.clear()
    proc_diag = subprocess.CompletedProcess(["orca"], 3, stdout="[error] Broken manifold\n", stderr="")
    with caplog.at_level(logging.INFO, logger="bambu"), pytest.raises(SliceError) as exc_diag:
        O._finalize_slice(proc_diag, outpath, Namespace(file=filepath), filepath, False)
    assert exc_diag.value.exit_code == EXIT_COMMAND_ERROR
    assert exc_diag.value.failed_step == "slicer"
    assert exc_diag.value.extra["file"] == filepath
    assert exc_diag.value.extra["output"] == outpath
    assert exc_diag.value.extra["slicer_output"] == ["Broken manifold"]
    messages_diag = [r.getMessage() for r in caplog.records]
    assert not any("Check OrcaSlicer profiles or syntax." in m for m in messages_diag)

    # Empty output propagates file/output/bytes and failed_step="slicer".
    empty = tmp_path / "empty.3mf"
    empty.write_bytes(b"")
    with pytest.raises(FileError) as exc_empty:
        O._finalize_slice(
            subprocess.CompletedProcess(["orca"], 0, stdout="", stderr=""),
            str(empty),
            Namespace(file=filepath),
            filepath,
            False,
        )
    assert exc_empty.value.exit_code == EXIT_FILE_ERROR
    assert exc_empty.value.failed_step == "slicer"
    assert exc_empty.value.extra == {"file": filepath, "output": str(empty), "bytes": 0}


def test_finalize_slice_success_logging_kb_and_json_default_and_file_field(tmp_path, capsys):
    outpath = tmp_path / "part_sliced.3mf"
    # Pad stored archive to exactly 1024 bytes so 1024 // 1024 == 1 (vs 1.0 from / 1024, 0 from // 1025).
    base_gcode = b"G28\nM104 S210\nM140 S60\n"
    _write_stored_3mf(
        outpath,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", base_gcode),
        ],
    )
    pad_len = 1024 - outpath.stat().st_size - 2
    assert pad_len >= 0
    _write_stored_3mf(
        outpath,
        [
            ("[Content_Types].xml", b"<Types/>"),
            ("Metadata/plate_1.gcode", base_gcode + b";" + (b"x" * pad_len) + b"\n"),
        ],
    )
    assert outpath.stat().st_size == 1024

    filepath = str(tmp_path / "part.stl")
    # Namespace() without `json` attribute must default to human mode (no JSON emitted).
    with patch("bambu_cli.slicer.output.logger") as mock_logger:
        O._finalize_slice(
            subprocess.CompletedProcess(["orca"], 1, stdout="glfw init failed\n", stderr=""),
            str(outpath),
            Namespace(),
            filepath,
            False,
        )
    assert capsys.readouterr().out == ""
    warn_msg = mock_logger.warning.call_args[0][0]
    assert warn_msg.startswith("   OrcaSlicer exited non-zero") and warn_msg.endswith("continuing.")
    info_msg = mock_logger.info.call_args[0][0]
    assert path_for_message(str(outpath)) in info_msg
    assert "(1KB)" in info_msg

    # json=True emits contract with exact `file` field.
    O._finalize_slice(
        subprocess.CompletedProcess(["orca"], 0, stdout="", stderr=""),
        str(outpath),
        Namespace(json=True),
        filepath,
        False,
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["file"] == path_for_message(filepath)
    assert payload["path"] == path_for_message(str(outpath))
