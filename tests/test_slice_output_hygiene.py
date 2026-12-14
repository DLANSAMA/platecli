"""Slicing leaves exactly one file in the output directory: the sliced 3MF.

OrcaSlicer also writes ``plate_1.gcode`` and ``result.json`` into its
``--outputdir``. platecli pointed that at the user's output directory -- by
default the folder the model lives in -- so every slice left both behind and
overwrote any same-named file already there (found 2026-09-22; the stray
``plate_1.gcode`` in the repo root came from this). OrcaSlicer now writes into
a private directory and only the 3MF is moved out.
"""

from __future__ import annotations

import argparse

import pytest

from bambu_cli.slicer import cmd_slice
from tests.bambu_test_base import settings_ctx
from tests.fakes.orca_stub import build_profiles_dir, make_orca_launcher, write_stl


@pytest.fixture
def slice_into(tmp_path, monkeypatch):
    monkeypatch.setenv("DISPLAY", ":0")
    launcher = make_orca_launcher(str(tmp_path))
    profiles = build_profiles_dir(str(tmp_path))
    model_dir = tmp_path / "models"
    model_dir.mkdir()
    model = write_stl(str(model_dir / "model.stl"))

    def run(scenario="success", output=None):
        monkeypatch.setenv("ORCA_STUB_SCENARIO", scenario)
        args = argparse.Namespace(
            file=model, output=output, quality="standard", copies=1, infill=15, pattern="grid",
            supports=False, nozzle_temp=None, bed_temp=None, filament="PLA Basic", json=False,
            threads=None, list_settings=False,
        )  # fmt: skip
        with settings_ctx(orca_slicer=launcher, profiles_dir=profiles, printer_model="P1P", nozzle_size="0.4"):
            return cmd_slice(args)

    run.model_dir = model_dir
    return run


def test_only_the_3mf_is_left_next_to_the_model(slice_into):
    out = slice_into()
    assert sorted(p.name for p in slice_into.model_dir.iterdir()) == ["model.stl", "model_sliced.3mf"]
    assert out == str(slice_into.model_dir / "model_sliced.3mf")


def test_same_named_user_files_are_not_touched(slice_into):
    mine = slice_into.model_dir / "plate_1.gcode"
    mine.write_text("; my own gcode\n", encoding="utf-8")
    (slice_into.model_dir / "result.json").write_text('{"mine": true}', encoding="utf-8")
    slice_into()
    assert mine.read_text(encoding="utf-8") == "; my own gcode\n"
    assert (slice_into.model_dir / "result.json").read_text(encoding="utf-8") == '{"mine": true}'


def test_no_private_work_dir_survives_a_failed_slice(slice_into):
    from bambu_cli.errors import BambuError

    with pytest.raises(BambuError):
        slice_into("fail")
    assert sorted(p.name for p in slice_into.model_dir.iterdir()) == ["model.stl"]


def _backdate(path):
    import os

    st = os.stat(path)
    os.utime(path, ns=(st.st_atime_ns - 10_000_000_000, st.st_mtime_ns - 10_000_000_000))


def test_reslice_validates_3mf_once_on_success_and_benign_gl(slice_into, monkeypatch):
    import bambu_cli.slicer.output as slicer_output

    # Initial slice creates the prior output file.
    out = slice_into("success")
    real_validate = slicer_output._is_valid_sliced_3mf

    for scenario in ("success", "benign_gl"):
        _backdate(out)
        calls = 0

        def counting_validate(path):
            nonlocal calls
            calls += 1
            return real_validate(path)

        monkeypatch.setattr(slicer_output, "_is_valid_sliced_3mf", counting_validate)
        result = slice_into(scenario)
        assert result == out
        assert calls == 1, f"expected 1 validation call on {scenario} re-slice, got {calls}"


def test_reslice_rejected_candidate_preserves_prior_output_and_skips_stale_revalidation(slice_into, monkeypatch):
    from pathlib import Path

    import bambu_cli.slicer.output as slicer_output
    from bambu_cli.errors import BambuError

    out = slice_into("success")
    prior_bytes = Path(out).read_bytes()
    _backdate(out)

    real_validate = slicer_output._is_valid_sliced_3mf
    calls = 0

    def counting_validate(path):
        nonlocal calls
        calls += 1
        return real_validate(path)

    monkeypatch.setattr(slicer_output, "_is_valid_sliced_3mf", counting_validate)
    with pytest.raises(BambuError):
        slice_into("fail_real_gl")

    assert Path(out).read_bytes() == prior_bytes
    assert calls == 1

