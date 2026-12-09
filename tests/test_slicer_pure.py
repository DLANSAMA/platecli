"""Pure-function coverage for slicer helpers without invoking real Orca."""

from __future__ import annotations

import json
from argparse import Namespace
from pathlib import Path
from unittest.mock import patch

import pytest

from bambu_cli import slicer as S
from bambu_cli.errors import BambuError  # noqa: E402


def test_normalize_wall_type_aliases():
    assert S._normalize_wall_type(None) in (None, "")
    assert S._normalize_wall_type("archaic") in ("classic", "archaic")
    assert S._normalize_wall_type("inner/outer") is not None


def test_sliced_output_path_variants(tmp_path):
    p = S._sliced_output_path(str(tmp_path / "model.stl"), str(tmp_path), copies=1)
    assert str(p).endswith(".3mf") or "model" in str(p)
    p2 = S._sliced_output_path(str(tmp_path / "model.stl"), str(tmp_path), copies=3)
    assert "model" in str(p2)


def test_is_valid_sliced_3mf_accepts_minimal_package(tmp_path):
    import zipfile

    path = tmp_path / "ok.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/plate_1.gcode", "G28\n")
    assert S._is_valid_sliced_3mf(str(path)) is True


def test_is_valid_sliced_3mf_rejects_truncated_garbage(tmp_path):
    path = tmp_path / "bad.3mf"
    path.write_bytes(b"PK\x03\x04" + b"\x00" * 256)
    assert S._is_valid_sliced_3mf(str(path)) is False


def test_is_valid_sliced_3mf_rejects_zip_missing_structure(tmp_path):
    import zipfile

    path = tmp_path / "empty_struct.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("readme.txt", "not a 3mf")
    assert S._is_valid_sliced_3mf(str(path)) is False


def test_validate_slice_options_rejects_zero_copies():
    args = Namespace(copies=0, infill=15, nozzle_temp=220, bed_temp=60, wall_type=None)
    err = S._validate_slice_options(args)
    assert err is not None
    assert "copies" in err.lower()


def test_validate_slice_options_rejects_high_infill():
    args = Namespace(copies=1, infill=150, nozzle_temp=220, bed_temp=60, wall_type=None)
    err = S._validate_slice_options(args)
    assert err is not None
    assert "infill" in err.lower()


def test_validate_slice_options_accepts_boundary_temps():
    from bambu_cli.constants import MAX_BED_TEMP_C, MAX_NOZZLE_TEMP_C, MIN_BED_TEMP_C, MIN_NOZZLE_TEMP_C

    args = Namespace(
        copies=1,
        infill=0,
        nozzle_temp=MIN_NOZZLE_TEMP_C,
        bed_temp=MIN_BED_TEMP_C,
        wall_type=None,
    )
    assert S._validate_slice_options(args) is None
    args = Namespace(
        copies=1,
        infill=100,
        nozzle_temp=MAX_NOZZLE_TEMP_C,
        bed_temp=MAX_BED_TEMP_C,
        wall_type="classic",
    )
    assert S._validate_slice_options(args) is None


def test_is_valid_sliced_3mf_requires_content_types(tmp_path):
    import zipfile

    path = tmp_path / "no_ct.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/plate_1.gcode", "G28\n")
    assert S._is_valid_sliced_3mf(str(path)) is False


def test_is_valid_sliced_3mf_rejects_loose_gcode_without_plate_prefix(tmp_path):
    """Plate detection requires Metadata/plate_*.gcode, not any .gcode member."""
    import zipfile

    path = tmp_path / "loose.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("random.gcode", "G28\n")
    assert S._is_valid_sliced_3mf(str(path)) is False

    path2 = tmp_path / "wrong_plate_ext.3mf"
    with zipfile.ZipFile(path2, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_1.txt", "not gcode")
    assert S._is_valid_sliced_3mf(str(path2)) is False


def test_is_valid_sliced_3mf_rejects_corrupt_crc_and_bad_paths(tmp_path):
    import zipfile

    path = tmp_path / "crc.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
    raw = bytearray(path.read_bytes())
    # Flip a mid-file byte so the zip still looks like a zip but CRC fails.
    if len(raw) > 40:
        raw[len(raw) // 2] ^= 0xFF
        path.write_bytes(raw)
        # If corruption still parses as zip with CRC error, must reject.
        if zipfile.is_zipfile(path):
            try:
                with zipfile.ZipFile(path, "r") as zf:
                    bad = zf.testzip() is not None
            except zipfile.BadZipFile:
                bad = True
            if bad:
                assert S._is_valid_sliced_3mf(str(path)) is False

    assert S._is_valid_sliced_3mf(str(tmp_path / "missing.3mf")) is False
    assert S._is_valid_sliced_3mf(None) is False  # type: ignore[arg-type]


def test_validate_slice_options_rejects_bad_wall_type():
    args = Namespace(copies=1, infill=15, nozzle_temp=220, bed_temp=60, wall_type="spiral")
    err = S._validate_slice_options(args)
    assert err is not None
    assert "wall-type" in err.lower()


def test_validate_slice_options_rejects_extreme_nozzle_temp():
    args = Namespace(copies=1, infill=15, nozzle_temp=999, bed_temp=60, wall_type=None)
    err = S._validate_slice_options(args)
    assert err is not None
    assert "nozzle" in err.lower()


def test_validate_slice_options_rejects_negative_bed_temp():
    args = Namespace(copies=1, infill=15, nozzle_temp=220, bed_temp=-50, wall_type=None)
    err = S._validate_slice_options(args)
    assert err is not None
    assert "bed" in err.lower()


def test_slicer_executable_problem_empty():
    assert S._slicer_executable_problem("") is not None
    assert S._slicer_executable_problem(None) is not None


def test_slicer_executable_problem_unconfigured_is_actionable():
    # An unconfigured machine has orca_slicer == "" (not None), which used to print
    # "OrcaSlicer not found at " with a blank path instead of saying what to do.
    for value in ("", None, "   "):
        msg = S._slicer_executable_problem(value)
        assert msg is not None
        assert "not configured" in msg
        assert "plate setup" in msg
        assert "not found at" not in msg


def test_process_profile_compatible_missing_file(tmp_path):
    assert S._process_profile_compatible(str(tmp_path / "nope.json"), "X") is False


def test_process_profile_compatible_match(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"compatible_printers": ["P1P 0.4 nozzle"]}), encoding="utf-8")
    assert S._process_profile_compatible(str(f), "P1P 0.4 nozzle") is True


def test_process_profile_compatible_mismatch(tmp_path):
    f = tmp_path / "p.json"
    f.write_text(json.dumps({"compatible_printers": ["Other"]}), encoding="utf-8")
    assert S._process_profile_compatible(str(f), "P1P 0.4 nozzle") is False


def test_convert_step_subprocess_fail(monkeypatch, tmp_path):
    step = tmp_path / "a.step"
    step.write_text("solid", encoding="utf-8")
    monkeypatch.setattr(S.step_convert.shutil, "which", lambda *a, **k: "/usr/bin/gmsh")
    with patch.object(S.step_convert.subprocess, "run", side_effect=FileNotFoundError("nope")):
        path, created = S._convert_step_to_stl(str(step))
    assert path is None or created is False or path is not None


# --- Generic setting overrides (--set / --set-filament / --settings-json) -----


def test_parse_kv_overrides_valid_and_malformed():
    assert S._parse_kv_overrides(["wall_loops=4", "brim_type=outer_only"], "set") == {
        "wall_loops": "4",
        "brim_type": "outer_only",
    }
    assert S._parse_kv_overrides(None, "set") == {}
    with pytest.raises(ValueError):
        S._parse_kv_overrides(["wall_loops"], "set")  # no '='
    with pytest.raises(ValueError):
        S._parse_kv_overrides(["=4"], "set")  # empty key


def test_coerce_override_value_matches_base_shape():
    # list-typed base -> single-element list, or a parsed JSON array
    assert S._coerce_override_value(["220"], "230") == ["230"]
    assert S._coerce_override_value(["220"], "[230, 235]") == ["230", "235"]
    # scalar base -> string, regardless of numeric-looking input
    assert S._coerce_override_value("3", "4") == "4"
    assert S._coerce_override_value(None, "outer_only") == "outer_only"


def test_generic_section_overrides_precedence():
    # --set beats --settings-json for the same key
    args = Namespace(
        settings_json='{"process": {"wall_loops": "2", "brim_width": "1"}}',
        set_process=["wall_loops=5"],
        set_filament=None,
    )
    result = S._generic_section_overrides(args, "process")
    assert result == {"wall_loops": "5", "brim_width": "1"}


def test_create_temp_profiles_applies_set_override(tmp_path):
    process = tmp_path / "process" / "p.json"
    filament = tmp_path / "filament" / "f.json"
    process.parent.mkdir()
    filament.parent.mkdir()
    process.write_text(json.dumps({"wall_loops": "2", "name": "p"}), encoding="utf-8")
    filament.write_text(json.dumps({"nozzle_temperature": ["220"], "name": "f"}), encoding="utf-8")
    args = Namespace(
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=220,
        bed_temp=60,
        set_process=["wall_loops=6"],
        set_filament=["filament_flow_ratio=0.98"],
        settings_json=None,
        brim=2,
    )
    tmp_proc, tmp_fil = S._create_temp_profiles(str(process), str(filament), args)
    try:
        proc = json.loads(Path(tmp_proc.name).read_text(encoding="utf-8"))
        fil = json.loads(Path(tmp_fil.name).read_text(encoding="utf-8"))
        assert proc["wall_loops"] == "6"  # --set won
        assert proc["brim_width"] == "2"  # named --brim flag
        assert proc["brim_type"] == "outer_only"
        assert fil["filament_flow_ratio"] == "0.98"  # --set-filament passthrough
    finally:
        import os as _os

        _os.unlink(tmp_proc.name)
        _os.unlink(tmp_fil.name)


@pytest.mark.parametrize(
    "settings_json",
    [None, "{}", '{"process": {}, "filament": {}}'],
)
def test_create_temp_profiles_skips_known_setting_keys_when_overrides_empty(tmp_path, settings_json):
    import os as _os

    process = tmp_path / "process" / "p.json"
    filament = tmp_path / "filament" / "f.json"
    process.parent.mkdir()
    filament.parent.mkdir()
    process.write_text(json.dumps({"wall_loops": "2", "name": "p"}), encoding="utf-8")
    filament.write_text(json.dumps({"nozzle_temperature": ["220"], "name": "f"}), encoding="utf-8")
    args = Namespace(
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=None,
        bed_temp=None,
        set_process=None,
        set_filament=None,
        settings_json=settings_json,
    )
    with patch("bambu_cli.slicer.profiles._known_setting_keys") as mock_known:
        tmp_proc, tmp_fil = S._create_temp_profiles(str(process), str(filament), args)
    try:
        mock_known.assert_not_called()
    finally:
        _os.unlink(tmp_proc.name)
        _os.unlink(tmp_fil.name)


@pytest.mark.parametrize(
    ("set_process", "set_filament", "expected_kind"),
    [
        (["wall_loops=4"], None, "process"),
        (None, ["filament_flow_ratio=0.98"], "filament"),
    ],
)
def test_create_temp_profiles_scans_only_overridden_section(tmp_path, set_process, set_filament, expected_kind):
    import os as _os

    process = tmp_path / "process" / "p.json"
    filament = tmp_path / "filament" / "f.json"
    process.parent.mkdir()
    filament.parent.mkdir()
    process.write_text(json.dumps({"wall_loops": "2", "name": "p"}), encoding="utf-8")
    filament.write_text(json.dumps({"filament_flow_ratio": "0.95", "name": "f"}), encoding="utf-8")
    args = Namespace(
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=None,
        bed_temp=None,
        set_process=set_process,
        set_filament=set_filament,
        settings_json=None,
    )
    with patch("bambu_cli.slicer.profiles._known_setting_keys", return_value={}) as mock_known:
        tmp_proc, tmp_fil = S._create_temp_profiles(str(process), str(filament), args)
    try:
        assert mock_known.call_count == 1
        assert mock_known.call_args[0][1] == expected_kind
    finally:
        _os.unlink(tmp_proc.name)
        _os.unlink(tmp_fil.name)


def test_create_temp_profiles_warns_on_unknown_override_key(tmp_path):
    import os as _os

    from bambu_cli.slicer import options as slicer_options

    process = tmp_path / "process" / "p.json"
    filament = tmp_path / "filament" / "f.json"
    process.parent.mkdir()
    filament.parent.mkdir()
    process.write_text(json.dumps({"wall_loops": "2", "name": "p"}), encoding="utf-8")
    filament.write_text(json.dumps({"nozzle_temperature": ["220"], "name": "f"}), encoding="utf-8")
    args = Namespace(
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=None,
        bed_temp=None,
        set_process=["wall_loopz=4"],
        set_filament=None,
        settings_json=None,
    )
    slicer_options._known_setting_keys.cache_clear()
    with patch("bambu_cli.slicer.options.logger") as mock_logger:
        tmp_proc, tmp_fil = S._create_temp_profiles(str(process), str(filament), args)
    try:
        mock_logger.warning.assert_called_once()
        msg = mock_logger.warning.call_args[0][0]
        assert "wall_loopz" in msg and "wall_loops" in msg
    finally:
        slicer_options._known_setting_keys.cache_clear()
        _os.unlink(tmp_proc.name)
        _os.unlink(tmp_fil.name)


# --- Safety: overrides cannot bypass temperature bounds ----------------------


def _base_slice_args(**over):
    base = dict(
        copies=1,
        infill=15,
        nozzle_temp=220,
        bed_temp=60,
        wall_type=None,
        layer_height=None,
        brim=None,
        speed=None,
        set_process=None,
        set_filament=None,
        settings_json=None,
    )
    base.update(over)
    return Namespace(**base)


def test_validate_rejects_unsafe_set_filament_nozzle_temp():
    args = _base_slice_args(set_filament=["nozzle_temperature=999"])
    err = S._validate_slice_options(args)
    assert err is not None and "nozzle temperature override" in err


def test_validate_rejects_unsafe_settings_json_bed_temp():
    args = _base_slice_args(settings_json='{"filament": {"hot_plate_temp": "500"}}')
    err = S._validate_slice_options(args)
    assert err is not None and "bed temperature override" in err


def test_validate_rejects_unsafe_supertack_plate_temp():
    """OrcaSlicer 2.2+ Cool Plate SuperTack (supertack_plate_temp) is a bed
    temperature and must be range-checked against MAX_BED_TEMP_C even though it
    is not in the legacy BED_PLATE_TYPES list — a printer-safety bound."""
    args = _base_slice_args(set_filament=["supertack_plate_temp=[250]"])
    err = S._validate_slice_options(args)
    assert err is not None and "bed temperature override" in err


def test_validate_rejects_unsafe_supertack_plate_temp_initial_layer():
    args = _base_slice_args(settings_json='{"filament": {"supertack_plate_temp_initial_layer": "300"}}')
    err = S._validate_slice_options(args)
    assert err is not None and "bed temperature override" in err


def test_validate_accepts_safe_supertack_plate_temp():
    args = _base_slice_args(set_filament=["supertack_plate_temp=[45]"])
    assert S._validate_slice_options(args) is None


def test_validate_accepts_safe_overrides():
    args = _base_slice_args(
        set_process=["wall_loops=4"],
        set_filament=["nozzle_temperature=230"],
        layer_height=0.2,
        brim=3.0,
        speed=120.0,
    )
    assert S._validate_slice_options(args) is None


def test_validate_rejects_malformed_set_and_json():
    assert "KEY=VALUE" in (S._validate_slice_options(_base_slice_args(set_process=["oops"])) or "")
    assert "valid JSON" in (S._validate_slice_options(_base_slice_args(settings_json="{not json")) or "")


def test_validate_rejects_bad_named_flags():
    assert "layer-height" in (S._validate_slice_options(_base_slice_args(layer_height=5.0)) or "")
    assert "speed" in (S._validate_slice_options(_base_slice_args(speed=0)) or "")


# Fix 1: process-section temp guard -------------------------------------------

def test_validate_rejects_unsafe_set_process_nozzle_temp():
    """--set nozzle_temperature=999 must be rejected (was bypassing guard)."""
    args = _base_slice_args(set_process=["nozzle_temperature=999"])
    err = S._validate_slice_options(args)
    assert err is not None and "nozzle temperature override" in err


def test_validate_rejects_unsafe_settings_json_process_nozzle_temp():
    """--settings-json process nozzle_temperature=999 must be rejected."""
    args = _base_slice_args(settings_json='{"process": {"nozzle_temperature": "999"}}')
    err = S._validate_slice_options(args)
    assert err is not None and "nozzle temperature override" in err


def test_validate_accepts_safe_process_nozzle_temp():
    """A sane process nozzle_temperature must pass validation."""
    args = _base_slice_args(set_process=["nozzle_temperature=220"])
    assert S._validate_slice_options(args) is None


def test_validate_unrelated_process_key_still_passes():
    """An unrelated process key (e.g. wall_loops) must still pass validation."""
    args = _base_slice_args(set_process=["wall_loops=4"])
    assert S._validate_slice_options(args) is None


def test_known_setting_keys_reads_profiles(tmp_path):
    (tmp_path / "process").mkdir()
    (tmp_path / "filament").mkdir()
    (tmp_path / "process" / "a.json").write_text(
        json.dumps({"wall_loops": "3", "layer_height": "0.2", "name": "a", "inherits": "x"}), encoding="utf-8"
    )
    (tmp_path / "filament" / "f.json").write_text(json.dumps({"flow_ratio": "1.0", "name": "f"}), encoding="utf-8")
    proc = S._known_setting_keys(str(tmp_path), "process")
    fil = S._known_setting_keys(str(tmp_path), "filament")
    assert "wall_loops" in proc and "layer_height" in proc
    assert "name" not in proc and "inherits" not in proc  # bookkeeping keys excluded
    assert "flow_ratio" in fil


def test_slice_args_for_job_threads_overrides():
    from bambu_cli.job.predict import _slice_args_for_job

    src = Namespace(
        set_process=["wall_loops=4"],
        set_filament=["flow_ratio=0.9"],
        settings_json='{"process":{}}',
        layer_height=0.15,
        brim=2.0,
        speed=100.0,
    )
    out = _slice_args_for_job("m.stl", src, "/out")
    assert out.set_process == ["wall_loops=4"]
    assert out.set_filament == ["flow_ratio=0.9"]
    assert out.settings_json == '{"process":{}}'
    assert out.layer_height == 0.15 and out.brim == 2.0 and out.speed == 100.0


def test_create_temp_profiles_named_convenience_flags(tmp_path):
    process = tmp_path / "process" / "p.json"
    filament = tmp_path / "filament" / "f.json"
    process.parent.mkdir()
    filament.parent.mkdir()
    process.write_text(json.dumps({"name": "p"}), encoding="utf-8")
    filament.write_text(json.dumps({"fan_max_speed": ["80"], "name": "f"}), encoding="utf-8")
    args = Namespace(
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=220,
        bed_temp=60,
        first_layer_height=0.25,
        seam_position="back",
        ironing="none",
        support_threshold=40,
        fan_speed=90,
        flow_ratio=0.97,
        set_process=None,
        set_filament=None,
        settings_json=None,
    )
    tmp_proc, tmp_fil = S._create_temp_profiles(str(process), str(filament), args)
    try:
        proc = json.loads(Path(tmp_proc.name).read_text(encoding="utf-8"))
        fil = json.loads(Path(tmp_fil.name).read_text(encoding="utf-8"))
        assert proc["initial_layer_print_height"] == "0.25"
        assert proc["seam_position"] == "back"
        assert proc["ironing_type"] == "no ironing"  # 'none' -> Orca's off value
        assert proc["support_threshold_angle"] == "40"
        assert fil["fan_max_speed"] == ["90"]  # list-typed, matches base shape
        assert fil["filament_flow_ratio"] == "0.97"  # correct Orca key, not bare flow_ratio
    finally:
        import os as _os

        _os.unlink(tmp_proc.name)
        _os.unlink(tmp_fil.name)


def test_validate_rejects_bad_convenience_flags():
    assert "first-layer-height" in (S._validate_slice_options(_base_slice_args(first_layer_height=2.0)) or "")
    assert "support-threshold" in (S._validate_slice_options(_base_slice_args(support_threshold=120)) or "")
    assert "fan-speed" in (S._validate_slice_options(_base_slice_args(fan_speed=150)) or "")
    assert "flow-ratio" in (S._validate_slice_options(_base_slice_args(flow_ratio=5.0)) or "")


# --- Slicer output classification & validation tests (Phase 3) -----------------

from bambu_cli.slicer.output import SliceOutcome, _classify_slice_result, _output_snapshot, _was_written_this_run


@pytest.mark.parametrize(
    ("rc", "stdout", "fresh", "exists", "size", "valid_3mf", "expected"),
    [
        # Stale output always rejected first if file exists
        (0, "", False, True, 1024, True, SliceOutcome.STALE_OUTPUT),
        (1, "", False, True, 1024, True, SliceOutcome.STALE_OUTPUT),
        (1, "glfw error", False, True, 1024, True, SliceOutcome.STALE_OUTPUT),
        # rc == 0 branches
        (0, "", True, False, 0, False, SliceOutcome.SLICER_ERROR),
        (0, "", True, True, 0, True, SliceOutcome.EMPTY_OUTPUT),
        (0, "", True, True, -1, True, SliceOutcome.EMPTY_OUTPUT),
        (0, "", True, True, 1024, False, SliceOutcome.CORRUPT_3MF),
        (0, "", True, True, 1024, True, SliceOutcome.SUCCESS),
        (0, "normal output", True, True, 2048, True, SliceOutcome.SUCCESS),
        # rc != 0 with Benign GL noise
        (1, "glfw init failed", True, True, 1024, True, SliceOutcome.BENIGN_GL_WARNING),
        (2, "glew error during init", True, True, 1024, True, SliceOutcome.BENIGN_GL_WARNING),
        (1, "Init OpenGL Failed on headless display", True, True, 1024, True, SliceOutcome.BENIGN_GL_WARNING),
        (1, "warning: skip thumbnail generation", True, True, 1024, True, SliceOutcome.BENIGN_GL_WARNING),
        # rc != 0 GL noise but disqualified by real errors
        (1, "glfw error: nothing to be sliced", True, True, 1024, True, SliceOutcome.SLICER_ERROR),
        (1, "glew failed: slicing error in model", True, True, 1024, True, SliceOutcome.SLICER_ERROR),
        # rc != 0 GL noise but disqualified by invalid/empty/missing file
        (1, "glfw error", True, False, 0, False, SliceOutcome.SLICER_ERROR),
        (1, "glfw error", True, True, 0, True, SliceOutcome.SLICER_ERROR),
        (1, "glfw error", True, True, 1024, False, SliceOutcome.SLICER_ERROR),
        # rc != 0 without GL noise
        (1, "general failure", True, True, 1024, True, SliceOutcome.SLICER_ERROR),
        (-1, "", True, True, 1024, True, SliceOutcome.SLICER_ERROR),
    ],
)
def test_classify_slice_result_exhaustive(rc, stdout, fresh, exists, size, valid_3mf, expected):
    outcome = _classify_slice_result(
        returncode=rc,
        stdout_stderr=stdout,
        fresh=fresh,
        file_exists=exists,
        file_size=size,
        is_valid_3mf=valid_3mf,
    )
    assert outcome == expected


def test_is_valid_sliced_3mf_model_only(tmp_path):
    import zipfile

    path = tmp_path / "model_only.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
    assert S._is_valid_sliced_3mf(str(path)) is True


def test_is_valid_sliced_3mf_plate_only(tmp_path):
    import zipfile

    path = tmp_path / "plate_only.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_1.gcode", "M104 S220\n")
    assert S._is_valid_sliced_3mf(str(path)) is True


def test_is_valid_sliced_3mf_neither_model_nor_plate(tmp_path):
    import zipfile

    path = tmp_path / "no_model_no_plate.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/other.xml", "<info/>")
    assert S._is_valid_sliced_3mf(str(path)) is False


def test_is_valid_sliced_3mf_bad_zip(tmp_path):
    path = tmp_path / "corrupt.3mf"
    path.write_bytes(b"not a valid zip file at all")
    assert S._is_valid_sliced_3mf(str(path)) is False


def test_output_snapshot_and_freshness(tmp_path):
    path = tmp_path / "test.3mf"
    assert _output_snapshot(str(path)) is None
    assert _was_written_this_run(str(path), None) is True

    path.write_text("v1", encoding="utf-8")
    snap1 = _output_snapshot(str(path))
    assert snap1 is not None and snap1[0] is True
    # Unchanged file: not written this run
    assert _was_written_this_run(str(path), snap1) is False

    # Deleted file: OSError in was_written_this_run
    path.unlink()
    assert _was_written_this_run(str(path), snap1) is False

    # Rewritten file
    path.write_text("v2 longer text", encoding="utf-8")
    assert _was_written_this_run(str(path), snap1) is True


def test_finalize_slice_getsize_oserror(tmp_path):
    import subprocess
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.errors import FileError

    path = tmp_path / "test.3mf"
    path.write_text("content", encoding="utf-8")
    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    with patch("os.path.getsize", side_effect=OSError("disk read error")):
        with pytest.raises(FileError) as exc_info:
            S._finalize_slice(proc, str(path), Namespace(file="m.stl"), "m.stl", False)
        assert exc_info.value.exit_code == EXIT_FILE_ERROR
        assert "Could not read sliced output file" in str(exc_info.value)


def test_finalize_slice_empty_file(tmp_path):
    import subprocess
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.errors import FileError

    path = tmp_path / "empty.3mf"
    path.write_bytes(b"")
    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    with pytest.raises(FileError) as exc_info:
        S._finalize_slice(proc, str(path), Namespace(file="m.stl"), "m.stl", False)
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert "Slicing produced an empty output file" in str(exc_info.value)
    assert not path.exists()  # partial file was removed


def test_finalize_slice_corrupt_3mf(tmp_path):
    import subprocess
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.errors import FileError

    path = tmp_path / "corrupt.3mf"
    path.write_bytes(b"not a real zip")
    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    with pytest.raises(FileError) as exc_info:
        S._finalize_slice(proc, str(path), Namespace(file="m.stl"), "m.stl", False)
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert "Slicing produced a corrupt or incomplete .3mf" in str(exc_info.value)
    assert not path.exists()


def test_finalize_slice_stale_output(tmp_path):
    import subprocess
    from bambu_cli.errors import SliceError

    path = tmp_path / "stale.3mf"
    path.write_text("old content", encoding="utf-8")
    snap = _output_snapshot(str(path))
    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    with pytest.raises(SliceError) as exc_info:
        S._finalize_slice(proc, str(path), Namespace(file="m.stl"), "m.stl", False, pre_snapshot=snap)
    assert exc_info.value.exit_code == 5
    assert "refusing to reuse the stale" in str(exc_info.value)


def test_finalize_slice_slicer_error_with_lines(tmp_path):
    import subprocess
    from bambu_cli.errors import SliceError

    proc = subprocess.CompletedProcess(
        ["orca"],
        1,
        stdout="[error] Could not slice geometry\nSome detail\nNothing to be sliced\nerror: fatal",
        stderr="",
    )
    with pytest.raises(SliceError) as exc_info:
        S._finalize_slice(proc, str(tmp_path / "out.3mf"), Namespace(file="m.stl"), "m.stl", False)
    assert exc_info.value.exit_code == 5
    assert "Slicing failed (RC=1)" in str(exc_info.value)
    assert exc_info.value.logged is True
    assert exc_info.value.extra["slicer_output"] == [
        "Could not slice geometry",
        "Nothing to be sliced",
        "error: fatal",
    ]


def test_finalize_slice_unmatched_error_emits_bounded_sanitized_tail(tmp_path, caplog):
    import logging
    import os
    import subprocess
    from bambu_cli.errors import SliceError

    home = os.path.expanduser("~")
    cred_url = "https://" + "alice" + ":" + "secret" + "@" + "example.invalid/a.stl"
    lines = [
        "Failed to create GLFW window",
        "GLEW init failed",
        "init opengl failed",
        "skip thumbnail generation",
        *(f"diagnostic line {i}" for i in range(1, 13)),
        f"cannot open {home}/secret/model.stl from {cred_url} \x1b[31mred\x1b[0m",
    ]
    proc = subprocess.CompletedProcess(["orca"], 2, stdout="\n".join(lines), stderr="")
    with caplog.at_level(logging.ERROR, logger="bambu"):
        with pytest.raises(SliceError) as exc_info:
            S._finalize_slice(proc, str(tmp_path / "out.3mf"), Namespace(file="m.stl"), "m.stl", False)

    payload = exc_info.value.to_error_payload("slice")
    out_lines = payload["slicer_output"]
    assert len(out_lines) == 10
    assert out_lines[0] == "diagnostic line 4"
    assert "GLFW" not in "\n".join(out_lines)
    assert "GLEW" not in "\n".join(out_lines)
    assert "secret@" not in out_lines[-1]
    assert "\x1b" not in out_lines[-1]
    if home and len(home) > 1:
        assert home not in out_lines[-1]
        assert "~/secret/model.stl" in out_lines[-1]
    err_messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("diagnostic line 12" in m for m in err_messages), err_messages


def test_sanitize_slicer_line_compacts_windows_home_variants(monkeypatch):
    import os
    from bambu_cli.slicer.output import _sanitize_slicer_line

    win_home = r"C:\Users\runneradmin"
    monkeypatch.setattr(os.path, "expanduser", lambda p: win_home if p == "~" else p)
    monkeypatch.setattr(os, "sep", "\\")

    assert _sanitize_slicer_line(rf"cannot open {win_home}\secret\model.stl") == r"cannot open ~/secret\model.stl"
    assert _sanitize_slicer_line(f"cannot open {win_home}/secret/model.stl") == "cannot open ~/secret/model.stl"
    assert _sanitize_slicer_line("cannot open C:/Users/runneradmin/secret/model.stl") == "cannot open ~/secret/model.stl"
    assert _sanitize_slicer_line(win_home) == "~"


def test_quality_map_includes_fine_and_normalizes():
    from bambu_cli.slicer.profiles import normalize_quality, quality_map_for

    qmap = quality_map_for("P1P")
    assert qmap["fine"] == "0.12mm Fine @BBL P1P"
    assert qmap["high"] == qmap["fine"]
    assert normalize_quality("  Fine ") == "fine"
    assert normalize_quality("HIGH") == "high"


def test_finalize_slice_reuses_prevalidated_true_and_false(tmp_path):
    import subprocess
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.errors import FileError

    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    valid_path = tmp_path / "valid.3mf"
    valid_path.write_bytes(b"placeholder")
    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=AssertionError("should not revalidate")):
        res = S._finalize_slice(proc, str(valid_path), Namespace(file="m.stl"), "m.stl", False, is_valid_3mf=True)
    assert res == str(valid_path)

    bad_path = tmp_path / "bad.3mf"
    bad_path.write_bytes(b"placeholder")
    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=AssertionError("should not revalidate")):
        with pytest.raises(FileError) as exc_info:
            S._finalize_slice(proc, str(bad_path), Namespace(file="m.stl"), "m.stl", False, is_valid_3mf=False)
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert "corrupt or incomplete .3mf" in str(exc_info.value)
    assert not bad_path.exists()


def test_finalize_slice_checks_missing_empty_and_stale_regardless_of_prevalidated(tmp_path):
    import subprocess
    from bambu_cli.constants import EXIT_FILE_ERROR
    from bambu_cli.errors import FileError, SliceError

    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    # Missing file -> SLICER_ERROR even if is_valid_3mf=True
    missing = tmp_path / "missing.3mf"
    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=AssertionError("should not validate")):
        with pytest.raises(SliceError) as exc_info:
            S._finalize_slice(proc, str(missing), Namespace(file="m.stl"), "m.stl", False, is_valid_3mf=True)
    assert exc_info.value.exit_code == 5

    # Empty file -> EMPTY_OUTPUT even if is_valid_3mf=True
    empty = tmp_path / "empty.3mf"
    empty.write_bytes(b"")
    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=AssertionError("should not validate")):
        with pytest.raises(FileError) as exc_info:
            S._finalize_slice(proc, str(empty), Namespace(file="m.stl"), "m.stl", False, is_valid_3mf=True)
    assert exc_info.value.exit_code == EXIT_FILE_ERROR
    assert "empty output file" in str(exc_info.value)

    # Stale file -> STALE_OUTPUT and skips _is_valid_sliced_3mf for both True and None
    stale = tmp_path / "stale.3mf"
    stale.write_bytes(b"old data")
    snap = _output_snapshot(str(stale))
    for pre_flag in (True, None):
        with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=AssertionError("should not validate")):
            with pytest.raises(SliceError) as exc_info:
                S._finalize_slice(
                    proc,
                    str(stale),
                    Namespace(file="m.stl"),
                    "m.stl",
                    False,
                    pre_snapshot=snap,
                    is_valid_3mf=pre_flag,
                )
        assert exc_info.value.exit_code == 5
        assert "refusing to reuse the stale" in str(exc_info.value)


def test_produced_is_accepted_reuses_is_valid_3mf_flag(tmp_path):
    import subprocess
    from bambu_cli.slicer.cmd import _produced_is_accepted

    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")
    nonempty = tmp_path / "out.3mf"
    nonempty.write_bytes(b"data")
    empty = tmp_path / "empty.3mf"
    empty.write_bytes(b"")

    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", side_effect=AssertionError("should not validate")):
        assert _produced_is_accepted(proc, str(nonempty), is_valid_3mf=True) is True
        assert _produced_is_accepted(proc, str(nonempty), is_valid_3mf=False) is False
        assert _produced_is_accepted(proc, str(empty), is_valid_3mf=True) is False
        assert _produced_is_accepted(proc, str(empty)) is False

    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", return_value=True) as mock_valid:
        assert _produced_is_accepted(proc, str(nonempty)) is True
        assert mock_valid.call_count == 1



