"""Tests for single-pass 3MF validation, typed pipeline handoff, and TOCTOU guards."""

from __future__ import annotations

import argparse
import os
import struct
import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from bambu_cli import gcode_limits
from bambu_cli.commands.files import cmd_upload
from bambu_cli.constants import EXIT_FILE_ERROR
from bambu_cli.errors import BambuError, FileError
from bambu_cli.gcode_limits import (
    FileFingerprint,
    HeaterSummary,
    archive_heater_problem,
    inspect_archive_heaters,
    peak_heater_targets,
)
from bambu_cli.interactive import core as interactive_core
from bambu_cli.job.orchestrate import _cmd_job
from bambu_cli.job.steps import JobSteps
from bambu_cli.slicer import cmd_slice
from bambu_cli.slicer.output import SliceResult, _finalize_slice, _is_valid_sliced_3mf
from tests.bambu_test_base import settings_ctx
from tests.fakes.orca_stub import build_profiles_dir, make_orca_launcher, write_stl


def _write_3mf(path: Path, members: dict[str, bytes | str]) -> str:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return str(path)


def _corrupt_member_crc(zip_path: Path, target_member: str) -> None:
    """Flip the stored CRC-32 of *target_member* in both local and central headers."""
    data = bytearray(zip_path.read_bytes())
    with zipfile.ZipFile(zip_path, "r") as zf:
        info = zf.getinfo(target_member)
        bad_crc = (info.CRC ^ 0xFFFFFFFF) & 0xFFFFFFFF
        local_offset = info.header_offset
        # Local file header: signature (4) + version (2) + flags (2) + method (2) + time (2) + date (2) + crc (4)
        assert data[local_offset : local_offset + 4] == b"PK\x03\x04"
        struct.pack_into("<I", data, local_offset + 14, bad_crc)

    # Also update central directory entry for the member so ZipFile.open validates against bad_crc
    target_bytes = target_member.encode("utf-8")
    idx = 0
    while True:
        cd_pos = data.find(b"PK\x01\x02", idx)
        assert cd_pos != -1, f"central directory entry not found for {target_member}"
        name_len = struct.unpack_from("<H", data, cd_pos + 28)[0]
        entry_name = bytes(data[cd_pos + 46 : cd_pos + 46 + name_len])
        if entry_name == target_bytes:
            struct.pack_into("<I", data, cd_pos + 16, bad_crc)
            break
        idx = cd_pos + 4
    zip_path.write_bytes(data)


def _fake_printer():
    printer = MagicMock()
    printer.status.return_value = {"gcode_state": "IDLE"}
    printer.upload_file.return_value = True
    printer.last_size_verified = True
    return printer


def _install_fake_printer(monkeypatch, printer):
    from bambu_cli import context as _ctx

    monkeypatch.setattr(_ctx.RuntimeContext, "printer", lambda self: printer)


# ---------------------------------------------------------------------------
# 1. Equivalence: inspect_archive_heaters vs archive_heater_problem + peak_heater_targets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "members",
    [
        # Valid multi-plate archive with nozzle, bed, and chamber
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 S215\nM140 S60\nM141 S45\nG1 X10 Y10\n",
            "Metadata/plate_2.gcode": "M109 S235\nM190 S65\n",
        },
        # Chamber-only: readable, empty peaks
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M141 S50\nG28\n",
        },
        # Over-limit nozzle + valid bed on another plate
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 S400\n",
            "Metadata/plate_2.gcode": "M140 S60\n",
        },
        # Over-limit bed
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M140 S160\nM104 S200\n",
        },
        # Over-limit chamber
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M141 S70\nM104 S210\n",
        },
        # Unreadable temperature token
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 S2e3\nM140 S55\n",
        },
        # Non-ASCII code line
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 S200é\n".encode("utf-8"),
        },
        # Unbalanced parentheses
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 (S200\nM140 S60\n",
        },
        # Nested parentheses
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 ((ok)) S200\n",
        },
    ],
)
def test_inspect_archive_heaters_matches_separate_scans(tmp_path, members):
    path = _write_3mf(tmp_path / "fixture.3mf", members)
    with zipfile.ZipFile(path, "r") as zf:
        summary = inspect_archive_heaters(zf)
        expected_problem = archive_heater_problem(zf)
    expected_peaks = peak_heater_targets(path)

    assert summary.problem == expected_problem
    assert summary.peaks_dict() == expected_peaks


def test_inspect_archive_heaters_matches_on_line_too_long_and_size_bomb(tmp_path, monkeypatch):
    # Line too long (spans multiple chunks without a newline)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 32)
    monkeypatch.setattr(gcode_limits, "MAX_LINE_BYTES", 64)
    long_path = _write_3mf(
        tmp_path / "longline.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "G1 " + ("X1 " * 40) + "\nM104 S200\n",
        },
    )
    with zipfile.ZipFile(long_path, "r") as zf:
        summary = inspect_archive_heaters(zf)
        assert summary.problem == archive_heater_problem(zf)
    assert summary.peaks_dict() == peak_heater_targets(long_path)
    assert summary.problem is not None
    assert summary.peaks_dict() is None

    # Size bomb (exceeds MAX_GCODE_MEMBER_BYTES)
    monkeypatch.setattr(gcode_limits, "_CHUNK", 1 << 20)
    monkeypatch.setattr(gcode_limits, "MAX_LINE_BYTES", 1 << 20)
    monkeypatch.setattr(gcode_limits, "MAX_GCODE_MEMBER_BYTES", 128)
    bomb_path = _write_3mf(
        tmp_path / "bomb.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "Metadata/plate_1.gcode": "M104 S200\n" * 30,
        },
    )
    with zipfile.ZipFile(bomb_path, "r") as zf:
        summary = inspect_archive_heaters(zf)
        assert summary.problem == archive_heater_problem(zf)
    assert summary.peaks_dict() == peak_heater_targets(bomb_path)
    assert summary.peaks_dict() is None


def test_inspect_archive_heaters_matches_on_corrupt_gcode_crc(tmp_path):
    p = tmp_path / "corrupt_gcode.3mf"
    _write_3mf(
        p,
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            "Metadata/plate_1.gcode": "M104 S210\nM140 S60\n",
        },
    )
    _corrupt_member_crc(p, "Metadata/plate_1.gcode")
    with zipfile.ZipFile(p, "r") as zf:
        summary = inspect_archive_heaters(zf)
        assert summary.problem == archive_heater_problem(zf)
    assert summary.peaks_dict() == peak_heater_targets(str(p))
    assert summary.peaks_dict() is None


# ---------------------------------------------------------------------------
# 2. Corrupt CRC in .gcode and non-.gcode members fails validation -> CORRUPT_3MF
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("corrupt_member", ["Metadata/plate_1.gcode", "3D/3dmodel.model"])
def test_corrupt_crc_in_gcode_or_model_classifies_as_corrupt_3mf(tmp_path, corrupt_member):
    out = tmp_path / "corrupt_sliced.3mf"
    _write_3mf(
        out,
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model><mesh/></model>",
            "Metadata/plate_1.gcode": "M104 S220\nM140 S60\nG1 X1 Y1\n",
        },
    )
    _corrupt_member_crc(out, corrupt_member)

    assert _is_valid_sliced_3mf(str(out)) is False

    proc = MagicMock(returncode=0, stdout="", stderr="")
    args = argparse.Namespace(file="model.stl", json=False)
    with pytest.raises(FileError) as exc_info:
        _finalize_slice(proc, str(out), args, "model.stl", step_converted=False)
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert "corrupt or incomplete .3mf" in str(exc_info.value)


# ---------------------------------------------------------------------------
# 3. Regression: single-pass .gcode decompression in plate job and plate go
# ---------------------------------------------------------------------------


def _count_gcode_opens(monkeypatch):
    """Instrument zipfile.ZipFile.open to count how many times any .gcode member is opened."""
    real_open = zipfile.ZipFile.open
    opened: list[str] = []

    def counting_open(self, name, mode="r", *args, **kwargs):
        member = name.filename if isinstance(name, zipfile.ZipInfo) else str(name)
        if member.lower().endswith(".gcode"):
            opened.append(member)
        return real_open(self, name, mode, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", counting_open)
    return opened


def _count_heater_scans(monkeypatch):
    """Instrument gcode_limits._heater_codes to count full G-code decompression passes."""
    real_scan = gcode_limits._heater_codes
    scans: list[str] = []

    def counting_scan(fh, *, max_bytes=None, member=""):
        scans.append(member)
        yield from real_scan(fh, max_bytes=max_bytes, member=member)

    monkeypatch.setattr(gcode_limits, "_heater_codes", counting_scan)
    return scans


def test_plate_job_slice_to_upload_decompresses_gcode_once(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("ORCA_STUB_SCENARIO", "success")
    launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "cube.stl"))

    opened_gcode = _count_gcode_opens(monkeypatch)
    printer = _fake_printer()
    _install_fake_printer(monkeypatch, printer)

    args = argparse.Namespace(
        cmd="job",
        source=model,
        output=str(tmp_path),
        confirm=False,
        upload_only=True,
        dry_run=False,
        json=False,
        quality="standard",
        copies=1,
        infill=15,
        pattern="grid",
        supports=False,
        nozzle_temp=None,
        bed_temp=None,
        filament="PLA Basic",
        threads=None,
        plate=None,
    )

    steps = JobSteps(
        slice=cmd_slice,
        upload=lambda ns, control=None: cmd_upload(ns, control=control),
    )

    with settings_ctx(
        orca_slicer=launcher,
        profiles_dir=profiles,
        printer_model="P1P",
        nozzle_size="0.4",
    ):
        printable = _cmd_job(args, steps)

    assert printable is not None and printable.endswith("_sliced.3mf")
    printer.upload_file.assert_called_once()
    assert len(opened_gcode) == 1, f"Expected 1 .gcode decompression pass in plate job, got {len(opened_gcode)}"


def test_plate_go_slice_preview_to_upload_decompresses_gcode_once(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("ORCA_STUB_SCENARIO", "success")
    launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "cube.stl"))

    opened_gcode = _count_gcode_opens(monkeypatch)
    heater_scans = _count_heater_scans(monkeypatch)
    printer = _fake_printer()
    _install_fake_printer(monkeypatch, printer)

    state = interactive_core.WizardState(
        source=model,
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path),
        orient_preview=False,
    )
    go_steps = interactive_core.GoSteps(slice=cmd_slice)
    job_steps = JobSteps(
        slice=cmd_slice,
        upload=lambda ns, control=None: cmd_upload(ns, control=control),
    )

    with settings_ctx(
        orca_slicer=launcher,
        profiles_dir=profiles,
        printer_model="P1P",
        nozzle_size="0.4",
    ):
        model_path = interactive_core.slice_fetched_model(go_steps, state, str(tmp_path), model)
        assert state.plates == (1,)
        assert state.heater_summary is not None
        assert state.file_fingerprint is not None
        assert state.file_fingerprint.matches(state.printable_path)

        rows = dict(interactive_core.preview_rows(state, model_path))
        assert "Temperatures" in rows
        assert rows["Temperatures"] != "could not read the G-code"

        job_ns = interactive_core.build_job_namespace(
            state,
            argparse.Namespace(sim=False, verbose=False),
            confirm=False,
        )
        job_ns.upload_only = True
        _cmd_job(job_ns, job_steps)

    printer.upload_file.assert_called_once()
    assert len(heater_scans) == 1, f"Expected 1 full G-code scan in plate go, got {len(heater_scans)}"
    # orca_stub omits slice_info.config, so read_3mf_estimate reads only the 64 KiB header fallback.
    assert len(opened_gcode) <= 2


def test_plate_go_presliced_3mf_preview_to_upload_decompresses_gcode_once(tmp_path, monkeypatch):
    presliced = _write_3mf(
        tmp_path / "ready.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            "Metadata/slice_info.config": (
                '<config><plate><metadata key="prediction" value="1200"/>'
                '<metadata key="weight" value="12.5"/></plate></config>'
            ),
            "Metadata/plate_1.gcode": "M104 S220\nM140 S60\nG1 X1 Y1\n",
        },
    )

    opened_gcode = _count_gcode_opens(monkeypatch)
    heater_scans = _count_heater_scans(monkeypatch)
    printer = _fake_printer()
    _install_fake_printer(monkeypatch, printer)

    state = interactive_core.WizardState(
        source=presliced,
        material="PLA",
        quality="standard",
        supports=False,
        workdir=str(tmp_path),
        orient_preview=False,
    )
    go_steps = interactive_core.GoSteps(slice=cmd_slice)
    job_steps = JobSteps(
        slice=cmd_slice,
        upload=lambda ns, control=None: cmd_upload(ns, control=control),
    )

    with settings_ctx(printer_model="P1P", nozzle_size="0.4"):
        model_path = interactive_core.slice_fetched_model(go_steps, state, str(tmp_path), presliced)
        assert state.sliced is False
        assert len(opened_gcode) == 0

        rows = dict(interactive_core.preview_rows(state, model_path))
        assert rows["Temperatures"] == "nozzle up to 220 °C  ·  bed up to 60 °C"
        assert state.plates == (1,)
        assert state.file_fingerprint is not None

        job_ns = interactive_core.build_job_namespace(
            state,
            argparse.Namespace(sim=False, verbose=False),
            confirm=False,
        )
        job_ns.upload_only = True
        _cmd_job(job_ns, job_steps)

    printer.upload_file.assert_called_once()
    assert len(heater_scans) == 1
    assert len(opened_gcode) == 1, f"Expected 1 .gcode decompression pass for pre-sliced 3MF, got {len(opened_gcode)}"


def test_reslice_populates_typed_inspection_and_fingerprint_after_replace(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("ORCA_STUB_SCENARIO", "success")
    launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "cube.stl"))

    args = argparse.Namespace(
        file=model,
        output=str(tmp_path),
        quality="standard",
        copies=1,
        infill=15,
        pattern="grid",
        supports=False,
        nozzle_temp=None,
        bed_temp=None,
        filament="PLA Basic",
        json=False,
        threads=None,
        list_settings=False,
    )
    with settings_ctx(orca_slicer=launcher, profiles_dir=profiles, printer_model="P1P", nozzle_size="0.4"):
        first = cmd_slice(args)
        st = os.stat(first)
        os.utime(first, ns=(st.st_atime_ns - 10_000_000_000, st.st_mtime_ns - 10_000_000_000))

        opened_gcode = _count_gcode_opens(monkeypatch)
        second = cmd_slice(args)

    assert isinstance(second, SliceResult)
    assert second == first
    assert second.plates == (1,)
    assert second.heater_summary is not None
    assert second.heater_summary.problem is None
    assert second.file_fingerprint is not None
    assert second.file_fingerprint.matches(second)
    assert len(opened_gcode) == 1


# ---------------------------------------------------------------------------
# 4. TOCTOU security tests
# ---------------------------------------------------------------------------


@pytest.mark.security
def test_toctou_tampered_3mf_rejected_by_cmd_upload_and_cmd_job(tmp_path, monkeypatch):
    sliced = tmp_path / "model_sliced.3mf"
    _write_3mf(
        sliced,
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            "Metadata/plate_1.gcode": "M104 S220\nM140 S60\n",
        },
    )
    fp = FileFingerprint.from_path(sliced)
    assert fp is not None
    clean_summary = HeaterSummary(problem=None, peak_nozzle_c=220.0, peak_bed_c=60.0)

    state = interactive_core.WizardState(
        source=str(sliced),
        printable_path=str(sliced),
        sliced=True,
        plates=(1,),
        heater_summary=clean_summary,
        file_fingerprint=fp,
    )
    # Build job_ns BEFORE tampering (worst-case TOCTOU window between confirm and upload)
    job_ns = interactive_core.build_job_namespace(
        state,
        argparse.Namespace(sim=False, verbose=False),
        confirm=False,
    )
    job_ns.upload_only = True
    assert job_ns.heater_verified_fingerprint == fp

    # External tool modifies the 3MF on disk to inject an over-limit heater command
    _write_3mf(
        sliced,
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            "Metadata/plate_1.gcode": "M104 S400\nM140 S60\n; tampered payload\n",
        },
    )
    assert not fp.matches(sliced)

    printer = _fake_printer()
    _install_fake_printer(monkeypatch, printer)

    # 1. cmd_upload rejects stale fingerprint
    upload_ns = argparse.Namespace(
        file=str(sliced),
        dry_run=False,
        json=False,
        progress=False,
        heater_verified_path=str(sliced),
        heater_verified_fingerprint=fp,
    )
    with settings_ctx(printer_model="P1P", nozzle_size="0.4"):
        with pytest.raises(BambuError) as exc_upload:
            cmd_upload(upload_ns)
        assert exc_upload.value.exit_code == EXIT_FILE_ERROR
        assert "350 °C" in str(exc_upload.value)

        # 2. cmd_job rejects pre-built job_ns with stale fingerprint
        job_steps = JobSteps(upload=lambda ns, control=None: cmd_upload(ns, control=control))
        with pytest.raises(BambuError) as exc_job:
            _cmd_job(job_ns, job_steps)
        assert exc_job.value.exit_code == EXIT_FILE_ERROR
        assert "350 °C" in str(exc_job.value)

        # 3. preview_rows also re-scans when fingerprint mismatches
        rows = dict(interactive_core.preview_rows(state, str(sliced)))
        assert rows["Temperatures"] == "nozzle up to 400 °C  ·  bed up to 60 °C"

    printer.upload_file.assert_not_called()


@pytest.mark.security
def test_cmd_upload_does_not_trust_bare_heater_verified_path_without_fingerprint(tmp_path, monkeypatch):
    hot = _write_3mf(
        tmp_path / "hot.3mf",
        {
            "[Content_Types].xml": "<Types/>",
            "3D/3dmodel.model": "<model/>",
            "Metadata/plate_1.gcode": "M104 S400\n",
        },
    )
    printer = _fake_printer()
    _install_fake_printer(monkeypatch, printer)
    upload_ns = argparse.Namespace(
        file=hot,
        dry_run=False,
        json=False,
        progress=False,
        heater_verified_path=hot,
    )
    with settings_ctx(printer_model="P1P", nozzle_size="0.4"):
        with pytest.raises(BambuError) as exc_info:
            cmd_upload(upload_ns)
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert "350 °C" in str(exc_info.value)
    printer.upload_file.assert_not_called()
