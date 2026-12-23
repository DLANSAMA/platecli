"""Hardening regressions for slicer filament matching and non-zero OrcaSlicer exits."""

from __future__ import annotations

import argparse
import os
import subprocess

import pytest

from bambu_cli.constants import EXIT_COMMAND_ERROR
from bambu_cli.errors import BambuError, FileError, SliceError
from bambu_cli.slicer import cmd_slice
from tests.bambu_test_base import settings_ctx
from tests.fakes.orca_stub import build_profiles_dir, make_orca_launcher, write_stl
from tests.json_contract_base import sliced_3mf_bytes


def _make_slice_args(filepath: str, outdir: str, **overrides) -> argparse.Namespace:
    ns = argparse.Namespace(
        file=filepath,
        output=outdir,
        quality="standard",
        copies=1,
        infill=15,
        pattern="3dhoneycomb",
        supports=False,
        nozzle_temp=220,
        bed_temp=60,
        filament="PLA Basic",
        json=False,
        threads=None,
        list_settings=False,
    )
    for k, v in overrides.items():
        setattr(ns, k, v)
    return ns


def test_unmatched_filament_fails_closed_instead_of_pla_fallback(tmp_path, monkeypatch):
    orca_launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    assert os.path.isfile(os.path.join(profiles, "filament", "Bambu PLA Basic @base.json"))
    model = write_stl(str(tmp_path / "cube.stl"))
    outdir = tmp_path / "out"
    outdir.mkdir()

    monkeypatch.setattr(
        "bambu_cli.slicer.cmd._run_orcaslicer",
        lambda *a, **k: pytest.fail("OrcaSlicer must not run when filament profile is unmatched"),
    )

    with settings_ctx(orca_slicer=orca_launcher, profiles_dir=profiles), pytest.raises(BambuError) as ei:
        cmd_slice(_make_slice_args(model, str(outdir), filament="PET-G"))

    assert ei.value.exit_code == EXIT_COMMAND_ERROR
    assert ei.value.failed_step == "validate"
    assert "PET-G" in str(ei.value)
    assert not (outdir / "cube_sliced.3mf").exists()


def test_unmatched_filament_json_envelope(tmp_path, monkeypatch, capsys):
    orca_launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "cube.stl"))
    outdir = tmp_path / "out"
    outdir.mkdir()

    monkeypatch.setattr(
        "bambu_cli.slicer.cmd._run_orcaslicer",
        lambda *a, **k: pytest.fail("OrcaSlicer must not run when filament profile is unmatched"),
    )

    with settings_ctx(orca_slicer=orca_launcher, profiles_dir=profiles), pytest.raises(BambuError) as ei:
        cmd_slice(_make_slice_args(model, str(outdir), filament="PET-G", json=True))

    assert capsys.readouterr().out == ""
    payload = ei.value.to_error_payload("slice")
    assert payload["status"] == "error"
    assert payload["command"] == "slice"
    assert payload["exit_code"] == EXIT_COMMAND_ERROR
    assert payload["failed_step"] == "validate"
    assert payload["filament"] == "PET-G"


@pytest.mark.parametrize("bad_bytes", [b"", b"not-a-valid-3mf"])
def test_nonzero_orcaslicer_exit_with_bad_produced_raises_slice_error_and_preserves_existing_outpath(
    tmp_path, monkeypatch, bad_bytes
):
    orca_launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "model.stl"))
    outdir = tmp_path / "out"
    outdir.mkdir()
    existing = outdir / "model_sliced.3mf"
    original_bytes = sliced_3mf_bytes(plates=(1,))
    existing.write_bytes(original_bytes)

    def _fake_run(cmd, *a, **k):
        out_idx = cmd.index("--outputdir") + 1
        with open(os.path.join(cmd[out_idx], "model_sliced.3mf"), "wb") as fh:
            fh.write(bad_bytes)
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="[error] slice failed")

    monkeypatch.setattr("bambu_cli.slicer.cmd._run_orcaslicer", _fake_run)
    with settings_ctx(orca_slicer=orca_launcher, profiles_dir=profiles), pytest.raises(SliceError) as ei:
        cmd_slice(_make_slice_args(model, str(outdir)))

    assert not isinstance(ei.value, FileError)
    assert ei.value.exit_code == EXIT_COMMAND_ERROR
    assert ei.value.failed_step == "slicer"
    assert ei.value.extra["returncode"] == 1
    assert ei.value.extra["output"] == str(existing)
    assert existing.read_bytes() == original_bytes
    assert [p.name for p in outdir.iterdir()] == ["model_sliced.3mf"]


@pytest.mark.parametrize("exc_cls", [RuntimeError, KeyboardInterrupt])
def test_run_orcaslicer_cleans_up_process_and_pipes_on_progress_start_error(monkeypatch, exc_cls):
    import gc
    import sys
    import warnings

    from rich.progress import Progress

    from bambu_cli.slicer.orca import _run_orcaslicer

    def _boom(self):
        raise exc_cls("progress start failed")

    monkeypatch.setattr(Progress, "start", _boom)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", ResourceWarning)
        with pytest.raises(exc_cls):
            _run_orcaslicer(
                [sys.executable, "-c", "import time; time.sleep(60)"],
                slicer_timeout=5.0,
                show_progress=True,
                filepath="cube.stl",
            )
        gc.collect()

    assert not [w for w in caught if issubclass(w.category, ResourceWarning)]


def test_run_orcaslicer_decodes_multibyte_utf8_split_across_4096_chunks():
    import sys

    from bambu_cli.slicer.orca import _run_orcaslicer

    # Place a 3-byte UTF-8 character ("€") straddling the 4096-byte read1 boundary.
    script = (
        "import sys; sys.stdout.buffer.write(b'a' * 4095 + '€'.encode('utf-8') + b'\\n'); sys.stdout.buffer.flush()"
    )
    res = _run_orcaslicer(
        [sys.executable, "-c", script],
        slicer_timeout=5.0,
        show_progress=False,
        filepath="cube.stl",
    )
    assert res.returncode == 0
    assert "\ufffd" not in res.stdout
    assert "€" in res.stdout


def test_estimate_numeric_plate_sort_and_day_time_parsing(tmp_path):
    import zipfile

    from bambu_cli.slicer.estimate import Estimate, format_estimate, read_3mf_estimate

    path = tmp_path / "plates.3mf"
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/plate_10.gcode", b"; model printing time: 99m 0s\n")
        zf.writestr("Metadata/plate_2.gcode", b"; model printing time: 1d 2h 3m 4s\n")

    est = read_3mf_estimate(str(path))
    assert est.seconds == 86400 + 2 * 3600 + 3 * 60 + 4
    assert format_estimate(Estimate(None, 25.5)) == "~26 g"


def test_slicer_executable_problem_hints_with_mocked_detect(tmp_path, monkeypatch):
    from bambu_cli.slicer import profiles as P

    monkeypatch.setattr("bambu_cli.config.detect_orca_slicer", lambda: None)
    msg_none = P._slicer_executable_problem(None)
    assert msg_none is not None and "OrcaSlicer is not configured." in msg_none
    msg_missing = P._slicer_executable_problem(str(tmp_path / "missing-orca"))
    assert msg_missing is not None and "OrcaSlicer not found" in msg_missing

    monkeypatch.setattr("bambu_cli.config.detect_orca_slicer", lambda: "/opt/orca/orca-slicer")
    msg_detected = P._slicer_executable_problem("")
    assert msg_detected is not None and "plate setup" in msg_detected


def test_profiles_dir_diagnostic_normalizes_paths_and_case(tmp_path, monkeypatch):
    from bambu_cli.slicer import profiles as P

    detected_dir = str(tmp_path / "BBL")
    monkeypatch.setattr("bambu_cli.config.detect_profiles_dir", lambda: detected_dir)
    monkeypatch.setattr(P.os.path, "normcase", str.lower)

    # Trailing slash + mixed case on case-insensitive platforms -> same directory.
    variant = os.path.join(str(tmp_path).upper(), "bbl", "")
    assert P._profiles_dir_diagnostic(variant) == (None, detected_dir)

    # Empty or different configured dir -> actionable hint.
    hint, detected = P._profiles_dir_diagnostic("")
    assert hint is not None and detected == detected_dir
    hint2, detected2 = P._profiles_dir_diagnostic(str(tmp_path / "other"))
    assert hint2 is not None and detected2 == detected_dir


def test_process_discovery_and_heights_handle_listdir_oserror(tmp_path, monkeypatch):
    from bambu_cli.slicer import profiles as P

    proc_dir = tmp_path / "process"
    proc_dir.mkdir()
    real_listdir = os.listdir

    def _boom_listdir(path):
        if os.fspath(path) == str(proc_dir):
            raise PermissionError("denied")
        return real_listdir(path)

    monkeypatch.setattr(P.os, "listdir", _boom_listdir)
    qmap = P.quality_map_for("P1P")
    assert P._discover_process_profile("standard", qmap, model_code="P1P", profiles_dir=str(tmp_path)) is None
    assert P._available_layer_heights(str(tmp_path), "P1P", None) == []


def test_ensure_layer_extruder_reset_ignores_non_string_layer_gcode():
    from bambu_cli.slicer import profiles as P

    machine_list = {"layer_change_gcode": ["M73 L1\n"]}
    P._ensure_layer_extruder_reset(machine_list)
    assert machine_list["layer_change_gcode"] == ["M73 L1\n"]

    machine_int = {"layer_change_gcode": 123}
    P._ensure_layer_extruder_reset(machine_int)
    assert machine_int["layer_change_gcode"] == 123

    machine_empty_list = {"layer_change_gcode": []}
    P._ensure_layer_extruder_reset(machine_empty_list)
    assert machine_empty_list["layer_change_gcode"] == []

    machine_missing = {}
    P._ensure_layer_extruder_reset(machine_missing)
    assert machine_missing["layer_change_gcode"] == "G92 E0\n"


def test_temp_profiles_and_machine_cleanup_on_failure(tmp_path, monkeypatch):
    import json

    from bambu_cli.slicer import profiles as P

    proc = tmp_path / "process" / "0.20mm Standard @BBL P1P.json"
    proc.parent.mkdir()
    proc.write_text(json.dumps({"layer_height": "0.2"}), encoding="utf-8")

    bad_fil = tmp_path / "filament" / "bad.json"
    bad_fil.parent.mkdir()
    bad_fil.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")

    created_paths: list[str] = []
    real_ntf = P.tempfile.NamedTemporaryFile

    def _spy_ntf(*args, **kwargs):
        handle = real_ntf(*args, **kwargs)
        created_paths.append(handle.name)
        return handle

    monkeypatch.setattr(P.tempfile, "NamedTemporaryFile", _spy_ntf)

    args = argparse.Namespace(infill=15, pattern="grid", supports=False)
    with pytest.raises(ValueError, match="expected object"):
        P._create_temp_profiles(str(proc), str(bad_fil), args)
    assert created_paths and all(not os.path.exists(p) for p in created_paths)

    mach = tmp_path / "machine" / "Bambu Lab P1P 0.4 nozzle.json"
    mach.parent.mkdir()
    mach.write_text(json.dumps({"name": "Bambu Lab P1P 0.4 nozzle"}), encoding="utf-8")

    def _fail_dump(*args, **kwargs):
        raise OSError("disk full")

    created_paths.clear()
    monkeypatch.setattr(P.json, "dump", _fail_dump)
    with pytest.raises(OSError, match="disk full"):
        P._create_temp_machine(str(mach), str(tmp_path))
    assert created_paths and all(not os.path.exists(p) for p in created_paths)


def test_create_temp_profiles_rejects_bool_for_numeric_overrides(tmp_path):
    import json

    from bambu_cli.slicer import profiles as P

    proc = tmp_path / "process" / "proc.json"
    proc.parent.mkdir()
    proc.write_text(json.dumps({"layer_height": "0.20"}), encoding="utf-8")
    fil = tmp_path / "filament" / "fil.json"
    fil.parent.mkdir()
    fil.write_text(json.dumps({"fan_max_speed": ["80"]}), encoding="utf-8")

    args = argparse.Namespace(
        infill=15,
        pattern="grid",
        supports=False,
        layer_height=True,
        brim=True,
        speed=False,
        first_layer_height=True,
        support_threshold=False,
        fan_speed=True,
        flow_ratio=False,
    )
    h_proc, h_fil = P._create_temp_profiles(str(proc), str(fil), args)
    try:
        with open(h_proc.name, encoding="utf-8") as fh:
            proc_out = json.load(fh)
        with open(h_fil.name, encoding="utf-8") as fh:
            fil_out = json.load(fh)
    finally:
        os.unlink(h_proc.name)
        os.unlink(h_fil.name)

    assert proc_out["layer_height"] == "0.20"
    assert "brim_width" not in proc_out
    assert "outer_wall_speed" not in proc_out
    assert "initial_layer_print_height" not in proc_out
    assert "support_threshold_angle" not in proc_out
    assert fil_out["fan_max_speed"] == ["80"]
    assert "filament_flow_ratio" not in fil_out


def test_profile_compatible_state_handles_non_utf8_bytes(tmp_path):
    from bambu_cli.slicer import profiles as P

    proc_dir = tmp_path / "process"
    proc_dir.mkdir()
    stray = proc_dir / "0.20mm Stray @BBL P1P.json"
    stray.write_bytes(b'{"compatible_printers": ["Bambu Lab P1P 0.4 nozzle"]}\xe9')

    P._profile_compatible_state.cache_clear()
    try:
        assert P._profile_compatible_state(str(stray), "Bambu Lab P1P 0.4 nozzle") == "unspecified"
        valid = proc_dir / "0.20mm Standard @BBL P1P.json"
        valid.write_text('{"name": "0.20mm Standard @BBL P1P"}', encoding="utf-8")
        found = P._discover_process_profile(
            "standard",
            P.quality_map_for("P1P"),
            model_code="P1P",
            compatible_printer="Bambu Lab P1P 0.4 nozzle",
            profiles_dir=str(tmp_path),
        )
        assert found == str(valid)
        assert P._available_layer_heights(str(tmp_path), "P1P", "Bambu Lab P1P 0.4 nozzle") == ["0.20"]
    finally:
        P._profile_compatible_state.cache_clear()
