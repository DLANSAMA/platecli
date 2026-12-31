"""The printer table drives every model-dependent list, and quality names follow it.

``bambu_cli.printer_models.PRINTER_MODELS`` is the one place a printer is added.
These tests pin that the derived views (``MODEL_MAPPING``,
``DIRECT_CAMERA_MODELS``, the wizard prompt, the ``--model`` help) follow it,
and that ``--quality`` resolves to real OrcaSlicer 2.5.2 preset names for the
2025 printers. The preset names in ``fixtures/orca_2_5_2_process_presets.json``
are the real file names from OrcaSlicer v2.5.2's BBL process folder.
"""

from __future__ import annotations

import json
import os

import pytest

from bambu_cli.config import MODEL_MAPPING, resolve_printer_model, supported_models_text
from bambu_cli.constants import DIRECT_CAMERA_MODELS
from bambu_cli.printer_models import PRINTER_MODELS
from bambu_cli.slicer.profiles import _discover_process_profile, quality_map_for

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "orca_2_5_2_process_presets.json")

# Printers whose process presets are in the fixture, with the names OrcaSlicer
# lists in each preset's ``compatible_printers``.
X1C_FAMILY = ["Bambu Lab X1 Carbon", "Bambu Lab X1", "Bambu Lab P1S", "Bambu Lab X1E"]


# --- table invariants --------------------------------------------------------


def test_every_key_resolves_to_itself():
    for key in PRINTER_MODELS:
        assert resolve_printer_model(key) == key


def test_keys_are_upper_case_without_spaces():
    for key in PRINTER_MODELS:
        assert key == key.upper()
        assert not any(ch.isspace() for ch in key)


def test_tokens_and_full_names_are_unique():
    tokens = [model.token for model in PRINTER_MODELS.values()]
    names = [model.full_name for model in PRINTER_MODELS.values()]
    assert len(set(tokens)) == len(tokens)
    assert len(set(names)) == len(names)


def test_model_mapping_mirrors_the_table():
    assert list(MODEL_MAPPING) == list(PRINTER_MODELS)
    for key, model in PRINTER_MODELS.items():
        assert MODEL_MAPPING[key] == {"token": model.token, "full_name": model.full_name}


def test_supported_models_text_lists_the_table_in_order():
    assert supported_models_text() == ", ".join(PRINTER_MODELS)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("H2D Pro", "H2DPRO"),
        ("Bambu Lab H2D Pro", "H2DPRO"),
        ("h2dp", "H2DPRO"),
        ("H2D", "H2D"),
        ("p2s", "P2S"),
        ("Bambu Lab A2L", "A2L"),
        ("H2S", "H2S"),
        ("H2C", "H2C"),
        ("x2d", "X2D"),
    ],
)
def test_new_models_resolve_by_name_and_alias(raw, expected):
    assert resolve_printer_model(raw) == expected


def test_direct_camera_models_follow_the_table():
    assert tuple(key for key, model in PRINTER_MODELS.items() if model.direct_camera) == DIRECT_CAMERA_MODELS
    assert "A2L" in DIRECT_CAMERA_MODELS
    for key in ("P2S", "H2S", "H2D", "H2DPRO", "X1C"):
        assert key not in DIRECT_CAMERA_MODELS


def test_wizard_prompt_and_model_help_list_every_model(monkeypatch):
    from bambu_cli.cliparse import build_parser
    from bambu_cli.setup_cmd import wizard as wizard_mod

    asked = []
    monkeypatch.setattr(wizard_mod, "_prompt_text", lambda msg, args=None: asked.append(msg) or "H2D Pro")
    import argparse

    assert wizard_mod._prompt_printer_model(argparse.Namespace(json=False), None) == "H2DPRO"
    for key in PRINTER_MODELS:
        assert key in asked[0]

    setup = next(
        action
        for action in build_parser()._subparsers._group_actions[0].choices["setup"]._actions
        if "--model" in action.option_strings
    )
    for key in PRINTER_MODELS:
        assert key in setup.help


def test_issue_template_offers_every_printer():
    path = os.path.join(os.path.dirname(__file__), "..", ".github", "ISSUE_TEMPLATE", "bug_report.yml")
    if not os.path.isfile(path):
        pytest.skip("not running from a source checkout")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    for option in ("P2S", "H2S", "H2D", "H2D Pro", "H2C", "X2D", "A2L"):
        assert f"        - {option}\n" in text


# --- --quality against the real OrcaSlicer 2.5.2 preset names ----------------


def _compatible(token, name, full_name):
    nozzle = "0.4"
    if name.endswith(" nozzle"):
        nozzle = name.rsplit(" ", 2)[-2]
    printers = X1C_FAMILY if token == "X1C" else [full_name]
    return [f"{printer} {nozzle} nozzle" for printer in printers]


@pytest.fixture(scope="module")
def presets():
    with open(FIXTURE, encoding="utf-8") as fh:
        return json.load(fh)["presets"]


@pytest.fixture
def tree(tmp_path, presets):
    """A BBL profiles folder holding every fixture process preset."""
    full_names = {model.token: model.full_name for model in PRINTER_MODELS.values()}
    process = tmp_path / "process"
    process.mkdir()
    for token, names in presets.items():
        for name in names:
            payload = {"name": name, "compatible_printers": _compatible(token, name, full_names[token])}
            (process / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
    return str(tmp_path)


def _resolve(tree, key, quality):
    """The preset file name ``plate slice --quality <quality>`` picks for ``key``."""
    model = PRINTER_MODELS[key]
    quality_map = quality_map_for(model.token)
    named = os.path.join(tree, "process", f"{quality_map.get(quality, '')}.json")
    if quality in quality_map and os.path.exists(named):
        return os.path.basename(named)[: -len(".json")]
    found = _discover_process_profile(
        quality,
        quality_map,
        model_code=model.token,
        compatible_printer=f"{model.full_name} 0.4 nozzle",
        profiles_dir=tree,
        fallback=quality in quality_map,
    )
    return os.path.basename(found)[: -len(".json")] if found else None


@pytest.mark.parametrize(
    "key, quality, expected",
    [
        # The 2025 printers have no 0.28 mm preset: draft is their coarsest, 0.24 Standard.
        ("P2S", "draft", "0.24mm Standard @BBL P2S"),
        ("H2S", "draft", "0.24mm Standard @BBL H2S"),
        ("A2L", "draft", "0.24mm Standard @BBL A2L"),
        ("P2S", "standard", "0.20mm Standard @BBL P2S"),
        ("H2S", "standard", "0.20mm Standard @BBL H2S"),
        ("A2L", "standard", "0.20mm Standard @BBL A2L"),
        # 0.12 is "High Quality" here, not "Fine".
        ("P2S", "high", "0.12mm High Quality @BBL P2S"),
        ("H2S", "high", "0.12mm High Quality @BBL H2S"),
        ("A2L", "high", "0.12mm High Quality @BBL A2L"),
        ("P2S", "0.12", "0.12mm High Quality @BBL P2S"),
        ("P2S", "0.16", "0.16mm Standard @BBL P2S"),
        ("H2S", "0.16", "0.16mm Standard @BBL H2S"),
        ("A2L", "0.16", "0.16mm Standard @BBL A2L"),
        ("P2S", "0.24", "0.24mm Standard @BBL P2S"),
        ("H2S", "0.24", "0.24mm Standard @BBL H2S"),
        ("A2L", "0.24", "0.24mm Standard @BBL A2L"),
        # Existing models are unchanged.
        ("P1P", "draft", "0.28mm Extra Draft @BBL P1P"),
        ("P1P", "standard", "0.20mm Standard @BBL P1P"),
        ("P1P", "high", "0.12mm Fine @BBL P1P"),
        ("P1P", "0.16", "0.16mm Optimal @BBL P1P"),
        ("P1P", "0.24", "0.24mm Draft @BBL P1P"),
        ("A1", "draft", "0.28mm Extra Draft @BBL A1"),
        ("A1M", "high", "0.12mm Fine @BBL A1M"),
        # P1S borrows the X1C presets through compatible_printers.
        ("P1S", "draft", "0.28mm Extra Draft @BBL X1C"),
        ("P1S", "standard", "0.20mm Standard @BBL X1C"),
        ("P1S", "high", "0.12mm Fine @BBL X1C"),
    ],
)
def test_quality_resolves_to_a_real_preset(tree, key, quality, expected):
    assert _resolve(tree, key, quality) == expected


@pytest.mark.parametrize("key", ["P2S", "H2S", "A2L"])
def test_draft_on_a_2025_printer_does_not_warn_about_a_fallback(tree, key):
    from unittest import mock

    from bambu_cli.slicer import profiles

    with mock.patch.object(profiles, "logger") as log:
        assert _resolve(tree, key, "draft") == f"0.24mm Standard @BBL {key}"
    log.warning.assert_not_called()


def test_explicit_0_28_on_a_model_without_it_still_falls_back_to_standard_with_a_warning(tree):
    from unittest import mock

    from bambu_cli.slicer import profiles

    with mock.patch.object(profiles, "logger") as log:
        assert _resolve(tree, "P2S", "0.28") == "0.20mm Standard @BBL P2S"
    assert "Requested quality not found" in log.warning.call_args[0][0]


def test_numeric_height_with_no_preset_is_not_borrowed(tree):
    # 0.10 mm is not offered by the P2S: a numeric height never falls back.
    assert _resolve(tree, "P2S", "0.10") is None


def test_h2d_never_owns_an_h2dp_file(tree, presets):
    for quality in ("draft", "standard", "high", "0.16", "0.24"):
        found = _resolve(tree, "H2D", quality)
        assert found is not None and found.endswith("@BBL H2D"), (quality, found)
    for quality in ("draft", "standard", "high", "0.16", "0.24"):
        found = _resolve(tree, "H2DPRO", quality)
        assert found is not None and found.endswith("@BBL H2DP"), (quality, found)
    # Dual-nozzle 0.12 is "Fine", as on the single-nozzle P1/A1 line.
    assert _resolve(tree, "H2D", "high") == "0.12mm Fine @BBL H2D"
    assert _resolve(tree, "H2DPRO", "high") == "0.12mm Fine @BBL H2DP"


def test_a1_and_a1_mini_stay_separate(tree):
    for quality in ("draft", "standard", "high", "0.16"):
        assert _resolve(tree, "A1", quality).endswith("@BBL A1")
        assert _resolve(tree, "A1M", quality).endswith("@BBL A1M")


# --- the whole slice command picks the same presets --------------------------


@pytest.fixture
def slice_p2s(tree, tmp_path, monkeypatch):
    """Run ``cmd_slice`` for a P2S against the fixture presets; returns a runner."""
    import argparse
    from unittest import mock

    from bambu_cli.slicer import cmd as slice_cmd
    from tests.bambu_test_base import settings_ctx
    from tests.fakes.orca_stub import make_orca_launcher, write_stl

    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("ORCA_STUB_SCENARIO", "success")
    for sub, name, payload in (
        ("machine", "Bambu Lab P2S 0.4 nozzle.json", {"type": "machine", "name": "Bambu Lab P2S 0.4 nozzle"}),
        ("filament", "Bambu PLA Basic @base.json", {"type": "filament", "filament_type": ["PLA"]}),
    ):
        os.makedirs(os.path.join(tree, sub), exist_ok=True)
        with open(os.path.join(tree, sub, name), "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
    launcher = make_orca_launcher(str(tmp_path))
    model = write_stl(str(tmp_path / "model.stl"))
    outdir = tmp_path / "out"
    outdir.mkdir()

    def run(quality):
        args = argparse.Namespace(
            file=model,
            output=str(outdir),
            quality=quality,
            copies=1,
            infill=15,
            pattern="3dhoneycomb",
            supports=False,
            nozzle_temp=None,
            bed_temp=None,
            filament="PLA Basic",
            json=False,
            threads=None,
            list_settings=False,
        )
        used = []
        real = slice_cmd._create_temp_profiles

        def spy(process, *rest, **kw):
            used.append(os.path.basename(process)[: -len(".json")])
            return real(process, *rest, **kw)

        with (
            settings_ctx(orca_slicer=launcher, profiles_dir=tree, printer_model="P2S", nozzle_size="0.4"),
            mock.patch.object(slice_cmd, "_create_temp_profiles", spy),
            mock.patch.object(slice_cmd, "logger") as log,
        ):
            slice_cmd.cmd_slice(args)
        return used, log

    return run


def test_slice_draft_on_a_p2s_uses_0_24_standard_without_a_fallback_warning(slice_p2s):
    used, log = slice_p2s("draft")
    assert used == ["0.24mm Standard @BBL P2S"]
    log.warning.assert_not_called()
    assert any("0.24mm layer" in str(call) for call in log.info.call_args_list)


def test_slice_high_on_a_p2s_uses_the_0_12_high_quality_preset(slice_p2s):
    used, log = slice_p2s("high")
    assert used == ["0.12mm High Quality @BBL P2S"]
    log.warning.assert_not_called()
    assert any("0.12mm layer" in str(call) for call in log.info.call_args_list)


def test_capabilities_for_model_matches_single_and_dual_nozzle_models():
    from bambu_cli.job.predict import dual_nozzle_refusal
    from bambu_cli.printer_models import (
        PrinterCapabilities,
        capabilities_for_model,
        dual_nozzle_print_start_refusal,
        dual_nozzle_slice_refusal,
    )

    dual_keys = {"H2D", "H2DPRO", "H2C", "X2D"}
    for key, model in PRINTER_MODELS.items():
        caps = capabilities_for_model(key)
        assert isinstance(caps, PrinterCapabilities)
        assert caps.can_upload is True
        if key in dual_keys:
            assert model.dual_nozzle is True
            assert caps.can_slice is False
            assert caps.can_start_print is False
            assert caps.slice_refusal and model.short_name in caps.slice_refusal
            assert caps.print_start_refusal and model.short_name in caps.print_start_refusal
            assert dual_nozzle_slice_refusal(key) == caps.slice_refusal
            assert dual_nozzle_print_start_refusal(key) == caps.print_start_refusal
            assert dual_nozzle_refusal(key) == caps.print_start_refusal
        else:
            assert model.dual_nozzle is False
            assert caps == PrinterCapabilities(
                can_slice=True,
                can_start_print=True,
                can_upload=True,
                slice_refusal=None,
                print_start_refusal=None,
            )
            assert dual_nozzle_refusal(key) is None

    # Aliases and unknown models
    assert capabilities_for_model("H2D Pro").can_slice is False
    # An unknown or missing model can upload and monitor, but never slice or print.
    for unknown in ("H3C", None, ""):
        caps = capabilities_for_model(unknown)
        assert (caps.can_slice, caps.can_start_print, caps.can_upload) == (False, False, True)
        assert caps.slice_refusal and caps.print_start_refusal
