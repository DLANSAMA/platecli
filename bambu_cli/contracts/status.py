"""Printer status and monitor event contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec

if TYPE_CHECKING:
    from bambu_cli.contracts.ams import AmsState


@dataclass(frozen=True)
class PrinterAlert:
    """One decoded `print_error` or `hms` alert."""

    code: str
    source: Literal["print_error", "hms"]
    severity: str
    summary: str
    hint: str
    known: bool


@dataclass(frozen=True)
class PrinterState:
    """Normalised printer state under `status.printer`."""

    gcode_state: str | None = None
    mc_percent: float | None = None
    bed_temper: float | None = None
    bed_target_temper: float | None = None
    nozzle_temper: float | None = None
    nozzle_target_temper: float | None = None
    cooling_fan_speed: float | None = None
    wifi_signal: str | None = None
    sw_ver: str | None = None
    hw_ver: str | None = None


@dataclass(frozen=True)
class Status(Contract):
    schema_name: ClassVar[str] = "status"
    schema_title: ClassVar[str] = "platecli status success envelope"
    schema_description: ClassVar[str] = (
        "JSON output of `plate status --json`. Guaranteed printer fields live under `printer` "
        "(never flattened onto the envelope). Firmware extras stay on `printer` as additional "
        "properties. `ams` is the normalised tray view for --ams-mapping."
    )
    keep_none: ClassVar[frozenset[str]] = frozenset({"ams", "developer_mode"})

    status: Literal["ok"]
    command: Literal["status"]
    printer: PrinterState | None = spec(
        default=None,
        required=True,
        description=(
            "Complete printer state. Merged from the MQTT report topic and guaranteed to be a full "
            "snapshot, never a partial delta; the command fails with exit code 6 rather than emitting "
            "an incomplete object. Extra firmware keys stay here, not on the envelope."
        ),
        requires_keys=("gcode_state", "mc_percent", "bed_temper", "nozzle_temper"),
    )
    ams: AmsState | None = spec(
        default=None,
        description="Normalised AMS trays and external spool for --ams-mapping; null when the printer has no AMS.",
    )
    developer_mode: bool | None = spec(
        default=None,
        description=(
            "Whether the printer's report asks for signed LAN commands. false: Developer Mode is off, so "
            "status works but print starts and controls are refused or dropped. true: the report shows no "
            "authorization requirement (Developer Mode is on, or the firmware does not ask for it). null: the printer's "
            "report does not say (the firmware did not report it)."
        ),
    )
    alerts: list[PrinterAlert] | None = spec(
        default=None,
        description="Decoded active `print_error` and `hms` alerts; omitted when no alerts are active.",
    )


@dataclass(frozen=True)
class StatusEvent(Contract):
    """One NDJSON line from ``status --monitor --json``."""

    schema_name: ClassVar[str] = "status_event"
    schema_title: ClassVar[str] = "platecli status --monitor NDJSON event"

    event: Literal["update", "terminal"]
    command: Literal["status"]
    gcode_state: str
    mc_percent: int
    alerts: list[PrinterAlert] | None = spec(
        default=None,
        description="Decoded active `print_error` and `hms` alerts; omitted when no alerts are active.",
    )
    job_seen: bool | None = spec(
        default=None,
        description="On a `terminal` event: whether a print was seen running. False means the state is left over "
        "from an earlier job.",
    )
