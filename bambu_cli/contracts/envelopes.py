"""Shared JSON envelopes and version contract."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec


@dataclass(frozen=True)
class OkEnvelope(Contract):
    """Minimum shape every successful command shares."""

    schema_name: ClassVar[str] = "ok_envelope"
    schema_title: ClassVar[str] = "platecli JSON ok envelope"

    status: str
    command: str = spec(required=True, min_length=1)


@dataclass(frozen=True)
class ErrorEnvelope(Contract):
    """Minimum shape every failed command shares.

    ``next_command`` is the recovery hint agents follow; ``detail`` carries the
    failing sub-command's own error payload when a pipeline stage failed.
    """

    schema_name: ClassVar[str] = "error_envelope"
    schema_title: ClassVar[str] = "platecli JSON error envelope"
    keep_none: ClassVar[frozenset[str]] = frozenset({"next_command"})

    status: Literal["error"]
    command: str = spec(required=True, min_length=1)
    exit_code: int = spec(required=True)
    error: str = spec(required=True)
    failed_step: str | None = None
    printer_error_code: int | None = None
    printer_error_code_hex: str | None = None
    next_command: list[str] | None = None
    detail: dict[str, Any] | None = None


@dataclass(frozen=True)
class Version(Contract):
    """``--version``. The one strict schema: nothing else may appear."""

    schema_name: ClassVar[str] = "version"
    schema_title: ClassVar[str] = "platecli --version envelope"
    additional_properties: ClassVar[bool] = False

    status: Literal["ok"]
    command: Literal["version"]
    version: str = spec(required=True, min_length=1)
