"""The profiles handed to OrcaSlicer must carry the values their names promise.

Before the 2026-09-22 fix, three things combined so that a slice did not use
Bambu's own settings:

* ``--nozzle-temp`` / ``--bed-temp`` defaulted to 220 / 60 and overwrote every
  filament, so ``--filament PETG`` printed at PLA temperatures;
* the process and filament temp profiles kept their ``inherits`` reference,
  which OrcaSlicer does not resolve for a file outside its profile tree, so
  every inherited value fell back to a generic default (PETG came out as
  ``filament_type = PLA`` at 200 C, acceleration 500 instead of 10000);
* the printer's ``default_bed_type`` was never applied, so OrcaSlicer sliced
  for the Cool Plate, where Bambu's PETG/ABS profiles set 0 C.

These tests read back the files OrcaSlicer is given.
"""

from __future__ import annotations

import argparse
import json
import os

import pytest

from bambu_cli.slicer import profiles as P


def _write(path, payload):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh)
    return str(path)


@pytest.fixture
def profiles(tmp_path):
    root = tmp_path / "profiles"
    _write(root / "process" / "fdm_process_common.json", {"default_acceleration": ["10000"], "wall_loops": "2"})
    process = _write(
        root / "process" / "0.20mm Standard @BBL P1P.json",
        {"inherits": "fdm_process_common", "layer_height": "0.2", "name": "0.20mm Standard @BBL P1P"},
    )
    _write(
        root / "filament" / "fdm_filament_pet.json",
        {
            "filament_type": ["PETG"],
            "nozzle_temperature": ["255"],
            "nozzle_temperature_initial_layer": ["255"],
            "hot_plate_temp": ["70"],
            "cool_plate_temp": ["0"],
        },
    )
    filament = _write(
        root / "filament" / "Bambu PETG Basic @base.json",
        {"inherits": "fdm_filament_pet", "textured_plate_temp": ["70"], "name": "Bambu PETG Basic @base"},
    )
    _write(root / "machine" / "Bambu Lab P1P.json", {"default_bed_type": "Textured PEI Plate"})
    return argparse.Namespace(root=str(root), process=process, filament=filament)


def _no_temp_flags(**over):
    ns = argparse.Namespace(nozzle_temp=None, bed_temp=None, infill=15, pattern="grid", supports=False)
    for key, value in over.items():
        setattr(ns, key, value)
    return ns


def _read_back(handles):
    out = []
    for handle in handles:
        with open(handle.name, encoding="utf-8") as fh:
            out.append(json.load(fh))
        os.unlink(handle.name)
    return out


def test_temperature_flags_default_to_the_filament_profile():
    from bambu_cli.cliparse import build_parser

    parser = build_parser()
    for argv in (["slice", "m.stl"], ["job", "m.stl"], ["send", "m.stl"]):
        ns = parser.parse_args(argv)
        assert ns.nozzle_temp is None and ns.bed_temp is None, argv


def test_job_passes_no_temperature_through_when_none_was_given():
    from bambu_cli.job.predict import _slice_args_for_job

    ns = _slice_args_for_job("m.stl", argparse.Namespace(), "/tmp/out")
    assert ns.nozzle_temp is None and ns.bed_temp is None


def test_filament_keeps_its_inherited_temperatures_and_type(profiles):
    proc, fil = _read_back(P._create_temp_profiles(profiles.process, profiles.filament, _no_temp_flags()))
    assert fil["nozzle_temperature"] == ["255"]
    assert fil["filament_type"] == ["PETG"]
    assert fil["hot_plate_temp"] == ["70"] and fil["textured_plate_temp"] == ["70"]
    assert "inherits" not in fil


def test_process_inherited_settings_are_flattened(profiles):
    proc, _fil = _read_back(P._create_temp_profiles(profiles.process, profiles.filament, _no_temp_flags()))
    assert proc["default_acceleration"] == ["10000"]
    assert proc["layer_height"] == "0.2"
    assert "inherits" not in proc


def test_explicit_temperature_flags_still_override(profiles):
    _proc, fil = _read_back(
        P._create_temp_profiles(profiles.process, profiles.filament, _no_temp_flags(nozzle_temp=240, bed_temp=65))
    )
    assert fil["nozzle_temperature"] == ["240"]
    assert fil["cool_plate_temp"] == ["65"] and fil["textured_plate_temp"] == ["65"]


def test_printer_default_bed_type_is_applied(profiles):
    assert P._default_bed_type(profiles.root, "Bambu Lab P1P") == "Textured PEI Plate"
    # No printer definition on disk: the plate every Bambu printer declares.
    assert P._default_bed_type(profiles.root, "Bambu Lab X1E") == "Textured PEI Plate"
    proc, _fil = _read_back(
        P._create_temp_profiles(profiles.process, profiles.filament, _no_temp_flags(), bed_type="Textured PEI Plate")
    )
    assert proc["curr_bed_type"] == "Textured PEI Plate"


def test_bed_type_can_still_be_overridden(profiles):
    args = _no_temp_flags(set_process=["curr_bed_type=Cool Plate"], set_filament=None, settings_json=None)
    proc, _fil = _read_back(
        P._create_temp_profiles(profiles.process, profiles.filament, args, bed_type="Textured PEI Plate")
    )
    assert proc["curr_bed_type"] == "Cool Plate"


def test_inherits_cycle_is_an_error_not_a_hang(tmp_path):
    a = _write(tmp_path / "process" / "a.json", {"inherits": "b"})
    _write(tmp_path / "process" / "b.json", {"inherits": "a"})
    with pytest.raises(ValueError, match="cycle"):
        P._load_flattened_profile(a)


@pytest.mark.parametrize("bad_ref", ["../other", "/etc/passwd", "sub\\file", "..", "."])
def test_inherits_rejects_path_traversal_and_separators(tmp_path, bad_ref):
    _write(tmp_path / "other.json", {"secret": True})
    child = _write(tmp_path / "process" / "child.json", {"inherits": bad_ref})
    with pytest.raises(ValueError, match="invalid profile inherits reference"):
        P._load_flattened_profile(child)


def test_inherits_rejects_symlink_escaping_profiles_dir(tmp_path):
    outside = _write(tmp_path / "outside.json", {"secret": True})
    prof_dir = tmp_path / "process"
    prof_dir.mkdir(parents=True, exist_ok=True)
    symlink_path = prof_dir / "evil.json"
    try:
        os.symlink(outside, symlink_path)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    child = _write(prof_dir / "child.json", {"inherits": "evil"})
    with pytest.raises(ValueError, match="escapes profiles directory"):
        P._load_flattened_profile(child)


def test_inherits_missing_plain_parent_keeps_inherits_reference(tmp_path):
    child = _write(tmp_path / "process" / "child.json", {"inherits": "nonexistent_parent", "layer_height": "0.2"})
    loaded = P._load_flattened_profile(child)
    assert loaded == {"inherits": "nonexistent_parent", "layer_height": "0.2"}


def test_cmd_slice_hands_orca_the_printer_bed_type(tmp_path, monkeypatch):
    from bambu_cli.slicer import cmd as slice_cmd
    from tests.bambu_test_base import settings_ctx
    from tests.fakes.orca_stub import build_profiles_dir, make_orca_launcher, write_stl

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("ORCA_STUB_SCENARIO", "success")
    launcher = make_orca_launcher(str(tmp_path))
    root = build_profiles_dir(str(tmp_path))
    model = write_stl(str(tmp_path / "model.stl"))
    seen = {}
    real = slice_cmd._create_temp_profiles

    def spy(process, filament, args, **kwargs):
        seen.update(kwargs)
        return real(process, filament, args, **kwargs)

    monkeypatch.setattr(slice_cmd, "_create_temp_profiles", spy)
    args = argparse.Namespace(
        file=model, output=str(tmp_path), quality="standard", copies=1, infill=15, pattern="grid",
        supports=False, nozzle_temp=None, bed_temp=None, filament="PLA Basic", json=False, threads=None,
        list_settings=False,
    )  # fmt: skip
    with settings_ctx(orca_slicer=launcher, profiles_dir=root, printer_model="P1P", nozzle_size="0.4"):
        slice_cmd.cmd_slice(args)
    assert seen.get("bed_type") == "Textured PEI Plate"


def test_inherits_slash_resolves_mapped_space_name_and_direct_subpath(tmp_path):
    fil_dir = tmp_path / "filament"
    _write(fil_dir / "Bambu Support For PA PET @base.json", {"filament_type": ["PA"], "parent": "mapped"})
    mapped_child = _write(
        fil_dir / "support_child.json",
        {"inherits": "Bambu Support For PA/PET @base", "child": True},
    )
    loaded_mapped = P._load_flattened_profile(mapped_child)
    assert loaded_mapped == {"filament_type": ["PA"], "parent": "mapped", "child": True}

    _write(fil_dir / "nested" / "subparent.json", {"parent": "direct"})
    direct_child = _write(fil_dir / "direct_child.json", {"inherits": "nested/subparent", "child": True})
    loaded_direct = P._load_flattened_profile(direct_child)
    assert loaded_direct == {"parent": "direct", "child": True}


def test_inherits_resolves_parent_from_filament_model_subdir_to_base_dir(tmp_path):
    fil_dir = tmp_path / "filament"
    _write(fil_dir / "Bambu Support For PA PET @base.json", {"filament_type": ["PA"], "bed_temp": "80"})
    child = _write(
        fil_dir / "P1P" / "Bambu Support For PA PET @BBL P1P.json",
        {"inherits": "Bambu Support For PA/PET @base", "name": "P1P"},
    )
    loaded = P._load_flattened_profile(child)
    assert loaded == {"filament_type": ["PA"], "bed_temp": "80", "name": "P1P"}


@pytest.mark.parametrize(
    "bad_ref",
    ["../secret", "/abs/path", "\\win\\path", "   ", "bad\x00name", "bad\nname", "C:drive"],
)
def test_inherits_rejects_invalid_references_and_control_chars(tmp_path, bad_ref):
    _write(tmp_path / "secret.json", {"secret": True})
    child = _write(tmp_path / "filament" / "P1P" / "child.json", {"inherits": bad_ref})
    with pytest.raises(ValueError, match="invalid profile inherits reference"):
        P._load_flattened_profile(child)


def test_cmd_slice_02_nozzle_rejects_04_process_and_picks_02_profiles(tmp_path, monkeypatch):
    from bambu_cli.slicer import cmd as slice_cmd
    from tests.bambu_test_base import settings_ctx
    from tests.fakes.orca_stub import make_orca_launcher, write_stl

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("ORCA_STUB_SCENARIO", "success")
    launcher = make_orca_launcher(str(tmp_path))
    root = tmp_path / "profiles"
    _write(root / "machine" / "Bambu Lab P1P.json", {"default_bed_type": "Textured PEI Plate"})
    _write(root / "machine" / "Bambu Lab P1P 0.2 nozzle.json", {"name": "Bambu Lab P1P 0.2 nozzle"})
    _write(
        root / "process" / "0.20mm Standard @BBL P1P.json",
        {"layer_height": "0.2", "compatible_printers": ["Bambu Lab P1P 0.4 nozzle"]},
    )
    _write(
        root / "process" / "0.10mm Standard @BBL P1P 0.2 nozzle.json",
        {"layer_height": "0.1", "compatible_printers": ["Bambu Lab P1P 0.2 nozzle"]},
    )
    _write(root / "filament" / "Bambu PLA Basic @base.json", {"compatible_printers": []})
    _write(
        root / "filament" / "P1P" / "Bambu PLA Basic @BBL P1P.json",
        {"compatible_printers": ["Bambu Lab P1P 0.4 nozzle"]},
    )
    _write(
        root / "filament" / "P1P" / "Bambu PLA Basic @BBL P1P 0.2 nozzle.json",
        {"compatible_printers": ["Bambu Lab P1P 0.2 nozzle"]},
    )

    model = write_stl(str(tmp_path / "model.stl"))
    seen = {}
    real = slice_cmd._create_temp_profiles

    def spy(process, filament, args, **kwargs):
        seen["process"] = os.path.basename(process)
        seen["filament"] = os.path.basename(filament)
        return real(process, filament, args, **kwargs)

    monkeypatch.setattr(slice_cmd, "_create_temp_profiles", spy)
    args = argparse.Namespace(
        file=model, output=str(tmp_path), quality="standard", copies=1, infill=15, pattern="grid",
        supports=False, nozzle_temp=None, bed_temp=None, filament="PLA Basic", json=False, threads=None,
        list_settings=False,
    )  # fmt: skip
    with settings_ctx(orca_slicer=launcher, profiles_dir=str(root), printer_model="P1P", nozzle_size="0.2"):
        slice_cmd.cmd_slice(args)
    assert seen["process"] == "0.10mm Standard @BBL P1P 0.2 nozzle.json"
    assert seen["filament"] == "Bambu PLA Basic @BBL P1P 0.2 nozzle.json"


def test_discover_process_profile_prefers_compatible_nozzle_over_conflicting_owner(tmp_path):
    proc = tmp_path / "process"
    _write(proc / "0.12mm Fine @BBL P1P.json", {"compatible_printers": ["Bambu Lab P1P 0.4 nozzle"]})
    _write(proc / "0.12mm Draft @BBL P1P 0.2 nozzle.json", {"compatible_printers": ["Bambu Lab P1P 0.2 nozzle"]})
    qmap = P.quality_map_for("P1P")

    found = P._discover_process_profile(
        "high",
        qmap,
        model_code="P1P",
        compatible_printer="Bambu Lab P1P 0.2 nozzle",
        profiles_dir=str(tmp_path),
    )
    assert found is not None
    assert os.path.basename(found) == "0.12mm Draft @BBL P1P 0.2 nozzle.json"
    assert P._available_layer_heights(str(tmp_path), "P1P", "Bambu Lab P1P 0.2 nozzle") == ["0.12"]

    # Without compatible_printer, "nozzle" files remain excluded and owner wins.
    found_no_compat = P._discover_process_profile("high", qmap, model_code="P1P", profiles_dir=str(tmp_path))
    assert found_no_compat is not None
    assert os.path.basename(found_no_compat) == "0.12mm Fine @BBL P1P.json"


def test_profile_compatible_state_handles_none_and_nondict_json(tmp_path):
    arr = tmp_path / "list_compat.json"
    arr.write_text(json.dumps(["compatible_printers"]), encoding="utf-8")

    assert P._profile_compatible_state(str(arr), None) == "unspecified"
    assert P._profile_compatible_state(str(arr), "Bambu Lab P1P 0.4 nozzle") == "unspecified"


def test_discover_process_profile_non_04_nozzle_fallbacks_and_edge_cases(tmp_path):
    # Missing process dir returns empty heights.
    assert P._available_layer_heights(str(tmp_path), "P1P", None) == []

    proc = tmp_path / "process"
    proc.mkdir()
    (proc / "README.txt").write_text("not a json file", encoding="utf-8")
    _write(proc / "fdm_process_common.json", {"layer_height": "0.2"})
    _write(
        proc / "0.18mm Fine @BBL P1P 0.6 nozzle.json",
        {"compatible_printers": ["Bambu Lab P1P 0.6 nozzle"]},
    )
    _write(
        proc / "0.30mm Draft @BBL P1P 0.6 nozzle.json",
        {"compatible_printers": ["Bambu Lab P1P 0.6 nozzle"]},
    )
    _write(
        proc / "0.42mm Standard @BBL P1P 0.6 nozzle.json",
        {"compatible_printers": ["Bambu Lab P1P 0.6 nozzle"]},
    )
    qmap = P.quality_map_for("P1P")

    # Non-float quality with fallback=False returns None cleanly.
    assert (
        P._discover_process_profile("standard", qmap, model_code="P1P", profiles_dir=str(tmp_path), fallback=False)
        is None
    )

    # Non-0.4mm nozzle fallbacks for draft and high when 0.20mm/0.28mm/0.12mm are absent.
    draft = P._discover_process_profile(
        "draft",
        qmap,
        model_code="P1P",
        compatible_printer="Bambu Lab P1P 0.6 nozzle",
        profiles_dir=str(tmp_path),
    )
    assert draft is not None and os.path.basename(draft) == "0.30mm Draft @BBL P1P 0.6 nozzle.json"

    high = P._discover_process_profile(
        "high",
        qmap,
        model_code="P1P",
        compatible_printer="Bambu Lab P1P 0.6 nozzle",
        profiles_dir=str(tmp_path),
    )
    assert high is not None and os.path.basename(high) == "0.18mm Fine @BBL P1P 0.6 nozzle.json"

    # _available_layer_heights skips non-json, non-height json, and mismatched nozzle profiles.
    assert P._available_layer_heights(str(tmp_path), "P1P", None) == []
    assert P._available_layer_heights(str(tmp_path), "P1P", "Bambu Lab P1P 0.6 nozzle") == ["0.18", "0.30", "0.42"]


def test_load_flattened_profile_rejects_nondict_json_and_cross_drive_commonpath(tmp_path, monkeypatch):
    bad = tmp_path / "process" / "bad_list.json"
    bad.parent.mkdir(parents=True, exist_ok=True)
    bad.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
    with pytest.raises(ValueError, match="expected object"):
        P._load_flattened_profile(str(bad))

    _write(tmp_path / "process" / "parent.json", {"layer_height": "0.2"})
    child = _write(tmp_path / "process" / "child.json", {"inherits": "parent"})

    def _cross_drive(paths):
        raise ValueError("Paths don't have the same drive")

    monkeypatch.setattr(P.os.path, "commonpath", _cross_drive)
    with pytest.raises(ValueError, match="escapes profiles directory"):
        P._load_flattened_profile(child)


def test_speed_numeric_override_sets_wall_and_infill_speeds(profiles):
    proc, _fil = _read_back(P._create_temp_profiles(profiles.process, profiles.filament, _no_temp_flags(speed=150)))
    assert proc["outer_wall_speed"] == "150"
    assert proc["inner_wall_speed"] == "150"
    assert proc["sparse_infill_speed"] == "150"
