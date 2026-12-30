"""File listing, upload, download, and deletion contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import ClassVar, Literal

from bambu_cli.contracts.base import Contract, spec


@dataclass(frozen=True)
class RemoteFile:
    """One entry in the `files` listing."""

    name: str
    path: str


@dataclass(frozen=True)
class CatalogFile:
    """One entry in a `--list-files` catalog (Printables model or ZIP archive)."""

    index: int = spec(required=True, minimum=1)
    name: str = spec(required=True, min_length=1)
    format: str = spec(required=True, min_length=1)
    size_bytes: int = spec(required=True, minimum=0)
    default: bool = spec(required=True, default=False)
    archive_path: str | None = None


@dataclass(frozen=True)
class Files(Contract):
    schema_name: ClassVar[str] = "files"
    schema_title: ClassVar[str] = "platecli files listing envelope"

    status: Literal["ok"]
    command: Literal["files"]
    count: int = spec(required=True, minimum=0)
    files: list[RemoteFile] = spec(required=True, default_factory=list)


@dataclass(frozen=True)
class Delete(Contract):
    schema_name: ClassVar[str] = "delete"
    schema_title: ClassVar[str] = "platecli delete success or confirmation envelope"

    status: str
    command: Literal["delete"]
    file: str
    deleted: bool
    next_command: list[str] | None = None


@dataclass(frozen=True)
class Upload(Contract):
    schema_name: ClassVar[str] = "upload"
    schema_title: ClassVar[str] = "platecli upload success or dry-run envelope"

    status: Literal["uploaded", "dry_run_ok"]
    command: Literal["upload"]
    file: str
    remote_name: str
    bytes: int = spec(required=True, minimum=0)
    uploaded: bool = spec(required=True)
    size_verified: bool | None = spec(
        default=None,
        description=(
            "True when the remote size matched (SIZE or a directory listing); "
            "False when the printer could not confirm it."
        ),
    )
    replaced: bool | None = spec(
        default=None,
        description="True when a file of the same name was replaced; False when none existed; absent when unknown.",
    )


@dataclass(frozen=True)
class Download(Contract):
    schema_name: ClassVar[str] = "download"
    schema_title: ClassVar[str] = "platecli download success envelope"
    keep_none: ClassVar[frozenset[str]] = frozenset({"normalized_source"})

    status: Literal["downloaded"]
    command: Literal["download"]
    source: str
    normalized_source: str | None = None
    download_url: str = spec(required=True, default="")
    path: str = spec(required=True, min_length=1, default="")
    filename: str = spec(required=True, min_length=1, default="")
    bytes: int = spec(required=True, default=0)
    archive_entry: str | None = None
    size_verified: bool | None = spec(
        default=None,
        description="Set on FTPS printer downloads when SIZE was checked; omitted for HTTP downloads.",
    )


@dataclass(frozen=True)
class FileList(Contract):
    """``download --list-files`` / ``job --list-files`` / ``send --list-files``."""

    schema_name: ClassVar[str] = "file_list"
    schema_title: ClassVar[str] = "platecli --list-files catalog envelope"
    schema_description: ClassVar[str] = (
        "Lists all supported model/print files inside a Printables model page or ZIP archive. "
        "Pass any entry's name, archive_path, or 1-based index to --file."
    )

    status: Literal["ok"]
    command: Literal["download", "job", "send"]
    action: Literal["list_files"]
    source: str = spec(required=True, min_length=1)
    source_kind: Literal["printables", "zip", "file"] = spec(required=True)
    count: int = spec(required=True, minimum=0)
    files: list[CatalogFile] = spec(required=True, default_factory=list)
    title: str | None = None
