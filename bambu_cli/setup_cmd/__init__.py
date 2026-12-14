"""Setup and preflight commands: guided/non-interactive config creation,
mDNS printer discovery, secure secret storage, and local readiness checks.

This package replaces the former ``bambu_cli/setup_cmd.py`` monolith.
Re-exports below are for convenient imports, not for mock targets. Tests
inject collaborators or patch the focused submodule
(e.g. ``bambu_cli.setup_cmd.preflight.<name>``).
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bambu_cli.setup_cmd.common import (
        _build_setup_config,
        _config_path,
        _default_access_code_file_path,
        _looks_like_placeholder,
        _normalize_model,
        _normalize_nozzle,
        _prompt_access_code_file_path,
        _prompt_secret,
        _prompt_text,
        _prompt_validated,
        _secure_write_json,
        _secure_write_text,
        _setup_file_error,
        _setup_json_error,
        _setup_path_details,
        _setup_summary,
        _validate_setup_access_code_file,
        _write_setup_config,
    )
    from bambu_cli.setup_cmd.config_cmd import (
        _cmd_config,
        _cmd_config_list,
        _cmd_config_remove,
        _cmd_config_show,
        _cmd_config_use,
        _cmd_config_validate,
        _redacted_config,
    )
    from bambu_cli.setup_cmd.migrate import (
        _cmd_migrate_access_code,
        migrate_access_code,
    )
    from bambu_cli.setup_cmd.preflight import (
        _cmd_preflight,
        _file_permission_check,
        _module_available,
        _preflight_result,
        collect_preflight_checks,
    )
    from bambu_cli.setup_cmd.wizard import (
        _cmd_setup,
        _cmd_setup_noninteractive,
        _parse_mdns_printer_identity,
        _service_info_address,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "_build_setup_config": ("bambu_cli.setup_cmd.common", "_build_setup_config"),
    "_config_path": ("bambu_cli.setup_cmd.common", "_config_path"),
    "_default_access_code_file_path": ("bambu_cli.setup_cmd.common", "_default_access_code_file_path"),
    "_looks_like_placeholder": ("bambu_cli.setup_cmd.common", "_looks_like_placeholder"),
    "_normalize_model": ("bambu_cli.setup_cmd.common", "_normalize_model"),
    "_normalize_nozzle": ("bambu_cli.setup_cmd.common", "_normalize_nozzle"),
    "_prompt_access_code_file_path": ("bambu_cli.setup_cmd.common", "_prompt_access_code_file_path"),
    "_prompt_secret": ("bambu_cli.setup_cmd.common", "_prompt_secret"),
    "_prompt_text": ("bambu_cli.setup_cmd.common", "_prompt_text"),
    "_prompt_validated": ("bambu_cli.setup_cmd.common", "_prompt_validated"),
    "_secure_write_json": ("bambu_cli.setup_cmd.common", "_secure_write_json"),
    "_secure_write_text": ("bambu_cli.setup_cmd.common", "_secure_write_text"),
    "_setup_file_error": ("bambu_cli.setup_cmd.common", "_setup_file_error"),
    "_setup_json_error": ("bambu_cli.setup_cmd.common", "_setup_json_error"),
    "_setup_path_details": ("bambu_cli.setup_cmd.common", "_setup_path_details"),
    "_setup_summary": ("bambu_cli.setup_cmd.common", "_setup_summary"),
    "_validate_setup_access_code_file": ("bambu_cli.setup_cmd.common", "_validate_setup_access_code_file"),
    "_write_setup_config": ("bambu_cli.setup_cmd.common", "_write_setup_config"),
    "_cmd_config": ("bambu_cli.setup_cmd.config_cmd", "_cmd_config"),
    "_cmd_config_list": ("bambu_cli.setup_cmd.config_cmd", "_cmd_config_list"),
    "_cmd_config_remove": ("bambu_cli.setup_cmd.config_cmd", "_cmd_config_remove"),
    "_cmd_config_show": ("bambu_cli.setup_cmd.config_cmd", "_cmd_config_show"),
    "_cmd_config_use": ("bambu_cli.setup_cmd.config_cmd", "_cmd_config_use"),
    "_cmd_config_validate": ("bambu_cli.setup_cmd.config_cmd", "_cmd_config_validate"),
    "_redacted_config": ("bambu_cli.setup_cmd.config_cmd", "_redacted_config"),
    "_cmd_migrate_access_code": ("bambu_cli.setup_cmd.migrate", "_cmd_migrate_access_code"),
    "migrate_access_code": ("bambu_cli.setup_cmd.migrate", "migrate_access_code"),
    "_cmd_preflight": ("bambu_cli.setup_cmd.preflight", "_cmd_preflight"),
    "_file_permission_check": ("bambu_cli.setup_cmd.preflight", "_file_permission_check"),
    "_module_available": ("bambu_cli.setup_cmd.preflight", "_module_available"),
    "_preflight_result": ("bambu_cli.setup_cmd.preflight", "_preflight_result"),
    "collect_preflight_checks": ("bambu_cli.setup_cmd.preflight", "collect_preflight_checks"),
    "_cmd_setup": ("bambu_cli.setup_cmd.wizard", "_cmd_setup"),
    "_cmd_setup_noninteractive": ("bambu_cli.setup_cmd.wizard", "_cmd_setup_noninteractive"),
    "_parse_mdns_printer_identity": ("bambu_cli.setup_cmd.wizard", "_parse_mdns_printer_identity"),
    "_service_info_address": ("bambu_cli.setup_cmd.wizard", "_service_info_address"),
}

__all__ = [
    "_build_setup_config",
    "_cmd_config",
    "_cmd_config_list",
    "_cmd_config_remove",
    "_cmd_config_show",
    "_cmd_config_use",
    "_cmd_config_validate",
    "_cmd_migrate_access_code",
    "_cmd_preflight",
    "_cmd_setup",
    "_cmd_setup_noninteractive",
    "_config_path",
    "_default_access_code_file_path",
    "_file_permission_check",
    "_looks_like_placeholder",
    "_module_available",
    "_normalize_model",
    "_normalize_nozzle",
    "_parse_mdns_printer_identity",
    "_preflight_result",
    "_prompt_access_code_file_path",
    "_prompt_secret",
    "_prompt_text",
    "_prompt_validated",
    "_redacted_config",
    "_secure_write_json",
    "_secure_write_text",
    "_service_info_address",
    "_setup_file_error",
    "_setup_json_error",
    "_setup_path_details",
    "_setup_summary",
    "_validate_setup_access_code_file",
    "_write_setup_config",
    "collect_preflight_checks",
    "migrate_access_code",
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
