"""Typed contracts for every ``--json`` payload platecli emits.

``docs/schemas/*.json`` is generated from these models by
``scripts/gen_schemas.py``; CI regenerates and diffs, so a schema can never
drift from the code that produces it. Change a payload here, regenerate, commit
both.

Serialization stays in ``bambu_cli.utils.emit_json`` — it applies credential
redaction and home-directory compaction to every emitted string, and nothing
here may bypass it. See ``base.py`` for why these are stdlib dataclasses rather
than pydantic models.

Models are split into domain submodules and exposed lazily via PEP 562 so a
command only compiles the dataclasses it actually emits.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bambu_cli.contracts.ams import (
        AmsChange,
        AmsRetryLoad,
        AmsSet,
        AmsState,
        AmsStatus,
        AmsTray,
        AmsUnit,
    )
    from bambu_cli.contracts.base import Contract, all_contracts
    from bambu_cli.contracts.device import (
        Gcode,
        Light,
        Pause,
        Resume,
        Snapshot,
        Stop,
    )
    from bambu_cli.contracts.envelopes import (
        ErrorEnvelope,
        OkEnvelope,
        Version,
    )
    from bambu_cli.contracts.files import (
        CatalogFile,
        Delete,
        Download,
        FileList,
        Files,
        RemoteFile,
        Upload,
    )
    from bambu_cli.contracts.job import (
        Go,
        JobError,
        JobOk,
        Print,
        Tui,
    )
    from bambu_cli.contracts.setup import (
        ConfigCmd,
        Doctor,
        MigrateAccessCode,
        Preflight,
        PreflightCheck,
        PrinterProfileSummary,
        Setup,
    )
    from bambu_cli.contracts.slicer import (
        FilamentSettings,
        Orient,
        Orientation,
        OrientFace,
        Preview,
        ProcessSettings,
        Slice,
        SliceListSettings,
    )
    from bambu_cli.contracts.status import (
        PrinterAlert,
        PrinterState,
        Status,
        StatusEvent,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "AmsChange": ("bambu_cli.contracts.ams", "AmsChange"),
    "AmsRetryLoad": ("bambu_cli.contracts.ams", "AmsRetryLoad"),
    "AmsSet": ("bambu_cli.contracts.ams", "AmsSet"),
    "AmsState": ("bambu_cli.contracts.ams", "AmsState"),
    "AmsStatus": ("bambu_cli.contracts.ams", "AmsStatus"),
    "AmsTray": ("bambu_cli.contracts.ams", "AmsTray"),
    "AmsUnit": ("bambu_cli.contracts.ams", "AmsUnit"),
    "CatalogFile": ("bambu_cli.contracts.files", "CatalogFile"),
    "ConfigCmd": ("bambu_cli.contracts.setup", "ConfigCmd"),
    "Contract": ("bambu_cli.contracts.base", "Contract"),
    "Delete": ("bambu_cli.contracts.files", "Delete"),
    "Doctor": ("bambu_cli.contracts.setup", "Doctor"),
    "Download": ("bambu_cli.contracts.files", "Download"),
    "ErrorEnvelope": ("bambu_cli.contracts.envelopes", "ErrorEnvelope"),
    "FilamentSettings": ("bambu_cli.contracts.slicer", "FilamentSettings"),
    "FileList": ("bambu_cli.contracts.files", "FileList"),
    "Files": ("bambu_cli.contracts.files", "Files"),
    "Gcode": ("bambu_cli.contracts.device", "Gcode"),
    "Go": ("bambu_cli.contracts.job", "Go"),
    "JobError": ("bambu_cli.contracts.job", "JobError"),
    "JobOk": ("bambu_cli.contracts.job", "JobOk"),
    "Light": ("bambu_cli.contracts.device", "Light"),
    "MigrateAccessCode": ("bambu_cli.contracts.setup", "MigrateAccessCode"),
    "OkEnvelope": ("bambu_cli.contracts.envelopes", "OkEnvelope"),
    "Orient": ("bambu_cli.contracts.slicer", "Orient"),
    "OrientFace": ("bambu_cli.contracts.slicer", "OrientFace"),
    "Orientation": ("bambu_cli.contracts.slicer", "Orientation"),
    "Pause": ("bambu_cli.contracts.device", "Pause"),
    "Preflight": ("bambu_cli.contracts.setup", "Preflight"),
    "PreflightCheck": ("bambu_cli.contracts.setup", "PreflightCheck"),
    "Preview": ("bambu_cli.contracts.slicer", "Preview"),
    "Print": ("bambu_cli.contracts.job", "Print"),
    "PrinterAlert": ("bambu_cli.contracts.status", "PrinterAlert"),
    "PrinterProfileSummary": ("bambu_cli.contracts.setup", "PrinterProfileSummary"),
    "PrinterState": ("bambu_cli.contracts.status", "PrinterState"),
    "ProcessSettings": ("bambu_cli.contracts.slicer", "ProcessSettings"),
    "RemoteFile": ("bambu_cli.contracts.files", "RemoteFile"),
    "Resume": ("bambu_cli.contracts.device", "Resume"),
    "Setup": ("bambu_cli.contracts.setup", "Setup"),
    "Slice": ("bambu_cli.contracts.slicer", "Slice"),
    "SliceListSettings": ("bambu_cli.contracts.slicer", "SliceListSettings"),
    "Snapshot": ("bambu_cli.contracts.device", "Snapshot"),
    "Status": ("bambu_cli.contracts.status", "Status"),
    "StatusEvent": ("bambu_cli.contracts.status", "StatusEvent"),
    "Stop": ("bambu_cli.contracts.device", "Stop"),
    "Tui": ("bambu_cli.contracts.job", "Tui"),
    "Upload": ("bambu_cli.contracts.files", "Upload"),
    "Version": ("bambu_cli.contracts.envelopes", "Version"),
    "all_contracts": ("bambu_cli.contracts.base", "all_contracts"),
}

__all__ = [
    "AmsChange",
    "AmsRetryLoad",
    "AmsSet",
    "AmsState",
    "AmsStatus",
    "AmsTray",
    "AmsUnit",
    "CatalogFile",
    "ConfigCmd",
    "Contract",
    "Delete",
    "Doctor",
    "Download",
    "ErrorEnvelope",
    "FilamentSettings",
    "FileList",
    "Files",
    "Gcode",
    "Go",
    "JobError",
    "JobOk",
    "Light",
    "MigrateAccessCode",
    "OkEnvelope",
    "Orient",
    "OrientFace",
    "Orientation",
    "Pause",
    "Preflight",
    "PreflightCheck",
    "Preview",
    "Print",
    "PrinterAlert",
    "PrinterProfileSummary",
    "PrinterState",
    "ProcessSettings",
    "RemoteFile",
    "Resume",
    "Setup",
    "Slice",
    "SliceListSettings",
    "Snapshot",
    "Status",
    "StatusEvent",
    "Stop",
    "Tui",
    "Upload",
    "Version",
    "all_contracts",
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
