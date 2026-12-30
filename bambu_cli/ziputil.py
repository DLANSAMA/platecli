"""Bounded ZIP member streaming to guard against decompression bombs.

Rank 10: stdlib only. Shared by ``gcode_limits`` and ``mesh.threemf`` so both
enforce actual decompressed byte limits (per-member and cumulative across an
archive) rather than trusting ``ZipInfo.file_size`` headers or Python 3.12+
internal clamping.
"""

from __future__ import annotations

import zipfile
import zlib
from types import TracebackType
from typing import IO

# Exceptions zipfile can raise when opening or decompressing damaged,
# truncated, encrypted, or unsupported-compression members.
ZIP_READ_ERRORS: tuple[type[BaseException], ...] = (
    OSError,
    EOFError,
    RuntimeError,
    NotImplementedError,
    zipfile.BadZipFile,
    zlib.error,
)
try:
    import lzma

    ZIP_READ_ERRORS += (lzma.LZMAError,)
except ImportError:  # pragma: no cover -- lzma ships with supported CPython builds
    pass

DEFAULT_CHUNK_BYTES = 65536
# The largest single part (model XML, config, G-code, thumbnail) read out of a 3MF
# when it is checked or parsed. A real part is far smaller; a mesh of the largest
# size platecli handles is about 100 MB of XML.
MAX_3MF_PART_BYTES = 256 * 1024 * 1024

__all__ = [
    "BoundedZipStream",
    "DEFAULT_CHUNK_BYTES",
    "MAX_3MF_PART_BYTES",
    "ZIP_READ_ERRORS",
    "ZipBudget",
    "ZipSizeLimitError",
    "format_byte_limit",
    "open_bounded_member",
    "read_bounded_member",
]


def format_byte_limit(limit: int) -> str:
    """Format a byte ceiling for human-readable error messages."""
    mib = 1024 * 1024
    if limit >= mib and limit % mib == 0:
        return f"{limit // mib} MiB"
    return f"{limit} bytes"


class ZipSizeLimitError(ValueError):
    """Raised when actual or declared decompressed ZIP bytes exceed a cap."""

    def __init__(self, message: str, *, member: str, limit: int, cumulative: bool = False) -> None:
        super().__init__(message)
        self.member = member
        self.limit = limit
        self.cumulative = cumulative


class ZipBudget:
    """Shared cumulative decompressed byte budget across members of an archive."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max_bytes
        self.used = 0

    @property
    def remaining(self) -> int:
        return max(0, self.max_bytes - self.used)

    def check_declared(self, size: int, *, member: str) -> None:
        if size > 0 and self.used + size > self.max_bytes:
            raise ZipSizeLimitError(
                f"ZIP archive exceeds the {format_byte_limit(self.max_bytes)} total decompressed "
                f"size limit (while checking {member}).",
                member=member,
                limit=self.max_bytes,
                cumulative=True,
            )

    def consume(self, n: int, *, member: str) -> None:
        self.used += n
        if self.used > self.max_bytes:
            raise ZipSizeLimitError(
                f"ZIP archive exceeded the {format_byte_limit(self.max_bytes)} total decompressed "
                f"size limit while reading {member}.",
                member=member,
                limit=self.max_bytes,
                cumulative=True,
            )


class BoundedZipStream:
    """Binary stream wrapper that bounds actual decompressed bytes read."""

    def __init__(
        self,
        stream: IO[bytes],
        max_bytes: int,
        *,
        member: str,
        budget: ZipBudget | None = None,
        chunk_size: int = DEFAULT_CHUNK_BYTES,
    ) -> None:
        self._stream = stream
        self._max_bytes = max_bytes
        self._member = member
        self._budget = budget
        self._chunk_size = max(1, chunk_size)
        self._read = 0

    def __enter__(self) -> BoundedZipStream:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    @property
    def bytes_read(self) -> int:
        """Decompressed bytes handed out so far."""
        return self._read

    def close(self) -> None:
        self._stream.close()

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunks = bytearray()
            while True:
                chunk = self.read(self._chunk_size)
                if not chunk:
                    break
                chunks.extend(chunk)
            return bytes(chunks)
        if size == 0:
            return b""

        # Request at most 1 byte past the tightest remaining ceiling so we
        # detect overflow immediately without decompressing a huge chunk.
        allowed = self._max_bytes - self._read + 1
        if self._budget is not None:
            allowed = min(allowed, self._budget.max_bytes - self._budget.used + 1)
        to_read = min(size, max(1, allowed))

        chunk = self._stream.read(to_read)
        if not chunk:
            return b""

        n = len(chunk)
        self._read += n
        if self._read > self._max_bytes:
            raise ZipSizeLimitError(
                f"{self._member} exceeded the {format_byte_limit(self._max_bytes)} decompressed size limit.",
                member=self._member,
                limit=self._max_bytes,
                cumulative=False,
            )
        if self._budget is not None:
            self._budget.consume(n, member=self._member)
        return chunk


def open_bounded_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    max_bytes: int,
    *,
    budget: ZipBudget | None = None,
    chunk_size: int = DEFAULT_CHUNK_BYTES,
) -> BoundedZipStream:
    """Open ``info`` from ``zf`` with up-front and streaming byte caps."""
    member = info.filename
    if info.file_size > max_bytes:
        raise ZipSizeLimitError(
            f"{member} exceeds the {format_byte_limit(max_bytes)} decompressed size limit.",
            member=member,
            limit=max_bytes,
            cumulative=False,
        )
    if budget is not None:
        budget.check_declared(info.file_size, member=member)
    return BoundedZipStream(
        zf.open(info),
        max_bytes,
        member=member,
        budget=budget,
        chunk_size=chunk_size,
    )


def read_bounded_member(
    zf: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    max_bytes: int,
    *,
    budget: ZipBudget | None = None,
    chunk_size: int = DEFAULT_CHUNK_BYTES,
) -> bytes:
    """Read all bytes of ``info`` from ``zf`` under per-member and archive caps."""
    with open_bounded_member(zf, info, max_bytes, budget=budget, chunk_size=chunk_size) as fh:
        return fh.read()
