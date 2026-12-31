"""Setup, config, preflight, migration, and doctor contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec


@dataclass(frozen=True)
class PreflightCheck:
    """One `preflight` result row."""

    status: str
    name: str
    message: str
    detail: dict[str, Any] | None = None


@dataclass(frozen=True)
class PrinterProfileSummary:
    """One configured printer profile in `plate config list --json`."""

    name: str
    default: bool
    printer_ip: str | None = None
    model: str | None = None
    nozzle: str | None = None
    access_code_storage: Literal["file", "inline", "none"] | None = None


@dataclass(frozen=True)
class Setup(Contract):
    """``setup`` reports *whether* things are configured, never their values."""

    schema_name: ClassVar[str] = "setup"
    schema_title: ClassVar[str] = "platecli setup summary envelope"
    schema_description: ClassVar[str] = (
        "Reports whether each setting is configured rather than its value, so the summary stays safe to paste into a bug report. The access code itself is never included; access_code_storage says only where it lives. The printer certificate fingerprint is a public hash, shown so it can be checked against the printer; cert_fingerprint_source says whether it was given, kept from the earlier config, or captured from the printer during this setup."
    )
    keep_none: ClassVar[frozenset[str]] = frozenset({"model", "nozzle"})

    status: Literal["configured"]
    command: Literal["setup"]
    config_path: str
    printer_ip_configured: bool
    serial_configured: bool
    access_code_storage: Literal["file", "inline"]
    model: str | None = None
    nozzle: str | None = None
    orca_slicer_configured: bool = spec(required=True, default=False)
    profiles_dir_configured: bool = spec(required=True, default=False)
    cert_fingerprint_configured: bool = spec(required=True, default=False)
    insecure_tls: bool = spec(required=True, default=False)
    access_code_file: str | None = None
    printer: str | None = None
    cert_fingerprint: str | None = None
    cert_fingerprint_source: Literal["given", "kept", "captured"] | None = None
    config_backup: str | None = None
    reset_keys: list[str] | None = None
    warnings: list[str] | None = None


@dataclass(frozen=True)
class ConfigCmd(Contract):
    schema_name: ClassVar[str] = "config_cmd"
    schema_title: ClassVar[str] = "platecli config show/validate/list/use/remove envelope"

    status: str
    command: Literal["config"]
    action: Literal["show", "validate", "list", "use", "remove"]
    config_path: str | None = None
    config: dict[str, Any] | None = None
    exit_code: int | None = None
    ok: bool | None = None
    errors: int | None = None
    warnings: int | None = None
    strict: bool | None = None
    checks: list[Any] | None = None
    printer: str | None = None
    default_printer: str | None = None
    printers: list[PrinterProfileSummary] | None = None
    removed: str | None = None
    removed_secret_file: str | None = None
    remaining_printers: list[str] | None = None
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Preflight(Contract):
    schema_name: ClassVar[str] = "preflight"
    schema_title: ClassVar[str] = "platecli preflight result envelope"

    status: str
    command: Literal["preflight"]
    checks: list[PreflightCheck] = spec(required=True, default_factory=list)


@dataclass(frozen=True)
class MigrateAccessCode(Contract):
    schema_name: ClassVar[str] = "migrate_access_code"
    schema_title: ClassVar[str] = "platecli setup --migrate-access-code envelope"
    schema_description: ClassVar[str] = (
        "Result of moving an inline access_code out of config.json into a separate secret file. "
        "Never includes the access code value itself."
    )

    status: Literal["migrated", "noop", "error"]
    command: Literal["migrate-access-code"]
    config_path: str | None = None
    access_code_file: str | None = None
    reason: str | None = None
    printer: str | None = None
    config_backup: str | None = None


@dataclass(frozen=True)
class Doctor(Contract):
    schema_name: ClassVar[str] = "doctor"
    schema_title: ClassVar[str] = "platecli doctor result envelope"
    keep_none: ClassVar[frozenset[str]] = frozenset({"certificate_fingerprint", "developer_mode", "reported_model"})

    status: str
    command: Literal["doctor"]
    checks: list[Any] | None = None
    certificate_fingerprint: str | None = None
    printer_reachable: bool | None = None
    developer_mode: bool | None = spec(
        default=None,
        description=(
            "Whether the printer's MQTT report asks for signed LAN commands. false: Developer Mode is off "
            "(print starts and controls are refused or dropped; doctor still exits 0). true: the report shows "
            "no authorization requirement. "
            "null: the report does not say (the firmware did not report it)."
        ),
    )
    reported_model: str | None = spec(
        default=None,
        description=(
            "The model key (for example H2DPRO) the printer's get_version reply names, or null when the "
            "firmware reports no recognisable product name."
        ),
    )
    slicer_ready: bool | None = spec(
        default=None,
        description=(
            "Whether OrcaSlicer and its BBL profiles are ready for slicing. false does not fail doctor "
            "because pre-sliced .gcode and .gcode.3mf files still print without OrcaSlicer."
        ),
    )
    slicer_warning: str | None = spec(
        default=None,
        description="Diagnostic message (including install steps) when OrcaSlicer or its profiles are missing.",
    )
