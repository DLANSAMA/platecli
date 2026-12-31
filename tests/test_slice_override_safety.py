"""Generic slice overrides (--set / --set-filament / --settings-json) must not
get around the printer-safety checks.

Each case here reached the real OrcaSlicer G-code before the fix
(2026-09-22 audit): ``nozzle_temperature=400,220`` produced ``M109 S400``
because OrcaSlicer reads its own comma-list syntax while the validator only
understood JSON; ``filament_start_gcode`` and ``machine_start_gcode`` injected
raw G-code; ``printable_area`` (a machine setting, sent through ``--set``)
changed the bed size the model is sliced for.
"""

from __future__ import annotations

import json
from argparse import Namespace

import pytest

from bambu_cli.slicer import options as S
from tests.bambu_test_base import settings_ctx


def _args(**over):
    base = dict(
        copies=1,
        infill=15,
        nozzle_temp=None,
        bed_temp=None,
        wall_type=None,
        set_process=None,
        set_filament=None,
        settings_json=None,
    )
    base.update(over)
    return Namespace(**base)


# --- temperatures ------------------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        "nozzle_temperature=400,220",  # OrcaSlicer's list syntax: extruder 0 gets 400
        "nozzle_temperature=220,400",
        "nozzle_temperature_initial_layer= 220 , 999 ",
        'nozzle_temperature=["400,220"]',  # a JSON element is split the same way
    ],
)
def test_comma_list_temperatures_are_range_checked(entry):
    err = S._validate_slice_options(_args(set_filament=[entry]))
    assert err is not None and "nozzle temperature override" in err


def test_comma_list_bed_temperature_is_range_checked():
    err = S._validate_slice_options(_args(set_filament=["hot_plate_temp=60,400"]))
    assert err is not None and "bed temperature override" in err


@pytest.mark.parametrize(
    "value",
    # 3_5_0 / 1e2 / non-ASCII digits: Python's float() reads them (350, 100,
    # 400) but OrcaSlicer does not, so the checked value and the sliced one
    # differed (3_5_0 sliced at 3 C).
    [
        "400abc",
        "",
        "hot",
        "0x190",
        "[]",
        "true",
        "[[400]]",
        '{"a": 1}',
        "3_5_0",
        "1e2",
        "\uff14\uff10\uff10",
        "\u0663\u0665\u0660",
    ],
)
def test_unreadable_temperature_values_fail_closed(value):
    err = S._validate_slice_options(_args(set_filament=[f"nozzle_temperature={value}"]))
    assert err is not None and "must be a number" in err


def test_unreadable_temperature_in_settings_json_fails_closed():
    blob = json.dumps({"filament": {"cool_plate_temp": [True]}})
    err = S._validate_slice_options(_args(settings_json=blob))
    assert err is not None and "must be a number" in err


@pytest.mark.parametrize(
    "entry",
    ["chamber_temperatures=400", "temperature_vitrification=[999]", "nozzle_temperature_range_high=500"],
)
def test_other_temperature_keys_are_bounded_too(entry):
    err = S._validate_slice_options(_args(set_filament=[entry]))
    assert err is not None and "temperature override" in err


@pytest.mark.parametrize(
    "entry",
    ["nozzle_temperature=230", "nozzle_temperature=[230]", "nozzle_temperature=230,230", "hot_plate_temp=[65]"],
)
def test_safe_temperatures_still_pass(entry):
    assert S._validate_slice_options(_args(set_filament=[entry])) is None


# --- G-code and scripts --------------------------------------------------------


@pytest.mark.parametrize(
    "kw",
    [
        {"set_filament": ["filament_start_gcode=M104 S399"]},
        {"set_filament": ["filament_end_gcode=M140 S200"]},
        {"set_process": ["machine_start_gcode=M104 S398"]},
        {"set_process": ["post_process=/bin/sh -c true"]},
        {"settings_json": json.dumps({"process": {"change_filament_gcode": "M104 S400"}})},
    ],
)
def test_gcode_and_script_overrides_are_refused(kw):
    err = S._validate_slice_options(_args(**kw))
    assert err is not None and "cannot be overridden" in err


# --- machine (printer) settings ------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    ["printable_area=0x0,400x0,400x400,0x400", "printable_height=500", "machine_max_acceleration_x=[99999]"],
)
def test_machine_settings_are_refused_without_profiles(entry):
    # No profiles on disk (the test baseline points profiles_dir at a missing
    # directory): the built-in list of printer-geometry keys still applies.
    err = S._validate_slice_options(_args(set_process=[entry]))
    assert err is not None and "printer (machine) setting" in err


def test_machine_settings_are_refused_from_the_installed_profiles(tmp_path):
    for kind, payload in (
        ("machine", {"retraction_length": ["0.8"], "extruder_clearance_radius": "57"}),
        ("process", {"wall_loops": "2"}),
        ("filament", {"filament_retraction_length": ["nil"], "nozzle_temperature": ["220"]}),
    ):
        (tmp_path / kind).mkdir()
        (tmp_path / kind / f"{kind}.json").write_text(json.dumps(payload), encoding="utf-8")
    S._known_setting_keys.cache_clear()
    with settings_ctx(profiles_dir=str(tmp_path)):
        err = S._validate_slice_options(_args(set_process=["retraction_length=0.8"]))
        assert err is not None and "printer (machine) setting" in err
        # Point at the filament-level equivalent when there is one.
        assert "filament_retraction_length" in err
        assert "printer (machine) setting" in (
            S._validate_slice_options(_args(set_process=["extruder_clearance_radius=1"])) or ""
        )
        assert S._validate_slice_options(_args(set_process=["wall_loops=4"])) is None
    S._known_setting_keys.cache_clear()


def test_list_settings_does_not_advertise_refused_gcode_keys(tmp_path):
    (tmp_path / "filament").mkdir()
    (tmp_path / "filament" / "f.json").write_text(
        json.dumps({"filament_start_gcode": ["; x"], "filament_flow_ratio": ["0.98"]}), encoding="utf-8"
    )
    S._known_setting_keys.cache_clear()
    catalog = S.setting_catalog(str(tmp_path))
    S._known_setting_keys.cache_clear()
    assert "filament_flow_ratio" in catalog["filament"]
    assert "filament_start_gcode" not in catalog["filament"]


@pytest.mark.parametrize(
    ("blob", "expected"),
    [
        ({"filament": {" hot_plate_temp ": 200}}, "bed temperature override"),
        ({"process": {" machine_start_gcode ": "G28"}}, "cannot be overridden"),
        ({"filament": {" nozzle_temperature ": 500}}, "nozzle temperature override"),
    ],
)
def test_whitespace_padded_settings_json_keys_are_caught_by_safety_checks(blob, expected):
    err = S._validate_slice_options(_args(settings_json=json.dumps(blob)))
    assert err is not None and expected in err


@pytest.mark.parametrize(
    "blob",
    [
        {"process": {"   ": "1"}},
        {"filament": {"": "1"}},
    ],
)
def test_whitespace_only_settings_json_key_is_rejected(blob):
    err = S._validate_slice_options(_args(settings_json=json.dumps(blob)))
    assert err is not None and "empty setting name" in err


@pytest.mark.parametrize(
    "entry",
    ["Hot_Plate_Temp=200", "bed_temperature=200", "Bed_Temperature=200"],
)
def test_mixed_case_and_bed_temperature_keys_use_bed_temp_limit(entry):
    err = S._validate_slice_options(_args(set_filament=[entry]))
    assert err is not None and "bed temperature override" in err


@pytest.mark.parametrize(
    "entry",
    [
        "chamber_temperature=66",
        "chamber_temperature=200",
        "chamber_temperature=-1",
        "chamber_temperatures=66,40",
        "chamber_temp=70",
        "Chamber_Temperature=100",
    ],
)
def test_chamber_temperature_overrides_use_chamber_temp_limit(entry):
    err = S._validate_slice_options(_args(set_filament=[entry]))
    assert err is not None and "chamber temperature override" in err and "0-65°C" in err


@pytest.mark.parametrize(
    "blob",
    [
        {"filament": {"chamber_temperature": 66}},
        {"filament": {"chamber_temperature": [40, 200]}},
        {"filament": {" chamber_temperature ": 100}},
        {"process": {"Chamber_Temperature": "66"}},
    ],
)
def test_settings_json_chamber_temperature_overrides_use_chamber_temp_limit(blob):
    err = S._validate_slice_options(_args(settings_json=json.dumps(blob)))
    assert err is not None and "chamber temperature override" in err and "0-65°C" in err


@pytest.mark.parametrize(
    "entry",
    [
        "chamber_temperature=0",
        "chamber_temperature=65",
        "chamber_temperatures=0,65",
        "chamber_light=100",
    ],
)
def test_safe_chamber_overrides_and_non_temp_chamber_keys_pass(entry):
    assert S._validate_slice_options(_args(set_filament=[entry])) is None


def test_generic_section_overrides_strips_whitespace_padded_settings_json_keys():
    args = _args(
        settings_json=json.dumps(
            {
                "process": {" wall_loops ": 4, "   ": "ignored"},
                "filament": {" hot_plate_temp ": 65},
            }
        )
    )
    assert S._generic_section_overrides(args, "process") == {"wall_loops": "4"}
    assert S._generic_section_overrides(args, "filament") == {"hot_plate_temp": "65"}


@pytest.mark.parametrize(
    "kw",
    [
        {},
        {"settings_json": "{}"},
        {"settings_json": '{"process": {}, "filament": {}}'},
        {"set_process": [], "set_filament": []},
    ],
)
def test_override_safety_skips_resolve_profiles_dir_when_no_overrides(kw):
    from unittest.mock import patch

    with (
        settings_ctx(profiles_dir="/tmp/fake-profiles"),
        patch("bambu_cli.slicer.packed_profiles.resolve_profiles_dir") as mock_resolve,
    ):
        assert S._override_safety_problem(_args(**kw)) is None
        mock_resolve.assert_not_called()


# --- wall_type, coercion, section overrides & unknown-key warnings ----------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("archaic", "classic"),
        ("classic", "classic"),
        ("normal", "normal"),
        ("ARCHAIC", "ARCHAIC"),
        (None, None),
    ],
)
def test_normalize_wall_type_aliases_and_case(raw, expected):
    assert S._normalize_wall_type(raw) == expected


@pytest.mark.parametrize(
    ("base_value", "raw", "expected"),
    [
        (["220"], [210, 220], ["210", "220"]),
        (["0.2"], 0.16, ["0.16"]),
        ("scalar", {"k": 1}, {"k": 1}),
        ("scalar", 4, "4"),
        ("scalar", "[1, 2]", [1, 2]),
    ],
)
def test_coerce_override_value_shapes_non_string_and_scalar_inputs(base_value, raw, expected):
    assert S._coerce_override_value(base_value, raw) == expected


@pytest.mark.parametrize(
    ("kind", "kw", "expected_flag"),
    [
        ("process", {"set_process": ["bad_entry"]}, "--set "),
        ("filament", {"set_filament": ["bad_entry"]}, "--set-filament "),
    ],
)
def test_generic_section_overrides_reports_matching_flag_on_malformed_kv(kind, kw, expected_flag):
    with pytest.raises(ValueError, match=expected_flag):
        S._generic_section_overrides(_args(**kw), kind)


def test_warn_unknown_keys_continues_past_known_keys_and_omits_bogus_hint(caplog):
    import logging

    known = {"wall_loops": "2", "sparse_infill_density": "15%"}
    with caplog.at_level(logging.WARNING, logger="bambu"):
        S._warn_unknown_keys({"wall_loops": "4", "zzzz_unrelated_key": "1"}, known, "process")

    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "zzzz_unrelated_key" in warnings[0]
    assert "did you mean" not in warnings[0]
    assert "XXXX" not in warnings[0]


@pytest.mark.parametrize("bad_key", [None, 123, ["bed_temp"]])
def test_bed_and_chamber_temp_key_predicates_reject_non_strings(bad_key):
    assert S._is_bed_temp_key(bad_key) is False
    assert S._is_chamber_temp_key(bad_key) is False


def test_override_sections_preserves_exact_kind_and_allows_shared_filament_keys(tmp_path):
    args = _args(set_filament=["shared_setting=1"], set_process=["wall_loops=3"])
    sections = S._override_sections(args)
    assert ("filament", {"shared_setting": "1"}) in sections
    assert ("process", {"wall_loops": "3"}) in sections

    for kind, payload in (
        ("machine", {"shared_setting": "0"}),
        ("filament", {"shared_setting": "1"}),
    ):
        (tmp_path / kind).mkdir()
        (tmp_path / kind / f"{kind}.json").write_text(json.dumps(payload), encoding="utf-8")

    S._known_setting_keys.cache_clear()
    try:
        with settings_ctx(profiles_dir=str(tmp_path)):
            assert S._override_safety_problem(_args(set_filament=["shared_setting=1"])) is None
    finally:
        S._known_setting_keys.cache_clear()


# --- profile-dir lookup, safety loop continuation & path helpers ------------


def test_machine_key_problem_empty_profiles_dir_ignores_cwd_profiles(tmp_path, monkeypatch):
    (tmp_path / "machine").mkdir()
    (tmp_path / "machine" / "m.json").write_text(json.dumps({"cwd_only_machine_key": "1"}), encoding="utf-8")
    (tmp_path / "filament").mkdir()
    (tmp_path / "filament" / "f.json").write_text(json.dumps({"filament_printable_area": ["0x0"]}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    S._known_setting_keys.cache_clear()
    try:
        assert S._machine_key_problem("cwd_only_machine_key", "process", "") is None
        err = S._machine_key_problem("printable_area", "process", "")
        assert err is not None and "printer (machine) setting" in err
        assert "filament_printable_area" not in err
    finally:
        S._known_setting_keys.cache_clear()


def test_override_safety_resolves_profiles_dir_and_falls_back_cleanly(tmp_path, monkeypatch):
    from unittest.mock import patch

    from bambu_cli.errors import BambuError

    (tmp_path / "machine").mkdir()
    (tmp_path / "machine" / "m.json").write_text(json.dumps({"custom_hw_flag": "1"}), encoding="utf-8")
    (tmp_path / "XXXX" / "machine").mkdir(parents=True)
    (tmp_path / "XXXX" / "machine" / "m.json").write_text(json.dumps({"xxxx_only_key": "1"}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    S._known_setting_keys.cache_clear()
    try:
        # Empty profiles_dir with overrides does not call resolve_profiles_dir.
        with (
            settings_ctx(profiles_dir=""),
            patch("bambu_cli.slicer.packed_profiles.resolve_profiles_dir") as mock_resolve,
        ):
            assert S._override_safety_problem(_args(set_process=["wall_loops=4"])) is None
            mock_resolve.assert_not_called()

        # Non-empty profiles_dir passes through resolve_profiles_dir and catches machine keys.
        with (
            settings_ctx(profiles_dir="/tmp/opc-root"),
            patch("bambu_cli.slicer.packed_profiles.resolve_profiles_dir", return_value=str(tmp_path)) as mock_resolve,
        ):
            err = S._override_safety_problem(_args(set_process=["custom_hw_flag=1"]))
            assert err is not None and "printer (machine) setting" in err
            mock_resolve.assert_called_once_with("/tmp/opc-root")

        # BambuError from resolve_profiles_dir falls back to "" (never "XXXX").
        with (
            settings_ctx(profiles_dir="/tmp/broken-opc"),
            patch("bambu_cli.slicer.packed_profiles.resolve_profiles_dir", side_effect=BambuError("bad opc")),
        ):
            assert S._override_safety_problem(_args(set_process=["xxxx_only_key=1"])) is None
    finally:
        S._known_setting_keys.cache_clear()


def test_override_safety_continues_after_non_temperature_key():
    err = S._override_safety_problem(_args(set_filament=["wall_loops=3", "nozzle_temperature=500"]))
    assert err is not None and "nozzle temperature override" in err


def test_sliced_output_path_and_directory_helpers(tmp_path):
    import os

    from bambu_cli.paths import path_for_message

    sub = tmp_path / "models"
    sub.mkdir()
    src = sub / "widget.stl"
    src.write_text("solid", encoding="utf-8")

    # Default copies=1 and default output_dir (sibling of input file, not CWD).
    assert S._sliced_output_path(str(src)) == os.path.join(str(sub), "widget_sliced.3mf")
    # Explicit output_dir and copies > 1.
    out_dir = tmp_path / "out"
    assert S._sliced_output_path(str(src), output_dir=str(out_dir), copies=3) == os.path.join(
        str(out_dir), "widget_x3_sliced.3mf"
    )

    assert S._is_directory_input(str(sub)) is True
    assert S._is_directory_input(str(src)) is False
    assert S._is_directory_input(str(tmp_path / "missing.stl")) is False
    assert path_for_message(str(sub)) in S._directory_input_message(str(sub))


# --- _validate_slice_options boundaries & _safe_temp_prefix ----------------


def test_validate_slice_options_defaults_and_exact_numeric_boundaries():
    # Minimal Namespace without copies/infill attributes uses defaults and passes.
    assert S._validate_slice_options(Namespace()) is None

    # Exact inclusive bounds that catch < / <= / 101 off-by-one mutations.
    assert (
        S._validate_slice_options(
            _args(
                infill=100,
                first_layer_height=1.0,
                support_threshold=0,
                fan_speed=0,
                flow_ratio=0.5,
                support_interface_density=100,
            )
        )
        is None
    )
    assert S._validate_slice_options(_args(flow_ratio=1.0)) is None

    infill_err = S._validate_slice_options(_args(infill=101))
    assert infill_err is not None and infill_err.startswith("--infill ")


@pytest.mark.parametrize(
    ("overrides", "expected_prefix"),
    [
        ({"walls": -1}, "--walls "),
        ({"top_layers": -1}, "--top-layers "),
        ({"bottom_layers": -1}, "--bottom-layers "),
        ({"accel_wall": 0}, "--accel-wall "),
        ({"accel_wall_outer": 0}, "--accel-wall-outer "),
        ({"accel_infill": 0}, "--accel-infill "),
        ({"accel_travel": 0}, "--accel-travel "),
        ({"accel_first_layer": 0}, "--accel-first-layer "),
        ({"wall_type": "invalid"}, "--wall-type "),
        ({"set_process": ["no_equals"]}, "Invalid --set "),
        ({"settings_json": "123"}, "--settings-json must be"),
    ],
)
def test_validate_slice_options_exact_flag_and_error_prefixes(overrides, expected_prefix):
    err = S._validate_slice_options(_args(**overrides))
    assert err is not None and err.startswith(expected_prefix)


def test_safe_temp_prefix_sanitization_fallback_and_length():
    assert S._safe_temp_prefix("my_model") == "my_model_"
    assert S._safe_temp_prefix(None) == "tmp_"
    assert S._safe_temp_prefix("") == "tmp_"
    assert S._safe_temp_prefix(" . . ") == "tmp_"
    assert S._safe_temp_prefix(" .foo. ") == "foo_"
    assert S._safe_temp_prefix("XfooX") == "XfooX_"
    assert S._safe_temp_prefix('a\x01b<c>d:e"f/g\\h|i?j*k') == "a_b_c_d_e_f_g_h_i_j_k_"
    bounded = S._safe_temp_prefix("a" * 60)
    assert bounded == ("a" * 48) + "_" and len(bounded) == 49


@pytest.mark.parametrize(
    ("source", "copies", "expected"),
    [
        ("part.stl", 1, "part_sliced.3mf"),
        ("part.STL", 1, "part_sliced.3mf"),
        ("part.step", 1, "part_step_sliced.3mf"),
        ("part.STP", 2, "part_stp_x2_sliced.3mf"),
        ("part.obj", 1, "part_obj_sliced.3mf"),
        ("part.3mf", 1, "part_3mf_sliced.3mf"),
        ("part.3mf", 3, "part_3mf_x3_sliced.3mf"),
        ("part", 1, "part_sliced.3mf"),
        ("part.toolongextension", 1, "part_sliced.3mf"),
        ("C:\\models\\my part.step", 1, "my part_step_sliced.3mf"),
    ],
)
def test_sliced_output_name_tells_source_types_apart(source, copies, expected):
    import os

    assert os.path.basename(S._sliced_output_path(source, ".", copies=copies)) == expected


def test_same_stem_different_source_types_get_different_slice_names():
    names = {S._sliced_output_path(f"a.{ext}", ".") for ext in ("stl", "step", "stp", "obj", "3mf")}
    assert len(names) == 5
