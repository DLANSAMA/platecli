"""Printer subcommand handlers (status, upload, print, doctor, ...).

Re-exports are for convenient imports and CLI dispatch
(``bambu_cli.cli._resolve_command``), not for mock targets. Tests inject
collaborators or patch the focused submodule where the name is defined/used.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bambu_cli.commands.ams import cmd_ams
    from bambu_cli.commands.device import (
        cmd_light,
        cmd_pause,
        cmd_resume,
        cmd_stop,
    )
    from bambu_cli.commands.doctor import (
        _offer_pin_fingerprint,
        cmd_doctor,
    )
    from bambu_cli.commands.files import (
        cmd_delete,
        cmd_files,
        cmd_upload,
    )
    from bambu_cli.commands.gcode import cmd_gcode
    from bambu_cli.commands.go import cmd_go
    from bambu_cli.commands.orient import cmd_orient, cmd_preview
    from bambu_cli.commands.print_cmd import cmd_print
    from bambu_cli.commands.setup_wrappers import (
        cmd_config,
        cmd_download,
        cmd_job,
        cmd_preflight,
        cmd_setup,
        cmd_slice,
    )
    from bambu_cli.commands.snapshot import cmd_snapshot
    from bambu_cli.commands.status import cmd_status
    from bambu_cli.commands.tui_cmd import cmd_tui

_EXPORTS: dict[str, tuple[str, str]] = {
    "cmd_ams": ("bambu_cli.commands.ams", "cmd_ams"),
    "cmd_light": ("bambu_cli.commands.device", "cmd_light"),
    "cmd_pause": ("bambu_cli.commands.device", "cmd_pause"),
    "cmd_resume": ("bambu_cli.commands.device", "cmd_resume"),
    "cmd_stop": ("bambu_cli.commands.device", "cmd_stop"),
    "_offer_pin_fingerprint": ("bambu_cli.commands.doctor", "_offer_pin_fingerprint"),
    "cmd_doctor": ("bambu_cli.commands.doctor", "cmd_doctor"),
    "cmd_delete": ("bambu_cli.commands.files", "cmd_delete"),
    "cmd_files": ("bambu_cli.commands.files", "cmd_files"),
    "cmd_upload": ("bambu_cli.commands.files", "cmd_upload"),
    "cmd_gcode": ("bambu_cli.commands.gcode", "cmd_gcode"),
    "cmd_go": ("bambu_cli.commands.go", "cmd_go"),
    "cmd_orient": ("bambu_cli.commands.orient", "cmd_orient"),
    "cmd_preview": ("bambu_cli.commands.orient", "cmd_preview"),
    "cmd_print": ("bambu_cli.commands.print_cmd", "cmd_print"),
    "cmd_config": ("bambu_cli.commands.setup_wrappers", "cmd_config"),
    "cmd_download": ("bambu_cli.commands.setup_wrappers", "cmd_download"),
    "cmd_job": ("bambu_cli.commands.setup_wrappers", "cmd_job"),
    "cmd_preflight": ("bambu_cli.commands.setup_wrappers", "cmd_preflight"),
    "cmd_setup": ("bambu_cli.commands.setup_wrappers", "cmd_setup"),
    "cmd_slice": ("bambu_cli.commands.setup_wrappers", "cmd_slice"),
    "cmd_snapshot": ("bambu_cli.commands.snapshot", "cmd_snapshot"),
    "cmd_status": ("bambu_cli.commands.status", "cmd_status"),
    "cmd_tui": ("bambu_cli.commands.tui_cmd", "cmd_tui"),
}

__all__ = [
    "_offer_pin_fingerprint",
    "cmd_ams",
    "cmd_config",
    "cmd_delete",
    "cmd_doctor",
    "cmd_download",
    "cmd_files",
    "cmd_gcode",
    "cmd_go",
    "cmd_job",
    "cmd_light",
    "cmd_orient",
    "cmd_pause",
    "cmd_preflight",
    "cmd_preview",
    "cmd_print",
    "cmd_resume",
    "cmd_setup",
    "cmd_slice",
    "cmd_snapshot",
    "cmd_status",
    "cmd_stop",
    "cmd_tui",
    "cmd_upload",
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
