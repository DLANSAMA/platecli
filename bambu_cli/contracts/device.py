"""Device control, G-code, and camera snapshot contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec


@dataclass(frozen=True)
class Light(Contract):
    schema_name: ClassVar[str] = "light"
    schema_title: ClassVar[str] = "platecli light success envelope"

    status: Literal["light_changed"]
    command: Literal["light"]
    action: Literal["on", "off"]
    changed: bool


@dataclass(frozen=True)
class Pause(Contract):
    schema_name: ClassVar[str] = "pause"
    schema_title: ClassVar[str] = "platecli pause success or confirmation envelope"

    status: Literal["paused", "confirmation_required"]
    command: Literal["pause"]
    paused: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Resume(Contract):
    schema_name: ClassVar[str] = "resume"
    schema_title: ClassVar[str] = "platecli resume success or confirmation envelope"

    status: Literal["resumed", "confirmation_required"]
    command: Literal["resume"]
    resumed: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Stop(Contract):
    schema_name: ClassVar[str] = "stop"
    schema_title: ClassVar[str] = "platecli stop success or confirmation envelope"

    status: Literal["stopped", "confirmation_required"]
    command: Literal["stop"]
    stopped: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Gcode(Contract):
    schema_name: ClassVar[str] = "gcode"
    schema_title: ClassVar[str] = "platecli gcode success or confirmation envelope"

    status: str
    command: Literal["gcode"]
    gcode: str
    sent: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Snapshot(Contract):
    schema_name: ClassVar[str] = "snapshot"
    schema_title: ClassVar[str] = "platecli snapshot success envelope"

    status: Literal["saved"]
    command: Literal["snapshot"]
    output: str = spec(required=True, min_length=1)
    size_bytes: int = spec(required=True)
    captured_at: str = spec(
        required=True,
        description="ISO-8601 UTC timestamp of capture (e.g. 2026-07-24T19:15:30Z)",
    )
    sha256: str = spec(
        required=True,
        description="Hex SHA-256 digest of the captured JPEG bytes; use to verify a capture is new",
    )
    method: str | None = None
    camera_image: str | None = None
    docker_container: str | None = None
