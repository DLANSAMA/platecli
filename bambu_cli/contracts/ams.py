"""AMS state and filament-control contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Literal

from bambu_cli.contracts.base import Contract


@dataclass(frozen=True)
class AmsTray:
    keep_none: ClassVar[frozenset[str]] = frozenset({"type", "color", "remain"})

    slot: int | None = None
    type: str | None = None
    color: str | None = None
    remain: int | None = None
    empty: bool | None = None
    active: bool | None = None


@dataclass(frozen=True)
class AmsUnit:
    keep_none: ClassVar[frozenset[str]] = frozenset({"humidity", "temp"})

    id: int | None = None
    humidity: int | None = None
    temp: float | None = None
    trays: list[AmsTray] | None = None


@dataclass(frozen=True)
class AmsState:
    keep_none: ClassVar[frozenset[str]] = frozenset({"active_tray", "external_tray"})

    active_tray: int | None = None
    units: list[AmsUnit] | None = None
    external_tray: AmsTray | None = None


@dataclass(frozen=True)
class AmsStatus(Contract):
    schema_name: ClassVar[str] = "ams_status"
    schema_title: ClassVar[str] = "platecli ams status success envelope"

    keep_none: ClassVar[frozenset[str]] = frozenset({"ams"})

    status: Literal["ok"]
    command: Literal["ams"]
    ams: AmsState | None = None


@dataclass(frozen=True)
class AmsSet(Contract):
    schema_name: ClassVar[str] = "ams_set"
    schema_title: ClassVar[str] = "platecli ams set success envelope"

    status: Literal["ams_filament_set"]
    command: Literal["ams"]
    unit: int
    slot: int
    tray_type: str
    set: bool
    applied: bool = False


@dataclass(frozen=True)
class AmsChange(Contract):
    schema_name: ClassVar[str] = "ams_change"
    schema_title: ClassVar[str] = "platecli ams change success or confirmation envelope"

    status: Literal["ams_tray_changed", "confirmation_required"]
    command: Literal["ams"]
    changed: bool
    #: True when the printer's report confirmed the effect; AMS commands carry
    #: no MQTT ack, so read-back is the verification. An effect that is never
    #: seen is an error envelope (exit 6, `sent: true`), not `false` here.
    applied: bool = False
    next_command: list[str] | None = None


@dataclass(frozen=True)
class AmsRetryLoad(Contract):
    """Runout recovery: `ams_control` `resume` — the printer auto-matches a backup spool."""

    schema_name: ClassVar[str] = "ams_retry_load"
    schema_title: ClassVar[str] = "platecli ams retry-load success or confirmation envelope"

    status: Literal["ams_retry_load", "confirmation_required"]
    command: Literal["ams"]
    #: True when the printer went back to printing (the auto-match fed a
    #: backup spool). Read-back verified, as AMS commands carry no MQTT ack.
    resumed: bool
    applied: bool = False
    next_command: list[str] | None = None
