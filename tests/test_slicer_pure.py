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


def test_convert_step_subprocess_fail(tmp_path):
    step = tmp_path / "a.step"
    step.write_text("solid", encoding="utf-8")
    step_tmp = tmp_path / "step_tmp"
    step_tmp.mkdir()

    def _fail_run(*_args, **_kwargs):
        raise FileNotFoundError("nope")

    path, created = S._convert_step_to_stl(
        str(step),
        which=lambda _name: "/usr/bin/nice" if _name == "nice" else None,
        run=_fail_run,
        mkdtemp=lambda prefix="": str(step_tmp),
    )
    assert (path, created) == (None, False)
    assert not step_tmp.exists()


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
        # An old output is rejected when the run itself reported no failure
        (0, "", False, True, 1024, True, SliceOutcome.STALE_OUTPUT),
        # A failed run is a slicer error whether or not an old output sits there
        (1, "", False, True, 1024, True, SliceOutcome.SLICER_ERROR),
        (1, "glfw error", False, True, 1024, True, SliceOutcome.SLICER_ERROR),
        (0, "[error] Could not slice geometry", False, True, 1024, True, SliceOutcome.SLICER_ERROR),
        (0, "[error] Could not slice geometry", True, True, 1024, True, SliceOutcome.SLICER_ERROR),
        (0, "[error]   init opengl failed! skip thumbnail generating", False, True, 1024, True, SliceOutcome.STALE_OUTPUT),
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
    # A package with only a model was not sliced: no plate G-code, so not a result.
    assert S._is_valid_sliced_3mf(str(path)) is False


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

    win_home = r"C:\Users\user"
    monkeypatch.setattr(os.path, "expanduser", lambda p: win_home if p == "~" else p)
    monkeypatch.setattr(os, "sep", "\\")

    assert _sanitize_slicer_line(rf"cannot open {win_home}\secret\model.stl") == r"cannot open ~/secret\model.stl"
    assert _sanitize_slicer_line(f"cannot open {win_home}/secret/model.stl") == "cannot open ~/secret/model.stl"
    assert _sanitize_slicer_line("cannot open C:/Users/user/secret/model.stl") == "cannot open ~/secret/model.stl"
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


@pytest.mark.parametrize(
    "overrides",
    [
        {"copies": 0},
        {"copies": 1001},
        {"copies": True},
        {"copies": False},
        {"copies": 1.5},
        {"copies": "2"},
        {"infill": True},
        {"infill": 15.5},
        {"nozzle_temp": 220.5},
        {"nozzle_temp": True},
        {"bed_temp": False},
        {"bed_temp": 60.5},
        {"threads": True},
        {"threads": 1.5},
        {"walls": True},
        {"top_layers": 1.5},
        {"bottom_layers": False},
        {"accel_wall": True},
        {"accel_travel": 100.5},
    ],
)
def test_validate_slice_options_rejects_invalid_copies_and_non_ints(overrides):
    base = {"copies": 1, "infill": 15, "nozzle_temp": 220, "bed_temp": 60, "wall_type": None}
    base.update(overrides)
    err = S._validate_slice_options(Namespace(**base))
    assert err is not None


def test_validate_slice_options_accepts_valid_int_bounds():
    for copies in (1, 1000):
        args = Namespace(
            copies=copies,
            infill=15,
            nozzle_temp=220,
            bed_temp=60,
            wall_type=None,
            threads=2,
            walls=3,
            top_layers=4,
            bottom_layers=4,
            accel_wall=5000,
        )
        assert S._validate_slice_options(args) is None


# --- Wave 5 safety mutation coverage: slicer/options.py & slicer/output.py ----


def test_setting_catalog_filters_scripts_and_handles_missing_dirs(tmp_path):
    from bambu_cli.slicer import options as slicer_options

    slicer_options._known_setting_keys.cache_clear()
    try:
        empty = tmp_path / "missing_dir"
        assert S.setting_catalog(str(empty)) == {"process": {}, "filament": {}}

        proc_dir = tmp_path / "process"
        fil_dir = tmp_path / "filament"
        nested_fil = fil_dir / "z_sub"
        proc_dir.mkdir()
        nested_fil.mkdir(parents=True)

        (proc_dir / "01_base.json").write_text(
            json.dumps(
                {
                    "name": "base",
                    "type": "process",
                    "inherits": "parent",
                    "include": ["inc"],
                    "from": "system",
                    "setting_id": "P1",
                    "instantiation": "true",
                    "version": "1",
                    "compatible_printers": ["P1S"],
                    "compatible_printers_condition": "true",
                    "compatible_prints": [],
                    "compatible_prints_condition": "true",
                    "wall_loops": "2",
                    "sparse_infill_density": "15%",
                    "post_process": ["python foo.py"],
                    "layer_change_gcode": "G92 E0",
                }
            ),
            encoding="utf-8",
        )
        (proc_dir / "02_bad.json").write_text("{not json", encoding="utf-8")
        (proc_dir / "03_list.json").write_text("[]", encoding="utf-8")

        (fil_dir / "base.json").write_text(
            json.dumps(
                {
                    "name": "base_fil",
                    "nozzle_temperature": ["220"],
                    "filament_start_gcode": "; start",
                }
            ),
            encoding="utf-8",
        )
        (nested_fil / "pla.json").write_text(
            json.dumps(
                {
                    "name": "pla",
                    "filament_flow_ratio": ["0.98"],
                    "nozzle_temperature": ["230"],
                }
            ),
            encoding="utf-8",
        )

        catalog = S.setting_catalog(str(tmp_path))
        assert set(catalog) == {"process", "filament"}
        assert catalog["process"] == {"wall_loops": "2", "sparse_infill_density": "15%"}
        assert "post_process" not in catalog["process"]
        assert "layer_change_gcode" not in catalog["process"]
        assert "compatible_printers" not in catalog["process"]
        assert catalog["filament"]["nozzle_temperature"] == ["220"]
        assert catalog["filament"]["filament_flow_ratio"] == ["0.98"]
        assert "filament_start_gcode" not in catalog["filament"]
    finally:
        slicer_options._known_setting_keys.cache_clear()


def test_generic_section_overrides_edges():
    from bambu_cli.slicer import options as slicer_options

    args = Namespace(
        settings_json=json.dumps(
            {
                "process": {"  wall_loops  ": 4, "": "ignored", "   ": "ignored", "brim": True},
                "filament": {"nozzle_temperature": [220, 225], "custom": "raw"},
            }
        ),
        set_process=["wall_loops=6", "k=a=b"],
        set_filament=["custom=override"],
    )
    assert slicer_options._generic_section_overrides(args, "process") == {
        "wall_loops": "6",
        "brim": "true",
        "k": "a=b",
    }
    assert slicer_options._generic_section_overrides(args, "filament") == {
        "nozzle_temperature": "[220, 225]",
        "custom": "override",
    }
    # Non-dict JSON payloads/sections degrade safely.
    assert slicer_options._generic_section_overrides(Namespace(settings_json="[]"), "process") == {}
    assert slicer_options._generic_section_overrides(Namespace(settings_json='{"process": []}'), "process") == {}


def test_machine_key_problem_builtin_profile_and_filament_hint(tmp_path):
    from bambu_cli.slicer import options as slicer_options

    slicer_options._known_setting_keys.cache_clear()
    try:
        (tmp_path / "machine").mkdir()
        (tmp_path / "process").mkdir()
        (tmp_path / "filament").mkdir()
        (tmp_path / "machine" / "m.json").write_text(
            json.dumps(
                {
                    "bed_custom_model": "mesh.stl",
                    "shared_key": "1",
                    "z_hop": "0.4",
                }
            ),
            encoding="utf-8",
        )
        (tmp_path / "process" / "p.json").write_text(json.dumps({"shared_key": "2"}), encoding="utf-8")
        (tmp_path / "filament" / "f.json").write_text(json.dumps({"filament_z_hop": ["0.6"]}), encoding="utf-8")

        # Built-in keys and machine_* prefix are refused even with empty profiles_dir.
        for key in ("nozzle_diameter", "printable_area", "gcode_flavor", "machine_max_speed_x"):
            msg = slicer_options._machine_key_problem(key, "process", "")
            assert msg is not None and "printer (machine) setting" in msg

        # Profile-discovered machine key refused, with filament_* hint when available.
        msg_hint = slicer_options._machine_key_problem("z_hop", "process", str(tmp_path))
        assert msg_hint is not None and "--set-filament filament_z_hop=..." in msg_hint

        # Profile-discovered machine key without filament counterpart.
        msg_plain = slicer_options._machine_key_problem("bed_custom_model", "process", str(tmp_path))
        assert msg_plain is not None and "--set-filament" not in msg_plain

        # Key present in both machine and the target kind is allowed.
        assert slicer_options._machine_key_problem("shared_key", "process", str(tmp_path)) is None
        assert slicer_options._machine_key_problem("wall_loops", "process", str(tmp_path)) is None
    finally:
        slicer_options._known_setting_keys.cache_clear()


@pytest.mark.parametrize(
    ("section", "key", "value", "should_fail", "expected_fragment"),
    [
        # Script / G-code keys
        ("set_filament", "filament_start_gcode", "M104 S399", True, "G-code and post-processing"),
        ("set_process", "POST_PROCESS", "/bin/sh", True, "G-code and post-processing"),
        ("settings_json_process", "layer_change_gcode", "G28", True, "G-code and post-processing"),
        # Machine keys
        ("set_process", "nozzle_diameter", "0.6", True, "printer (machine) setting"),
        ("set_filament", "printable_area", "0x0", True, "printer (machine) setting"),
        ("set_process", "machine_firmware", "x", True, "printer (machine) setting"),
        # Nozzle temperatures: bounds 0..350
        ("set_filament", "nozzle_temperature", "0", False, None),
        ("set_filament", "nozzle_temperature", "350", False, None),
        ("set_filament", "nozzle_temperature", "[250]", False, None),
        ("set_filament", "nozzle_temperature", "-1", True, "nozzle temperature override"),
        ("set_filament", "nozzle_temperature", "351", True, "nozzle temperature override"),
        ("set_filament", "nozzle_temperature_initial_layer", "[220, 351]", True, "nozzle temperature override"),
        ("set_process", "nozzle_temperature_initial_layer", "220,355", True, "nozzle temperature override"),
        # Standby delta: an offset to a temperature that is not known here, so only -350..0
        ("set_filament", "standby_temperature_delta", "-350", False, None),
        ("set_filament", "standby_temperature_delta", "-5", False, None),
        ("set_filament", "standby_temperature_delta", "0", False, None),
        ("set_filament", "standby_temperature_delta", "1", True, "nozzle temperature override"),
        ("set_filament", "standby_temperature_delta", "350", True, "nozzle temperature override"),
        ("set_filament", "standby_temperature_delta", "-351", True, "nozzle temperature override"),
        ("set_filament", "standby_temperature_delta", "351", True, "nozzle temperature override"),
        ("set_process", "some_bed_temperature_delta", "10", True, "nozzle temperature override"),
        # Bed plate temperatures: bounds 0..150
        ("set_filament", "hot_plate_temp", "0", False, None),
        ("set_filament", "hot_plate_temp", "150", False, None),
        ("set_filament", "hot_plate_temp", "-1", True, "bed temperature override"),
        ("set_filament", "hot_plate_temp", "151", True, "bed temperature override"),
        ("set_filament", "textured_plate_temp", "151", True, "bed temperature override"),
        ("set_filament", "textured_plate_temp_initial_layer", "151", True, "bed temperature override"),
        ("set_filament", "cool_plate_temp", "151", True, "bed temperature override"),
        ("set_filament", "cool_plate_temp_initial_layer", "151", True, "bed temperature override"),
        ("set_filament", "eng_plate_temp", "151", True, "bed temperature override"),
        ("set_filament", "eng_plate_temp_initial_layer", "151", True, "bed temperature override"),
        ("set_filament", "supertack_plate_temp", "150", False, None),
        ("set_filament", "supertack_plate_temp", "151", True, "bed temperature override"),
        ("set_filament", "first_layer_bed_temperature", "151", True, "bed temperature override"),
        # Chamber temperatures: bounds 0..65
        ("set_filament", "chamber_temperature", "0", False, None),
        ("set_filament", "chamber_temperature", "65", False, None),
        ("set_filament", "chamber_temperature", "[65]", False, None),
        ("set_filament", "chamber_temperature", "-1", True, "chamber temperature override"),
        ("set_filament", "chamber_temperature", "66", True, "chamber temperature override"),
        ("set_filament", "chamber_temp_initial_layer", "66", True, "chamber temperature override"),
        ("set_process", "chamber_temperatures", "66", True, "chamber temperature override"),
        # Non-numeric / non-plain temperature values (fail closed)
        ("settings_json_filament", "nozzle_temperature", True, True, "must be a number"),
        ("settings_json_filament", "nozzle_temperature", [False], True, "must be a number"),
        ("settings_json_filament", "nozzle_temperature", float("nan"), True, "outside the safe range"),
        ("settings_json_filament", "nozzle_temperature", float("inf"), True, "outside the safe range"),
        ("set_filament", "nozzle_temperature", "nan", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "inf", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "-inf", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "1e2", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "3_5_0", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "[]", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "{}", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "[['220']]", True, "must be a number"),
        ("set_filament", "nozzle_temperature", "\uff12\uff12\uff10", True, "must be a number"),
    ],
)
def test_override_safety_problem_matrix(section, key, value, should_fail, expected_fragment):
    from bambu_cli.context import RuntimeContext, Settings, get_current, set_current
    from bambu_cli.slicer import options as slicer_options

    kwargs: dict[str, object] = {"set_process": None, "set_filament": None, "settings_json": None}
    if section == "set_process":
        kwargs["set_process"] = [f"{key}={value}"]
    elif section == "set_filament":
        kwargs["set_filament"] = [f"{key}={value}"]
    elif section == "settings_json_process":
        kwargs["settings_json"] = json.dumps({"process": {key: value}})
    elif section == "settings_json_filament":
        kwargs["settings_json"] = json.dumps({"filament": {key: value}})

    prev_ctx = get_current()
    set_current(RuntimeContext(settings=Settings(profiles_dir="")))
    try:
        problem = slicer_options._override_safety_problem(Namespace(**kwargs))
    finally:
        set_current(prev_ctx)
    if should_fail:
        assert problem is not None and expected_fragment in problem
    else:
        assert problem is None


def test_override_safety_problem_handles_packed_profiles_error():
    from bambu_cli.context import RuntimeContext, Settings, get_current, set_current
    from bambu_cli.slicer import options as slicer_options

    prev_ctx = get_current()
    set_current(RuntimeContext(settings=Settings(profiles_dir="/tmp/fake_opc_dir")))
    try:
        with patch(
            "bambu_cli.slicer.packed_profiles.resolve_profiles_dir",
            side_effect=BambuError("unreadable opc"),
        ):
            # Built-in machine key is still refused when resolve_profiles_dir raises BambuError.
            err = slicer_options._override_safety_problem(Namespace(set_process=["nozzle_diameter=0.4"]))
            assert err is not None and "printer (machine) setting" in err
            # Normal override passes.
            assert slicer_options._override_safety_problem(Namespace(set_process=["wall_loops=4"])) is None
    finally:
        set_current(prev_ctx)


@pytest.mark.parametrize(
    ("overrides", "expected_fragment"),
    [
        ({"copies": -1}, "--copies"),
        ({"infill": -1}, "--infill"),
        ({"nozzle_temp": -1}, "--nozzle-temp"),
        ({"bed_temp": 151}, "--bed-temp"),
        ({"wall_type": "invalid"}, "--wall-type"),
        ({"layer_height": 0}, "--layer-height"),
        ({"layer_height": 1.01}, "--layer-height"),
        ({"layer_height": True}, "--layer-height"),
        ({"layer_height": float("nan")}, "--layer-height"),
        ({"layer_height": float("inf")}, "--layer-height"),
        ({"brim": -0.1}, "--brim"),
        ({"brim": True}, "--brim"),
        ({"brim": float("nan")}, "--brim"),
        ({"speed": -1}, "--speed"),
        ({"speed": True}, "--speed"),
        ({"speed": float("inf")}, "--speed"),
        ({"first_layer_height": 0}, "--first-layer-height"),
        ({"first_layer_height": 1.01}, "--first-layer-height"),
        ({"first_layer_height": False}, "--first-layer-height"),
        ({"first_layer_height": float("nan")}, "--first-layer-height"),
        ({"support_threshold": -0.1}, "--support-threshold"),
        ({"support_threshold": 90.1}, "--support-threshold"),
        ({"support_threshold": True}, "--support-threshold"),
        ({"support_threshold": float("inf")}, "--support-threshold"),
        ({"fan_speed": -1}, "--fan-speed"),
        ({"fan_speed": 100.1}, "--fan-speed"),
        ({"fan_speed": True}, "--fan-speed"),
        ({"fan_speed": float("nan")}, "--fan-speed"),
        ({"flow_ratio": 0}, "--flow-ratio"),
        ({"flow_ratio": 2.01}, "--flow-ratio"),
        ({"flow_ratio": True}, "--flow-ratio"),
        ({"flow_ratio": float("inf")}, "--flow-ratio"),
        ({"support_interface_density": -1}, "--support-interface-density"),
        ({"support_interface_density": 100.1}, "--support-interface-density"),
        ({"support_interface_density": True}, "--support-interface-density"),
        ({"support_interface_density": float("nan")}, "--support-interface-density"),
        ({"threads": 0}, "--threads"),
        ({"walls": -1}, "--walls"),
        ({"top_layers": -1}, "--top-layers"),
        ({"bottom_layers": -1}, "--bottom-layers"),
        ({"accel_wall": 0}, "--accel-wall"),
        ({"accel_wall_outer": 0}, "--accel-wall-outer"),
        ({"accel_infill": 0}, "--accel-infill"),
        ({"accel_travel": 0}, "--accel-travel"),
        ({"accel_first_layer": 0}, "--accel-first-layer"),
        ({"set_filament": ["badentry"]}, "--set-filament"),
        ({"set_process": ["=val"]}, "empty setting name"),
        ({"settings_json": "[]"}, "must be a JSON object"),
        ({"settings_json": '{"process": []}'}, "'process' must be an object"),
        ({"settings_json": '{"filament": "x"}'}, "'filament' must be an object"),
        ({"settings_json": '{"process": {"  ": "1"}}'}, "empty setting name"),
        ({"settings_json": '{"filament": {"": "1"}}'}, "empty setting name"),
    ],
)
def test_validate_slice_options_rejects_all_invalid_branches(overrides, expected_fragment):
    err = S._validate_slice_options(_base_slice_args(**overrides))
    assert err is not None and expected_fragment in err


def test_validate_slice_options_accepts_all_valid_boundaries():
    for wall_type in (None, "normal", "classic", "archaic"):
        args = _base_slice_args(
            wall_type=wall_type,
            layer_height=1.0,
            first_layer_height=0.01,
            brim=0,
            speed=0.1,
            support_threshold=90,
            fan_speed=100,
            flow_ratio=2.0,
            support_interface_density=0,
            threads=1,
            walls=0,
            top_layers=0,
            bottom_layers=0,
            accel_wall=1,
            accel_wall_outer=1,
            accel_infill=1,
            accel_travel=1,
            accel_first_layer=1,
            seam_position="aligned",
            ironing="top",
            pattern="gyroid",
        )
        assert S._validate_slice_options(args) is None


def test_validate_sliced_3mf_plates_heaters_crc_and_budget(tmp_path, monkeypatch):
    import zipfile
    from bambu_cli.slicer import output as slicer_output

    # Multi-plate safe 3MF (including backslash normalization and sorted plates).
    safe_3mf = tmp_path / "safe.3mf"
    with zipfile.ZipFile(safe_3mf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/plate_3.gcode", "G28\nM104 S220\nM140 S60\n")
        zf.writestr("Metadata\\plate_1.gcode", "M109 S240\nM190 S80\n")
    res = slicer_output._validate_sliced_3mf(str(safe_3mf))
    assert res.valid is True
    assert res.plates == (1, 3)
    assert res.heater_summary is not None
    assert res.heater_summary.problem is None
    assert res.heater_summary.peak_nozzle_c == 240.0
    assert res.heater_summary.peak_bed_c == 80.0
    assert res.heater_summary.peaks_readable is True

    # Unsafe G-code heater limits inside .3mf are captured on heater_summary.problem.
    hot_3mf = tmp_path / "hot.3mf"
    with zipfile.ZipFile(hot_3mf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_1.gcode", "G28\nM104 S400\nM140 S200\n")
    hot_res = slicer_output._validate_sliced_3mf(str(hot_3mf))
    assert hot_res.valid is True
    assert hot_res.plates == (1,)
    assert hot_res.heater_summary is not None
    assert hot_res.heater_summary.problem is not None and "400" in hot_res.heater_summary.problem
    assert hot_res.heater_summary.peak_nozzle_c == 400.0

    # Budget limit exceeded across gcode members marks peaks unreadable and records problem.
    big_3mf = tmp_path / "budget.3mf"
    with zipfile.ZipFile(big_3mf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_1.gcode", "G28\n" + ("G1 X1 Y1\n" * 20))
        zf.writestr("Metadata/plate_2.gcode", "G28\n")
    monkeypatch.setattr(slicer_output, "MAX_GCODE_MEMBER_BYTES", 32)
    budget_res = slicer_output._validate_sliced_3mf(str(big_3mf))
    assert budget_res.valid is True
    assert budget_res.heater_summary is not None
    assert budget_res.heater_summary.peaks_readable is False
    assert budget_res.heater_summary.peak_nozzle_c is None
    assert budget_res.heater_summary.problem is not None

    # Directory path is rejected cleanly.
    assert slicer_output._validate_sliced_3mf(str(tmp_path)).valid is False


def test_finalize_slice_benign_gl_warning_json_and_slice_result_fields(tmp_path, capsys):
    import subprocess
    import zipfile
    from bambu_cli.slicer import output as slicer_output

    out_path = tmp_path / "cube_sliced.3mf"
    with zipfile.ZipFile(out_path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_2.gcode", "G28\nM104 S215\nM140 S55\n")

    proc = subprocess.CompletedProcess(["orca"], 1, stdout="glfw init failed\n", stderr="")
    orientation = {
        "mode": "auto",
        "changed": True,
        "turned": "90° about X",
        "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]],
        "face": 1,
        "rotations": [],
        "height_mm": 20.0,
        "size_mm": [20.0, 20.0, 20.0],
        "bed_contact_mm2": 400.0,
        "overhang_mm2": 0.0,
        "stable": True,
    }
    args = Namespace(file="cube.step", json=True)
    with patch("bambu_cli.slicer.output.logger") as mock_logger:
        res = S._finalize_slice(
            proc,
            str(out_path),
            args,
            "cube.step",
            True,
            orientation=orientation,
            quality="standard",
            layer_height="0.20mm",
            process_profile="0.20mm Standard @BBL P1S",
            filament_profile="Bambu PLA Basic @BBL P1S",
        )

    mock_logger.warning.assert_called_once()
    assert isinstance(res, S.SliceResult)
    assert res == str(out_path)
    assert res.orientation == orientation
    assert res.quality == "standard"
    assert res.layer_height == "0.20mm"
    assert res.process_profile == "0.20mm Standard @BBL P1S"
    assert res.filament_profile == "Bambu PLA Basic @BBL P1S"
    assert res.plates == (2,)
    assert res.heater_summary is not None
    assert res.heater_summary.peak_nozzle_c == 215.0
    assert res.heater_summary.peak_bed_c == 55.0
    assert res.file_fingerprint is not None

    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "sliced"
    assert payload["command"] == "slice"
    assert payload["step_converted"] is True
    assert payload["filename"] == "cube_sliced.3mf"
    assert payload["bytes"] == out_path.stat().st_size
    assert payload["quality"] == "standard"
    assert payload["layer_height"] == "0.20mm"
    assert payload["process_profile"] == "0.20mm Standard @BBL P1S"
    assert payload["filament_profile"] == "Bambu PLA Basic @BBL P1S"
    assert payload["orientation"]["mode"] == "auto"


def test_finalize_slice_none_process_and_explicit_validation(tmp_path):
    from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
    from bambu_cli.errors import FileError, SliceError
    from bambu_cli.slicer import output as slicer_output

    # result=None and no diagnostics -> SliceError without slicer_output, RC=-1.
    with pytest.raises(SliceError) as exc_info:
        S._finalize_slice(None, str(tmp_path / "missing.3mf"), Namespace(file="m.stl"), "m.stl", False)
    assert exc_info.value.exit_code == EXIT_COMMAND_ERROR
    assert exc_info.value.extra["returncode"] == -1
    assert "slicer_output" not in exc_info.value.extra

    # Explicit validation=invalid deletes output and raises FileError without calling _validate_3mf_for_slice.
    bad = tmp_path / "bad_val.3mf"
    bad.write_bytes(b"placeholder")
    proc = __import__("subprocess").CompletedProcess(["orca"], 0, stdout="", stderr="")
    with patch("bambu_cli.slicer.output._validate_3mf_for_slice", side_effect=AssertionError("should not validate")):
        with pytest.raises(FileError) as ferr:
            S._finalize_slice(
                proc,
                str(bad),
                Namespace(file="m.stl"),
                "m.stl",
                False,
                validation=slicer_output._Sliced3mfValidation(valid=False),
            )
    assert ferr.value.exit_code == EXIT_FILE_ERROR
    assert not bad.exists()


def test_resolve_3mf_validation_all_branches(tmp_path):
    from bambu_cli.gcode_limits import HeaterSummary
    from bambu_cli.slicer import output as slicer_output

    outpath = str(tmp_path / "out.3mf")
    valid_meta = slicer_output._Sliced3mfValidation(
        valid=True,
        plates=(1,),
        heater_summary=HeaterSummary(peak_nozzle_c=210.0, peak_bed_c=60.0),
    )
    invalid_meta = slicer_output._Sliced3mfValidation(valid=False)

    # Missing, empty, or stale output skips validation even if validation/is_valid_3mf are passed.
    with patch("bambu_cli.slicer.output._validate_3mf_for_slice", side_effect=AssertionError("must not validate")):
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=False, file_size=100, fresh=True, validation=valid_meta, is_valid_3mf=True
        ) == (False, None)
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=0, fresh=True, validation=valid_meta, is_valid_3mf=True
        ) == (False, None)
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=False, validation=valid_meta, is_valid_3mf=True
        ) == (False, None)

        # Provided validation with is_valid_3mf=None uses validation.valid.
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=True, validation=valid_meta, is_valid_3mf=None
        ) == (True, valid_meta)
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=True, validation=invalid_meta, is_valid_3mf=None
        ) == (False, invalid_meta)

        # Explicit is_valid_3mf overrides validation.valid while keeping validation object.
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=True, validation=valid_meta, is_valid_3mf=False
        ) == (False, valid_meta)

        # validation=None with explicit is_valid_3mf skips _validate_3mf_for_slice.
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=True, validation=None, is_valid_3mf=True
        ) == (True, None)
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=True, validation=None, is_valid_3mf=False
        ) == (False, None)

    # Both validation=None and is_valid_3mf=None invoke _validate_3mf_for_slice once.
    with patch("bambu_cli.slicer.output._validate_3mf_for_slice", return_value=valid_meta) as mock_val:
        assert slicer_output._resolve_3mf_validation(
            outpath, file_exists=True, file_size=100, fresh=True, validation=None, is_valid_3mf=None
        ) == (True, valid_meta)
        mock_val.assert_called_once_with(outpath)


def test_build_slice_failure_all_outcomes(tmp_path):
    from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_FILE_ERROR
    from bambu_cli.errors import FileError, SliceError
    from bambu_cli.slicer import output as slicer_output

    outpath = str(tmp_path / "model.3mf")
    filepath = str(tmp_path / "model.stl")

    stale = slicer_output._build_slice_failure(
        S.SliceOutcome.STALE_OUTPUT,
        outpath=outpath,
        filepath=filepath,
        returncode=0,
        file_size=42,
        stdout_stderr="",
    )
    assert stale.exc_cls is SliceError
    assert stale.exit_code == EXIT_COMMAND_ERROR
    assert "refusing to reuse the stale" in stale.message
    assert stale.extra == {"file": filepath, "output": outpath, "returncode": 0}
    assert stale.remove_partial is False
    assert stale.diagnostic_lines == []
    assert stale.logged is False

    empty = slicer_output._build_slice_failure(
        S.SliceOutcome.EMPTY_OUTPUT,
        outpath=outpath,
        filepath=filepath,
        returncode=0,
        file_size=0,
        stdout_stderr="",
    )
    assert empty.exc_cls is FileError
    assert empty.exit_code == EXIT_FILE_ERROR
    assert "empty output file" in empty.message
    assert empty.extra == {"file": filepath, "output": outpath, "bytes": 0}
    assert empty.remove_partial is True
    assert empty.diagnostic_lines == []
    assert empty.logged is False

    corrupt = slicer_output._build_slice_failure(
        S.SliceOutcome.CORRUPT_3MF,
        outpath=outpath,
        filepath=filepath,
        returncode=0,
        file_size=123,
        stdout_stderr="",
    )
    assert corrupt.exc_cls is FileError
    assert corrupt.exit_code == EXIT_FILE_ERROR
    assert "corrupt or incomplete .3mf" in corrupt.message
    assert corrupt.extra == {"file": filepath, "output": outpath, "bytes": 123}
    assert corrupt.remove_partial is True
    assert corrupt.diagnostic_lines == []
    assert corrupt.logged is False

    # SLICER_ERROR with RC=-1 and no diagnostics omits slicer_output from extra.
    err_none = slicer_output._build_slice_failure(
        S.SliceOutcome.SLICER_ERROR,
        outpath=outpath,
        filepath=filepath,
        returncode=-1,
        file_size=0,
        stdout_stderr="",
    )
    assert err_none.exc_cls is SliceError
    assert err_none.exit_code == EXIT_COMMAND_ERROR
    assert err_none.message == "Slicing failed (RC=-1)"
    assert err_none.extra == {"file": filepath, "output": outpath, "returncode": -1}
    assert "slicer_output" not in err_none.extra
    assert err_none.remove_partial is False
    assert err_none.diagnostic_lines == []
    assert err_none.logged is True

    # SLICER_ERROR with unmatched tail truncates to 10 lines and populates slicer_output.
    tail_blob = "\n".join(f"unmatched line {i}" for i in range(1, 15))
    err_tail = slicer_output._build_slice_failure(
        S.SliceOutcome.SLICER_ERROR,
        outpath=outpath,
        filepath=filepath,
        returncode=2,
        file_size=0,
        stdout_stderr=tail_blob,
    )
    assert err_tail.message == "Slicing failed (RC=2)"
    assert len(err_tail.diagnostic_lines) == 10
    assert err_tail.diagnostic_lines[0] == "unmatched line 5"
    assert err_tail.diagnostic_lines[-1] == "unmatched line 14"
    assert err_tail.extra["slicer_output"] == err_tail.diagnostic_lines
    assert err_tail.extra["returncode"] == 2

    with pytest.raises(ValueError, match="Expected a failure outcome"):
        slicer_output._build_slice_failure(
            S.SliceOutcome.SUCCESS,
            outpath=outpath,
            filepath=filepath,
            returncode=0,
            file_size=10,
            stdout_stderr="",
        )


def test_build_slice_contract_all_fields_and_orientation(tmp_path):
    from bambu_cli.contracts import Orientation, Slice
    from bambu_cli.slicer import output as slicer_output

    outpath = str(tmp_path / "nested" / "cube_sliced.3mf")
    filepath = str(tmp_path / "cube.step")
    orientation_summary = {
        "mode": "auto",
        "changed": True,
        "turned": "90° about X",
        "rotation": [[1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]],
        "face": 1,
        "rotations": [],
        "height_mm": 20.0,
        "size_mm": [20.0, 20.0, 20.0],
        "bed_contact_mm2": 400.0,
        "overhang_mm2": 0.0,
        "stable": True,
    }

    contract = slicer_output._build_slice_contract(
        filepath=filepath,
        outpath=outpath,
        file_size=4096,
        step_converted=True,
        orientation=orientation_summary,
        quality="fine",
        layer_height="0.12mm",
        process_profile="0.12mm Fine @BBL P1S",
        filament_profile="Bambu PLA Basic @BBL P1S",
    )
    assert isinstance(contract, Slice)
    assert contract.status == "sliced"
    assert contract.command == "slice"
    assert contract.file == filepath
    assert contract.path == outpath
    assert contract.filename == "cube_sliced.3mf"
    assert contract.bytes == 4096
    assert contract.step_converted is True
    assert isinstance(contract.orientation, Orientation)
    assert contract.orientation.mode == "auto"
    assert contract.orientation.changed is True
    assert contract.quality == "fine"
    assert contract.layer_height == "0.12mm"
    assert contract.process_profile == "0.12mm Fine @BBL P1S"
    assert contract.filament_profile == "Bambu PLA Basic @BBL P1S"

    contract_no_orient = slicer_output._build_slice_contract(
        filepath=filepath,
        outpath=outpath,
        file_size=1024,
        step_converted=False,
    )
    assert contract_no_orient.orientation is None
    assert contract_no_orient.step_converted is False
    assert contract_no_orient.quality is None
    assert contract_no_orient.layer_height is None
    assert contract_no_orient.process_profile is None
    assert contract_no_orient.filament_profile is None


def test_build_slice_result_validation_gating(tmp_path):
    from bambu_cli.gcode_limits import FileFingerprint, HeaterSummary
    from bambu_cli.slicer import output as slicer_output

    outpath = str(tmp_path / "cube.3mf")
    summary = HeaterSummary(peak_nozzle_c=220.0, peak_bed_c=60.0)
    fp = FileFingerprint(realpath=outpath, st_dev=1, st_ino=2, st_size=10, st_mtime_ns=3)

    # Valid with heater_summary propagates plates and heater_summary.
    res_valid = slicer_output._build_slice_result(
        outpath,
        orientation={"mode": "keep", "changed": False},
        quality="standard",
        layer_height="0.20mm",
        process_profile="0.20mm Standard @BBL P1S",
        filament_profile="Bambu PLA Basic @BBL P1S",
        validation=slicer_output._Sliced3mfValidation(valid=True, plates=(1, 2), heater_summary=summary),
        file_fingerprint=fp,
    )
    assert isinstance(res_valid, S.SliceResult)
    assert res_valid == outpath
    assert res_valid.plates == (1, 2)
    assert res_valid.heater_summary is summary
    assert res_valid.file_fingerprint is fp
    assert res_valid.quality == "standard"
    assert res_valid.layer_height == "0.20mm"
    assert res_valid.process_profile == "0.20mm Standard @BBL P1S"
    assert res_valid.filament_profile == "Bambu PLA Basic @BBL P1S"

    # Valid without heater_summary leaves plates and heater_summary as None.
    res_no_heaters = slicer_output._build_slice_result(
        outpath,
        validation=slicer_output._Sliced3mfValidation(valid=True, plates=(1,), heater_summary=None),
        file_fingerprint=None,
    )
    assert res_no_heaters.plates is None
    assert res_no_heaters.heater_summary is None
    assert res_no_heaters.file_fingerprint is None

    # Invalid validation even with heater_summary leaves plates and heater_summary as None.
    res_invalid = slicer_output._build_slice_result(
        outpath,
        validation=slicer_output._Sliced3mfValidation(valid=False, plates=(1,), heater_summary=summary),
    )
    assert res_invalid.plates is None
    assert res_invalid.heater_summary is None

    # validation=None leaves plates and heater_summary as None.
    res_none = slicer_output._build_slice_result(outpath, validation=None)
    assert res_none.plates is None
    assert res_none.heater_summary is None


def test_finalize_slice_success_json_and_human_and_validation_propagation(tmp_path, capsys):
    import subprocess
    import zipfile
    from bambu_cli.gcode_limits import HeaterSummary
    from bambu_cli.slicer import output as slicer_output

    out_path = tmp_path / "model_sliced.3mf"
    with zipfile.ZipFile(out_path, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_1.gcode", "G28\nM104 S205\nM140 S60\n")

    proc = subprocess.CompletedProcess(["orca"], 0, stdout="", stderr="")

    # SUCCESS with json=False emits no stdout and logs info without warning.
    with patch("bambu_cli.slicer.output.logger") as mock_logger:
        res_human = S._finalize_slice(
            proc,
            str(out_path),
            Namespace(file="model.stl", json=False),
            "model.stl",
            False,
            quality="standard",
            layer_height="0.20mm",
        )
    assert capsys.readouterr().out == ""
    mock_logger.warning.assert_not_called()
    mock_logger.info.assert_called_once()
    assert res_human == str(out_path)
    assert res_human.plates == (1,)
    assert res_human.heater_summary is not None
    assert res_human.heater_summary.peak_nozzle_c == 205.0
    assert res_human.file_fingerprint is not None

    # SUCCESS with json=True and step_converted=True emits JSON and propagates explicit validation.
    explicit_val = slicer_output._Sliced3mfValidation(
        valid=True,
        plates=(1, 4),
        heater_summary=HeaterSummary(peak_nozzle_c=230.0, peak_bed_c=70.0),
    )
    with patch("bambu_cli.slicer.output.logger") as mock_logger:
        res_json = S._finalize_slice(
            proc,
            str(out_path),
            Namespace(file="model.step", json=True),
            "model.step",
            True,
            validation=explicit_val,
        )
    mock_logger.warning.assert_not_called()
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "sliced"
    assert payload["step_converted"] is True
    assert payload["filename"] == "model_sliced.3mf"
    assert res_json.plates == (1, 4)
    assert res_json.heater_summary is explicit_val.heater_summary
    assert res_json.file_fingerprint is not None

    # Valid validation with heater_summary=None leaves fingerprint/plates/heaters as None.
    no_heater_val = slicer_output._Sliced3mfValidation(valid=True, plates=(1,), heater_summary=None)
    res_no_heater = S._finalize_slice(
        proc,
        str(out_path),
        Namespace(file="model.stl", json=False),
        "model.stl",
        False,
        validation=no_heater_val,
    )
    assert res_no_heater.plates is None
    assert res_no_heater.heater_summary is None
    assert res_no_heater.file_fingerprint is None


def test_extract_slicer_diagnostics_and_validate_sliced_3mf_edges(tmp_path, monkeypatch):
    import os
    import zipfile
    from bambu_cli.slicer import output as slicer_output

    # max_tail <= 0 returns empty list; blank lines are ignored even before real lines.
    blob = "\n\n   \nline one\nline two\nline three\n"
    assert slicer_output._extract_slicer_diagnostics(blob, max_tail=0) == []
    assert slicer_output._extract_slicer_diagnostics(blob, max_tail=-1) == []
    assert slicer_output._extract_slicer_diagnostics(blob, max_tail=2) == ["line two", "line three"]
    assert slicer_output._extract_slicer_diagnostics(blob, max_tail=10) == ["line one", "line two", "line three"]

    # Matched [error] line that is empty after `] ` is skipped in matched, and alone falls back to tail.
    assert slicer_output._extract_slicer_diagnostics("[error]   \n[error] real error") == ["real error"]
    assert slicer_output._extract_slicer_diagnostics("[error]   \nactual fallback") == ["[error]", "actual fallback"]

    # _sanitize_slicer_line on whitespace-only, control chars, and root home "/".
    assert slicer_output._sanitize_slicer_line("   \t  ") == ""
    assert slicer_output._sanitize_slicer_line("\x1b[31mred\x1b[0m") == "?[31mred?[0m"
    monkeypatch.setattr(os.path, "expanduser", lambda p: "/" if p == "~" else p)
    assert slicer_output._sanitize_slicer_line("/tmp/model.stl") == "/tmp/model.stl"

    # Uppercase .GCODE, multiple problems (first preserved), and unreadable peaks clearing earlier peaks.
    multi_3mf = tmp_path / "multi.3mf"
    with zipfile.ZipFile(multi_3mf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("3D/3dmodel.model", "<model/>")
        zf.writestr("Metadata/plate_1.GCODE", "M104 S410\n")
        zf.writestr("Metadata/plate_2.gcode", "M104 S420\n" + ("G1 X1 " * 20) + "\n")
    monkeypatch.setattr(slicer_output, "MAX_GCODE_MEMBER_BYTES", 32)
    res_multi = slicer_output._validate_sliced_3mf(str(multi_3mf))
    assert res_multi.valid is True
    assert res_multi.heater_summary is not None
    assert res_multi.heater_summary.problem is not None and "410" in res_multi.heater_summary.problem
    assert res_multi.heater_summary.peaks_readable is False
    assert res_multi.heater_summary.peak_nozzle_c is None
    assert res_multi.heater_summary.peak_bed_c is None

    # Overlong line in second member clears peaks_readable even when first member had peaks.
    monkeypatch.undo()
    monkeypatch.setattr("bambu_cli.gcode_limits._CHUNK", 32)
    monkeypatch.setattr("bambu_cli.gcode_limits.MAX_LINE_BYTES", 64)
    longline_3mf = tmp_path / "longline.3mf"
    with zipfile.ZipFile(longline_3mf, "w") as zf:
        zf.writestr("[Content_Types].xml", "<Types/>")
        zf.writestr("Metadata/plate_1.gcode", "M104 S210\nM140 S60\n")
        zf.writestr("Metadata/plate_2.gcode", ("G1 X1 " * 20) + "\n")
    res_long = slicer_output._validate_sliced_3mf(str(longline_3mf))
    assert res_long.valid is True
    assert res_long.heater_summary is not None
    assert res_long.heater_summary.peaks_readable is False
    assert res_long.heater_summary.peak_nozzle_c is None
    assert res_long.heater_summary.peak_bed_c is None
    assert res_long.heater_summary.problem is not None and "too long" in res_long.heater_summary.problem

    # _validate_3mf_for_slice honors patched _is_valid_sliced_3mf.
    with patch("bambu_cli.slicer.output._is_valid_sliced_3mf", return_value=False):
        patched_val = slicer_output._validate_3mf_for_slice(str(longline_3mf))
        assert patched_val == slicer_output._Sliced3mfValidation(valid=False)


def test_run_orcaslicer_clamps_rich_progress_percent(monkeypatch, tmp_path):
    import sys

    from bambu_cli.operation import OperationControl
    from bambu_cli.slicer.orca import _run_orcaslicer

    progress_updates: list[int] = []

    class _FakeProgress:
        def __init__(self, *args, **kwargs):
            self.stopped = False

        def start(self):
            pass

        def add_task(self, *args, **kwargs):
            return 7

        def update(self, task_id, *, completed):
            assert task_id == 7
            progress_updates.append(completed)

        def stop(self):
            self.stopped = True

    import rich.progress

    monkeypatch.setattr(rich.progress, "Progress", _FakeProgress)

    events: list[tuple[str, int | None, str | None]] = []
    ctrl = OperationControl(on_progress=lambda s, p, d: events.append((s, p, d)))
    script = (
        "import sys; sys.stdout.write('Progress 0%\\rSlicing 150%\\nExporting 42%\\nDone 999%\\n'); sys.stdout.flush()"
    )
    res = _run_orcaslicer(
        [sys.executable, "-c", script],
        slicer_timeout=10,
        show_progress=True,
        filepath=str(tmp_path / "cube.stl"),
        control=ctrl,
    )
    assert res.returncode == 0
    assert progress_updates == [0, 100, 42, 100]
    assert all(0 <= val <= 100 for val in progress_updates)
    pct_events = [p for _, p, _ in events if p is not None]
    assert pct_events == [0, 100, 42, 100]


def test_run_orcaslicer_spawn_oserror_propagates_cleanly():
    from bambu_cli.slicer.orca import _run_orcaslicer

    with pytest.raises(OSError):
        _run_orcaslicer(
            ["/nonexistent/orca_slicer_binary_12345"],
            slicer_timeout=5,
            show_progress=False,
            filepath="cube.stl",
        )


@pytest.mark.skipif(__import__("sys").platform == "win32", reason="POSIX process group test")
def test_run_orcaslicer_cancel_and_timeout_when_grandchild_holds_pipe_open(tmp_path):
    import os
    import subprocess
    import sys
    import threading
    import time

    from bambu_cli.operation import OperationCancelled, OperationControl
    from bambu_cli.slicer.orca import _run_orcaslicer

    def _spawn_grandchild_script(pid_file: Path) -> str:
        return (
            "import os, subprocess, sys, time; "
            "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            f"open({str(pid_file)!r}, 'w').write(str(p.pid)); "
            "sys.exit(0)"
        )

    def _wait_pid(pid_file: Path) -> int:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if pid_file.exists():
                text = pid_file.read_text(encoding="utf-8").strip()
                if text:
                    return int(text)
            time.sleep(0.02)
        raise AssertionError("grandchild pid file was not written")

    def _is_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    # 1. Cancel promptly even after leader exited (proc.poll() is not None) and grandchild holds pipe.
    pid_file_cancel = tmp_path / "gc_cancel.pid"
    ctrl = OperationControl()
    gc_pid_holder: list[int] = []

    def _cancel_once_ready() -> None:
        gc_pid_holder.append(_wait_pid(pid_file_cancel))
        time.sleep(0.1)
        ctrl.cancel()

    t = threading.Thread(target=_cancel_once_ready, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(OperationCancelled):
        _run_orcaslicer(
            [sys.executable, "-c", _spawn_grandchild_script(pid_file_cancel)],
            slicer_timeout=15,
            show_progress=False,
            filepath=str(tmp_path / "cube.stl"),
            control=ctrl,
        )
    elapsed = time.monotonic() - started
    t.join(timeout=5)
    assert elapsed < 2.5, f"cancellation blocked too long ({elapsed:.2f}s)"
    time.sleep(0.05)
    assert gc_pid_holder and not _is_alive(gc_pid_holder[0])

    # 2. Timeout promptly and kill grandchild even after leader exited.
    pid_file_timeout = tmp_path / "gc_timeout.pid"
    started_to = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        _run_orcaslicer(
            [sys.executable, "-c", _spawn_grandchild_script(pid_file_timeout)],
            slicer_timeout=0.35,
            show_progress=False,
            filepath=str(tmp_path / "cube.stl"),
        )
    elapsed_to = time.monotonic() - started_to
    assert elapsed_to < 2.5, f"timeout blocked too long ({elapsed_to:.2f}s)"
    gc_pid = _wait_pid(pid_file_timeout)
    time.sleep(0.05)
    assert not _is_alive(gc_pid)


def test_run_orcaslicer_finally_closes_pipes_before_join_and_rekills_on_wait_timeout(monkeypatch):
    import io
    import subprocess
    import threading
    import time

    from bambu_cli.operation import OperationCancelled, OperationControl
    from bambu_cli.slicer import orca as orca_mod

    events: list[str] = []

    class _BlockingStream:
        def __init__(self):
            self._closed = threading.Event()

        def read1(self, _n: int) -> bytes:
            self._closed.wait(timeout=5.0)
            return b""

        def close(self) -> None:
            events.append("close_stdout")
            self._closed.set()

    class _FakeProc:
        def __init__(self, *_a, **_k):
            self.pid = 424242
            self.stdout = _BlockingStream()
            self.stderr = io.BytesIO(b"")
            self.returncode = 0
            self._wait_calls = 0

        def poll(self):
            return 0  # simulates wrapper already exited while pipe stays open

        def kill(self):
            events.append("proc_kill")

        def wait(self, timeout=None):
            self._wait_calls += 1
            events.append(f"wait_{self._wait_calls}_{timeout}")
            if self._wait_calls == 1:
                raise subprocess.TimeoutExpired(["orca"], timeout or 0)
            return 0

    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(orca_mod.subprocess, "Popen", _FakeProc)
    if hasattr(orca_mod.os, "killpg"):
        monkeypatch.setattr(orca_mod.os, "killpg", lambda pid, sig: killpg_calls.append((pid, sig)))

    ctrl = OperationControl()

    def _cancel_soon():
        time.sleep(0.05)
        ctrl.cancel()

    t = threading.Thread(target=_cancel_soon, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(OperationCancelled):
        orca_mod._run_orcaslicer(["orca"], slicer_timeout=10, show_progress=False, filepath="cube.stl", control=ctrl)
    elapsed = time.monotonic() - started
    t.join(timeout=2)

    assert elapsed < 2.0
    assert "close_stdout" in events
    assert "wait_1_2" in events and "wait_2_1" in events
    if orca_mod.sys.platform != "win32":
        assert len(killpg_calls) >= 2
    else:
        assert "proc_kill" in events  # no wrapper processes there, so an exited one is not killed first


def test_build_orcaslicer_cmd_headless_xvfb_threads_and_arrange(monkeypatch, caplog):
    from bambu_cli.slicer import orca as orca_mod

    settings = Namespace(orca_slicer="/usr/bin/orca")
    args_threads = Namespace(threads=4)

    # 1. Linux headless with xvfb-run and nice available
    monkeypatch.setattr(orca_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(orca_mod.sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        orca_mod.shutil, "which", lambda name: f"/usr/bin/{name}" if name in ("xvfb-run", "nice") else None
    )

    cmd = orca_mod._build_orcaslicer_cmd(
        settings,
        args_threads,
        "machine.json",
        "process.json",
        "filament.json",
        "out.3mf",
        "/tmp/work",
        1,
        "project.3mf",
        arrange=True,
    )
    assert cmd[:6] == ["nice", "-n", "10", "xvfb-run", "-a", "-s"]
    assert "-screen 0 1280x1024x24 +extension GLX +render" in cmd
    assert "--threads" in cmd and cmd[cmd.index("--threads") + 1] == "4"
    assert "--arrange" in cmd and cmd[cmd.index("--arrange") + 1] == "1"

    # 2. Linux headless without xvfb-run logs warning and omits wrapper
    monkeypatch.setattr(orca_mod.shutil, "which", lambda _name: None)
    with patch("bambu_cli.slicer.orca.logger") as mock_logger:
        cmd_no_xvfb = orca_mod._build_orcaslicer_cmd(
            settings,
            Namespace(threads=None),
            "machine.json",
            "process.json",
            "filament.json",
            "out.3mf",
            "/tmp/work",
            1,
            "project.3mf",
            arrange=None,
        )
    assert "xvfb-run" not in cmd_no_xvfb
    assert "--threads" not in cmd_no_xvfb
    assert "--arrange" not in cmd_no_xvfb
    mock_logger.warning.assert_called_once()
    assert "No DISPLAY and xvfb-run not found" in mock_logger.warning.call_args[0][0]

    # 3. Linux with DISPLAY set skips xvfb-run even when available
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(orca_mod.shutil, "which", lambda name: f"/usr/bin/{name}")
    cmd_display = orca_mod._build_orcaslicer_cmd(
        settings,
        Namespace(threads=None),
        "machine.json",
        "process.json",
        "filament.json",
        "out.3mf",
        "/tmp/work",
        1,
        "cube.stl",
    )
    assert "xvfb-run" not in cmd_display
    assert cmd_display[:3] == ["nice", "-n", "10"]
    assert "--arrange" in cmd_display


def test_suggest_filaments_edge_cases():
    from bambu_cli.slicer.cmd import _suggest_filaments

    assert _suggest_filaments("", ["Bambu PLA Basic"]) == []
    assert _suggest_filaments("   ", ["Bambu PLA Basic"]) == []
    assert _suggest_filaments("PLA Basic", []) == []

    # Strips "Bambu " prefix for matching while returning full display names
    available = ["Bambu PLA Basic", "Bambu PETG HF", "Generic ABS", "Bambu "]
    assert _suggest_filaments("PLA Basc", available) == ["Bambu PLA Basic"]

    # Deduplicates and respects cap n
    dups = ["Bambu PLA Basic", "PLA Basic", "Bambu PLA Matte", "Bambu PLA Silk", "Bambu PLA Aero"]
    res = _suggest_filaments("PLA", dups, n=2)
    assert len(res) <= 2
    assert len(res) == len(set(res))

    # Totally unrelated query yields no matches
    assert _suggest_filaments("zzzzqqqqxxxx", available) == []
