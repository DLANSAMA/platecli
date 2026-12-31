"""STEP conversion meshes the surface only; a layer height is never silently rounded to another one."""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from bambu_cli.slicer.profiles import _discover_process_profile, quality_map_for
from bambu_cli.slicer.step_convert import _convert_step_to_stl


def test_gmsh_is_asked_for_a_surface_mesh_not_a_volume_mesh(tmp_path):
    seen: list[list[str]] = []

    def run(cmd, **_kwargs):
        seen.append(list(cmd))
        out = cmd[cmd.index("-o") + 1]
        with open(out, "w", encoding="utf-8") as fh:
            fh.write("solid x\nendsolid x\n")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    step = tmp_path / "part.step"
    step.write_text("ISO-10303-21;", encoding="utf-8")
    path, created = _convert_step_to_stl(
        str(step),
        which=lambda name: "/usr/bin/gmsh" if name == "gmsh" else None,
        run=run,
        mkdtemp=lambda **_k: str(tmp_path),
    )
    assert created and path
    gmsh = seen[-1][seen[-1].index("gmsh") :]
    assert "-2" in gmsh and "-3" not in gmsh


@pytest.fixture
def process_dir(tmp_path):
    proc = tmp_path / "process"
    proc.mkdir()
    for name in ("0.10mm Standard @BBL P1P", "0.12mm Fine @BBL P1P", "0.13mm Odd @BBL P1P", "0.20mm Standard @BBL P1P"):
        (proc / f"{name}.json").write_text(json.dumps({"compatible_printers": ["Bambu Lab P1P 0.4 nozzle"]}))
    return str(tmp_path)


def _find(profiles_dir, quality):
    found = _discover_process_profile(
        quality,
        quality_map_for("P1P"),
        model_code="P1P",
        compatible_printer="Bambu Lab P1P 0.4 nozzle",
        profiles_dir=profiles_dir,
        fallback=False,
    )
    return os.path.basename(found) if found else None


@pytest.mark.parametrize(
    ("quality", "expected"),
    [
        ("0.1", "0.10mm Standard @BBL P1P.json"),
        ("0.12", "0.12mm Fine @BBL P1P.json"),
        ("0.120", "0.12mm Fine @BBL P1P.json"),
    ],
)
def test_layer_heights_in_steps_of_a_hundredth_still_match(process_dir, quality, expected):
    assert _find(process_dir, quality) == expected


@pytest.mark.parametrize("quality", ["0.125", "0.115", "0.1249", "0.105"])
def test_a_layer_height_between_profiles_matches_none_instead_of_rounding(process_dir, quality):
    # 0.125 used to become 0.12mm, and 0.115 / 0.105 became 0.12 / 0.11 by float rounding.
    assert _find(process_dir, quality) is None
