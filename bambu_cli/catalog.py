"""Shared file catalog model for multi-file Printables pages and ZIP archives.

Pure data and selection logic (Rank 10 — stdlib + constants only) so
``printables/``, ``download/``, ``job/``, ``interactive/``, and ``tui/`` all
share one representation and one selector parser without circular or sideways
imports.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


def format_byte_size(size_bytes: int) -> str:
    """Format a non-negative byte count for human display (e.g. ``12 KB``, ``1.4 MB``)."""
    size = max(0, int(size_bytes))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size // 1024} KB"
    return f"{size / (1024 * 1024):.1f} MB"


@dataclass(frozen=True)
class CatalogEntry:
    """One supported model or print file inside a Printables page or ZIP archive."""

    index: int
    name: str
    format: str
    size_bytes: int
    is_default: bool = False
    archive_path: str | None = None
    file_id: str | None = None
    file_type: str | None = None

    def display_name(self) -> str:
        """Human-facing name: includes the archive path when nested in a subfolder."""
        if self.archive_path and self.archive_path != self.name:
            return self.archive_path
        return self.name

    def selector_value(self) -> str:
        """Stable selector string that uniquely re-selects this entry."""
        if self.archive_path:
            return self.archive_path
        return self.name

    def to_dict(self) -> dict[str, Any]:
        """Plain dict for JSON serialization (matches ``contracts.CatalogFile``)."""
        payload: dict[str, Any] = {
            "index": self.index,
            "name": self.name,
            "format": self.format,
            "size_bytes": self.size_bytes,
            "default": self.is_default,
        }
        if self.archive_path is not None:
            payload["archive_path"] = self.archive_path
        return payload


def format_catalog_entry(entry: CatalogEntry) -> str:
    """One-line human label for a catalog entry (used by CLI, wizard, and TUI)."""
    tag = " [default]" if entry.is_default else ""
    return f"{entry.display_name()} ({entry.format.upper()}, {format_byte_size(entry.size_bytes)}){tag}"


def _norm_archive_path(value: str) -> str:
    return value.replace("\\", "/").lstrip("./")


@dataclass(frozen=True)
class FileCatalog:
    """Ordered list of supported files from a Printables model page or ZIP archive."""

    source: str
    source_kind: str
    entries: tuple[CatalogEntry, ...]
    title: str | None = None

    @property
    def default_entry(self) -> CatalogEntry | None:
        for entry in self.entries:
            if entry.is_default:
                return entry
        return self.entries[0] if self.entries else None

    def available_names_summary(self) -> str:
        """Compact listing of valid file names and 1-based indices for error messages."""
        return ", ".join(f"{e.index}: {e.display_name()}" for e in self.entries)

    def select(self, selector: str | int | None = None) -> CatalogEntry:
        """Resolve *selector* (1-based index, archive path, or sanitized filename) to one entry.

        When *selector* is ``None`` or blank, returns :attr:`default_entry`.
        Raises ``ValueError`` listing available files if nothing matches (or if
        a bare filename is ambiguous across subfolders in a ZIP archive).
        """
        if not self.entries:
            raise ValueError("No supported model or print files found in source.")

        if selector is None:
            default = self.default_entry
            assert default is not None  # guarded by `if not self.entries`  # noqa: S101
            return default

        if isinstance(selector, bool):
            raise ValueError(f"Invalid file selector {selector!r}. Available files: {self.available_names_summary()}")

        if isinstance(selector, int):
            if 1 <= selector <= len(self.entries):
                return self.entries[selector - 1]
            raise ValueError(
                f"File index {selector} is out of range (1-{len(self.entries)}). "
                f"Available files: {self.available_names_summary()}"
            )

        raw = str(selector).strip()
        if not raw:
            default = self.default_entry
            assert default is not None  # noqa: S101
            return default

        if raw.isdigit():
            idx = int(raw)
            if 1 <= idx <= len(self.entries):
                return self.entries[idx - 1]
            raise ValueError(
                f"File index {idx} is out of range (1-{len(self.entries)}). "
                f"Available files: {self.available_names_summary()}"
            )

        norm_raw = _norm_archive_path(raw)
        norm_lower = norm_raw.lower()

        # 1. Exact archive_path match (case-sensitive, then case-insensitive).
        for entry in self.entries:
            if entry.archive_path is not None and _norm_archive_path(entry.archive_path) == norm_raw:
                return entry
        ci_path_matches = [
            entry
            for entry in self.entries
            if entry.archive_path is not None and _norm_archive_path(entry.archive_path).lower() == norm_lower
        ]
        if len(ci_path_matches) == 1:
            return ci_path_matches[0]

        # 2. Exact sanitized filename match (case-sensitive, then case-insensitive).
        exact_name_matches = [entry for entry in self.entries if entry.name == raw]
        if len(exact_name_matches) == 1:
            return exact_name_matches[0]
        if len(exact_name_matches) > 1:
            choices = ", ".join(f"{e.index}: {e.display_name()}" for e in exact_name_matches)
            raise ValueError(
                f"File selector '{raw}' matches multiple files ({choices}). "
                "Pass the archive path or 1-based index instead."
            )

        raw_lower = raw.lower()
        ci_name_matches = [entry for entry in self.entries if entry.name.lower() == raw_lower]
        if len(ci_name_matches) == 1:
            return ci_name_matches[0]
        if len(ci_name_matches) > 1:
            choices = ", ".join(f"{e.index}: {e.display_name()}" for e in ci_name_matches)
            raise ValueError(
                f"File selector '{raw}' matches multiple files ({choices}). "
                "Pass the archive path or 1-based index instead."
            )

        raise ValueError(f"File '{raw}' not found. Available files: {self.available_names_summary()}")
