"""Print, orchestrated job, and interactive refusal contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec

if TYPE_CHECKING:
    from bambu_cli.contracts.slicer import Orientation


@dataclass(frozen=True)
class Print(Contract):
    schema_name: ClassVar[str] = "print"
    schema_title: ClassVar[str] = "platecli print success or confirmation envelope"

    status: str
    command: Literal["print"]
    file: str
    printed: bool | None = None
    dry_run: bool | None = None
    next_command: list[str] | None = None
    plate: int | None = spec(default=None, description="Plate of the 3MF sent to print (Metadata/plate_<n>.gcode).")


@dataclass(frozen=True)
class JobOk(Contract):
    schema_name: ClassVar[str] = "job_ok"
    schema_title: ClassVar[str] = "platecli job/send success or dry-run envelope"

    status: str
    command: str = spec(required=True, min_length=1)
    steps: dict[str, Any] | None = None
    source: str | None = None
    local_path: str | None = None
    remote_path: str | None = None
    size_verified: bool | None = spec(
        default=None,
        description="False when the printer omitted FTPS SIZE after upload.",
    )
    replaced: bool | None = spec(
        default=None, description="True when the upload replaced a file of the same name on the printer."
    )
    print_started: bool | None = None
    dry_run: bool | None = None
    copies_ignored: bool | None = None
    plate: int | None = spec(default=None, description="Plate of a pre-sliced 3MF chosen for printing.")
    plates: list[int] | None = spec(
        default=None, description="Plates of the sliced file when the copies did not fit on one."
    )
    plan_fingerprint: str | None = spec(
        default=None,
        description=(
            "SHA-256 of the canonical plan (printer, source, local file content, slice and print options). "
            "Pass it to --expect-plan on the real run to refuse if anything changed since review."
        ),
    )
    orientation: Orientation | None = spec(default=None, description="How a sliced model was stood on the bed.")


@dataclass(frozen=True)
class JobError(Contract):
    """``job``/``send`` failure: the error envelope plus pipeline progress.

    The extra fields say how far the pipeline got before failing, so an agent
    can resume rather than restart.
    """

    schema_name: ClassVar[str] = "job_error"
    schema_title: ClassVar[str] = "platecli job/send error envelope (summary + error fields)"
    keep_none: ClassVar[frozenset[str]] = frozenset(
        {
            "source",
            "normalized_source",
            "downloaded_path",
            "extracted_path",
            "archive_entry",
            "printable_path",
            "remote_name",
            "workdir",
            "next_command",
            # null when the print command was sent but never acknowledged:
            # the printer may be printing, so neither true nor false is known.
            "printed",
        }
    )

    status: Literal["error"]
    command: str = spec(required=True, min_length=1)
    exit_code: int = spec(required=True)
    error: str = spec(required=True)
    failed_step: str = spec(required=True, min_length=1)
    printer_error_code: int | None = None
    printer_error_code_hex: str | None = None
    source: str | None = None
    normalized_source: str | None = None
    downloaded_path: str | None = None
    extracted_path: str | None = None
    archive_entry: str | None = None
    printable_path: str | None = None
    remote_name: str | None = None
    printed: bool | None = None
    uploaded: bool | None = None
    dry_run: bool | None = None
    upload_only: bool | None = None
    workdir: str | None = None
    next_command: list[str] | None = None
    would_download: bool | None = None
    would_extract: bool | None = None
    would_slice: bool | None = None
    would_upload: bool | None = None
    would_print: bool | None = None
    copies_ignored: bool | None = None
    plates: list[int] | None = None
    plan_fingerprint: str | None = None


@dataclass(frozen=True)
class Tui(Contract):
    """``tui`` is a full-screen Textual UI: ``--json`` only ever reports refusal.

    Same shape as :class:`Go` — both are human-only front-ends with no machine
    contract (AGENTS.md), so the only payload either can emit is the refusal.
    """

    schema_name: ClassVar[str] = "tui"
    schema_title: ClassVar[str] = "platecli tui error envelope (interactive command; --json always errors)"

    status: Literal["error"]
    command: Literal["tui"]
    exit_code: Literal[5]
    error: str = spec(required=True, min_length=1)
    failed_step: Literal["parse"] = spec(required=True, default="parse")


@dataclass(frozen=True)
class Go(Contract):
    """``go`` is an interactive wizard: ``--json`` only ever reports refusal."""

    schema_name: ClassVar[str] = "go"
    schema_title: ClassVar[str] = "platecli go error envelope (interactive command; --json always errors)"

    status: Literal["error"]
    command: Literal["go"]
    exit_code: Literal[5]
    error: str = spec(required=True, min_length=1)
    failed_step: Literal["parse"] = spec(required=True, default="parse")
