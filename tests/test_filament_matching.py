"""Filament names match whole words; an unclear name is an error that lists the choices."""

from __future__ import annotations

import json
import os

import pytest

from bambu_cli.errors import BambuError
from bambu_cli.slicer.cmd import _AmbiguousFilament, _resolve_filament_profile
from tests.test_slice_stub_integration import _slice_args, orca_env  # noqa: F401

NAMES = [
    "Bambu PLA Basic @base",
    "Bambu PLA Basic @BBL P1P",
    "Bambu PLA Matte @base",
    "Bambu PLA-CF @base",
    "eSUN PLA+ @base",
    "Bambu PETG Basic @base",
    "Bambu PETG HF @base",
    "Generic PETG @base",
    "Bambu PET-CF @base",
    "Bambu ABS @base",
    "Bambu ABS-GF @base",
    "Bambu Support for ABS @base",
    "Bambu TPU 95A @base",
    "Bambu TPU 95A HF @base",
    "Generic TPU @base",
]


@pytest.fixture
def fil_dir(tmp_path):
    path = tmp_path / "filament"
    path.mkdir()
    for name in NAMES:
        (path / f"{name}.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    return str(path)


def _pick(fil_dir, name):
    matched, _ = _resolve_filament_profile(fil_dir, name, model_code="P1P")
    return os.path.basename(matched) if matched else None


def test_a_part_of_a_word_is_not_a_match(fil_dir):
    # "PET" used to pick a PETG profile because the letters are inside that name.
    assert _pick(fil_dir, "PET") == "Bambu PET-CF @base.json"  # the only profile with the word PET
    assert _pick(fil_dir, "PL") is None
    assert _pick(fil_dir, "ETG") is None
    extra = os.path.join(fil_dir, "Fiberon PET-CF @base.json")
    with open(extra, "w", encoding="utf-8") as fh:
        fh.write("{}")
    with pytest.raises(_AmbiguousFilament) as ei:
        _resolve_filament_profile(fil_dir, "PET", model_code="P1P")
    assert ei.value.choices == ["Bambu PET-CF", "Fiberon PET-CF"]


def test_a_single_matching_material_is_taken(fil_dir):
    assert _pick(fil_dir, "PET-CF") == "Bambu PET-CF @base.json"
    assert _pick(fil_dir, "pla matte") == "Bambu PLA Matte @base.json"


def test_the_default_name_still_resolves_and_prefers_the_model_profile(fil_dir):
    assert _pick(fil_dir, "PLA Basic") == "Bambu PLA Basic @BBL P1P.json"


def test_an_exact_name_wins_over_longer_ones(fil_dir):
    assert _pick(fil_dir, "ABS") == "Bambu ABS @base.json"  # not ABS-GF or Support for ABS
    assert _pick(fil_dir, "TPU 95A") == "Bambu TPU 95A @base.json"


def test_a_bare_material_means_its_basic_profile(fil_dir):
    assert _pick(fil_dir, "PLA") == "Bambu PLA Basic @BBL P1P.json"
    assert _pick(fil_dir, "PETG") == "Bambu PETG Basic @base.json"


def test_an_unclear_name_lists_the_choices_instead_of_picking_one(fil_dir):
    with pytest.raises(_AmbiguousFilament) as ei:
        _resolve_filament_profile(fil_dir, "TPU", model_code="P1P")
    assert ei.value.choices == ["Bambu TPU 95A", "Bambu TPU 95A HF", "Generic TPU"]


def test_a_name_with_an_at_sign_is_matched_as_written(fil_dir):
    assert _pick(fil_dir, "Bambu PLA Basic @BBL P1P") == "Bambu PLA Basic @BBL P1P.json"
    assert _pick(fil_dir, "Bambu PLA Basic @base") == "Bambu PLA Basic @base.json"


def test_slice_reports_an_unclear_name_as_an_error_with_suggestions(orca_env, tmp_path):  # noqa: F811
    fil = os.path.join(orca_env.profiles, "filament")
    for name in ("Bambu PLA Basic @base", "Bambu PLA Matte @base", "Bambu TPU 95A @base", "Generic TPU @base"):
        with open(os.path.join(fil, f"{name}.json"), "w", encoding="utf-8") as fh:
            json.dump({"type": "filament", "name": name}, fh)
    args = _slice_args(orca_env.model, orca_env.outdir, filament="TPU", json=True)
    with pytest.raises(BambuError) as ei:
        orca_env("success", args=args)
    payload = ei.value.to_error_payload("slice")
    assert payload["failed_step"] == "validate"
    assert payload["suggestions"] == ["Bambu TPU 95A", "Generic TPU"]
    assert "fits several profiles" in payload["error"]


def test_a_plus_belongs_to_the_word(fil_dir):
    assert _pick(fil_dir, "PLA+") == "eSUN PLA+ @base.json"
    assert _pick(fil_dir, "eSUN PLA+") == "eSUN PLA+ @base.json"
    assert _pick(fil_dir, "PLA").startswith("Bambu PLA Basic @")


def test_internal_parent_profiles_are_never_a_choice(fil_dir):
    for name in ("fdm_filament_hips", "fdm_filament_pet", "Generic HIPS @base"):
        with open(os.path.join(fil_dir, f"{name}.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")
    assert _pick(fil_dir, "HIPS") == "Generic HIPS @base.json"
    assert _pick(fil_dir, "PET") == "Bambu PET-CF @base.json"
