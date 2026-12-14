"""OrcaSlicer integration: option validation, profiles, STEP conversion,
subprocess run, and the `slice` command.

Re-exports are for convenient imports, not for mock targets. Tests inject
collaborators or patch the focused submodule where the name is defined/used
(e.g. ``bambu_cli.slicer.step_convert.subprocess``).
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bambu_cli.slicer.cmd import cmd_slice
    from bambu_cli.slicer.options import (
        _coerce_override_value,
        _directory_input_message,
        _generic_section_overrides,
        _is_directory_input,
        _known_setting_keys,
        _normalize_wall_type,
        _override_safety_problem,
        _parse_kv_overrides,
        _safe_temp_prefix,
        _sliced_output_path,
        _validate_slice_options,
        setting_catalog,
    )
    from bambu_cli.slicer.orca import (
        _build_orcaslicer_cmd,
        _run_orcaslicer,
    )
    from bambu_cli.slicer.output import (
        SliceOutcome,
        SliceResult,
        _classify_slice_result,
        _finalize_slice,
        _is_valid_sliced_3mf,
    )
    from bambu_cli.slicer.profiles import (
        _create_temp_machine,
        _create_temp_profiles,
        _discover_process_profile,
        _process_profile_compatible,
        _profiles_dir_diagnostic,
        _slicer_executable_problem,
    )
    from bambu_cli.slicer.step_convert import (
        GMSH_MESH_SCALE,
        _convert_step_to_stl,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "cmd_slice": ("bambu_cli.slicer.cmd", "cmd_slice"),
    "_coerce_override_value": ("bambu_cli.slicer.options", "_coerce_override_value"),
    "_directory_input_message": ("bambu_cli.slicer.options", "_directory_input_message"),
    "_generic_section_overrides": ("bambu_cli.slicer.options", "_generic_section_overrides"),
    "_is_directory_input": ("bambu_cli.slicer.options", "_is_directory_input"),
    "_known_setting_keys": ("bambu_cli.slicer.options", "_known_setting_keys"),
    "_normalize_wall_type": ("bambu_cli.slicer.options", "_normalize_wall_type"),
    "_override_safety_problem": ("bambu_cli.slicer.options", "_override_safety_problem"),
    "_parse_kv_overrides": ("bambu_cli.slicer.options", "_parse_kv_overrides"),
    "_safe_temp_prefix": ("bambu_cli.slicer.options", "_safe_temp_prefix"),
    "_sliced_output_path": ("bambu_cli.slicer.options", "_sliced_output_path"),
    "_validate_slice_options": ("bambu_cli.slicer.options", "_validate_slice_options"),
    "setting_catalog": ("bambu_cli.slicer.options", "setting_catalog"),
    "_build_orcaslicer_cmd": ("bambu_cli.slicer.orca", "_build_orcaslicer_cmd"),
    "_run_orcaslicer": ("bambu_cli.slicer.orca", "_run_orcaslicer"),
    "SliceOutcome": ("bambu_cli.slicer.output", "SliceOutcome"),
    "SliceResult": ("bambu_cli.slicer.output", "SliceResult"),
    "_classify_slice_result": ("bambu_cli.slicer.output", "_classify_slice_result"),
    "_finalize_slice": ("bambu_cli.slicer.output", "_finalize_slice"),
    "_is_valid_sliced_3mf": ("bambu_cli.slicer.output", "_is_valid_sliced_3mf"),
    "_create_temp_machine": ("bambu_cli.slicer.profiles", "_create_temp_machine"),
    "_create_temp_profiles": ("bambu_cli.slicer.profiles", "_create_temp_profiles"),
    "_discover_process_profile": ("bambu_cli.slicer.profiles", "_discover_process_profile"),
    "_process_profile_compatible": ("bambu_cli.slicer.profiles", "_process_profile_compatible"),
    "_profiles_dir_diagnostic": ("bambu_cli.slicer.profiles", "_profiles_dir_diagnostic"),
    "_slicer_executable_problem": ("bambu_cli.slicer.profiles", "_slicer_executable_problem"),
    "GMSH_MESH_SCALE": ("bambu_cli.slicer.step_convert", "GMSH_MESH_SCALE"),
    "_convert_step_to_stl": ("bambu_cli.slicer.step_convert", "_convert_step_to_stl"),
}

__all__ = [
    "GMSH_MESH_SCALE",
    "SliceOutcome",
    "SliceResult",
    "_build_orcaslicer_cmd",
    "_classify_slice_result",
    "_coerce_override_value",
    "_convert_step_to_stl",
    "_create_temp_machine",
    "_create_temp_profiles",
    "_directory_input_message",
    "_discover_process_profile",
    "_finalize_slice",
    "_generic_section_overrides",
    "_is_directory_input",
    "_is_valid_sliced_3mf",
    "_known_setting_keys",
    "_normalize_wall_type",
    "_override_safety_problem",
    "_parse_kv_overrides",
    "_process_profile_compatible",
    "_profiles_dir_diagnostic",
    "_run_orcaslicer",
    "_safe_temp_prefix",
    "_sliced_output_path",
    "_slicer_executable_problem",
    "_validate_slice_options",
    "cmd_slice",
    "setting_catalog",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
