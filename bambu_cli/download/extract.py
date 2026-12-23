"""ZIP archive detection and safe single-member model extraction."""

import os
import zipfile
import zlib

# What zipfile raises for damaged compressed data behind intact headers. None of
# these is a BadZipFile, so without this list they escaped as "Unexpected error".
# lzma is optional in some Python builds; bz2 corruption surfaces as OSError,
# which callers already report as an extract failure.
_CORRUPT_DATA_ERRORS: tuple[type[BaseException], ...] = (zlib.error, EOFError)
try:
    import lzma

    _CORRUPT_DATA_ERRORS += (lzma.LZMAError,)
except ImportError:  # pragma: no cover -- lzma ships with CPython builds we support
    pass
from urllib.parse import unquote, urlparse

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.catalog import CatalogEntry, FileCatalog
from bambu_cli.constants import (
    ARCHIVE_DOWNLOAD_EXTENSIONS,
    DEFAULT_MAX_DOWNLOAD_MB,
    DOWNLOAD_LINK_EXTENSION_PRIORITY,
    DOWNLOADABLE_EXTENSIONS,
)
from bambu_cli.download.naming import (
    _download_filename_with_extension,
    _file_extension,
    _sanitize_download_filename,
)
from bambu_cli.fsutil import _download_partial_path, _noncolliding_path, _portable_basename, _remove_partial_file
from bambu_cli.logging_utils import logger
from bambu_cli.paths import path_for_message as _path_for_message


def _archive_member_too_large_message(filename, member_bytes, max_bytes):
    limit_mb = max_bytes // (1024 * 1024)
    return f"ZIP member is too large: {filename} is {member_bytes} bytes and exceeds the {limit_mb} MB safety limit."


def _archive_member_exceeded_limit_message(filename, max_bytes):
    limit_mb = max_bytes // (1024 * 1024)
    return f"ZIP member exceeded the {limit_mb} MB safety limit while extracting: {filename}"


def _is_zip_content_type(content_type):
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    return media_type in ("application/zip", "application/x-zip-compressed")


def _is_archive_download(url, filename=None, content_type=None):
    values = [filename, unquote(urlparse(url).path)]
    return any(
        _file_extension(_portable_basename(value or "")) in ARCHIVE_DOWNLOAD_EXTENSIONS for value in values
    ) or _is_zip_content_type(content_type)


def _zip_model_candidates(archive) -> list[tuple[int, zipfile.ZipInfo, str, str]]:
    """Collect safe, non-empty, non-symlink model/print members from *archive*."""
    candidates: list[tuple[int, zipfile.ZipInfo, str, str]] = []
    for index, info in enumerate(archive.infolist()):
        if info.is_dir() or info.filename.endswith(("/", "\\")) or info.file_size <= 0:
            continue
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:  # Symlink entries are not model files.
            continue
        raw_basename = _portable_basename(info.filename)
        if not raw_basename.strip(" ."):
            continue
        filename = _sanitize_download_filename(raw_basename)
        ext = _file_extension(filename)
        if ext in DOWNLOADABLE_EXTENSIONS:
            candidates.append((index, info, filename, ext))
    return candidates


def _catalog_from_zip_candidates(
    candidates: list[tuple[int, zipfile.ZipInfo, str, str]],
    source: str,
) -> tuple[FileCatalog, dict[int, zipfile.ZipInfo]]:
    if not candidates:
        return FileCatalog(source=source, source_kind="zip", entries=()), {}
    default_cand = min(candidates, key=lambda c: (DOWNLOAD_LINK_EXTENSION_PRIORITY.get(c[3], 99), c[0]))
    entries: list[CatalogEntry] = []
    info_by_index: dict[int, zipfile.ZipInfo] = {}
    for catalog_idx, cand in enumerate(candidates, start=1):
        _raw_idx, info, filename, ext = cand
        entries.append(
            CatalogEntry(
                index=catalog_idx,
                name=filename,
                format=ext.lstrip("."),
                size_bytes=info.file_size,
                is_default=(cand is default_cand),
                archive_path=info.filename,
            )
        )
        info_by_index[catalog_idx] = info
    return FileCatalog(source=source, source_kind="zip", entries=tuple(entries)), info_by_index


def list_zip_files(zip_source, *, source: str | None = None) -> FileCatalog:
    """List all supported, safe model/print members in a ZIP path or open ``ZipFile``."""
    if isinstance(zip_source, zipfile.ZipFile):
        label = source or getattr(zip_source, "filename", None) or "archive.zip"
        catalog, _ = _catalog_from_zip_candidates(_zip_model_candidates(zip_source), str(label))
        return catalog
    label = source or str(zip_source)
    try:
        with zipfile.ZipFile(zip_source) as archive:
            catalog, _ = _catalog_from_zip_candidates(_zip_model_candidates(archive), label)
            return catalog
    except zipfile.BadZipFile as exc:
        raise ValueError("ZIP archive is invalid or corrupt.") from exc


def _select_zip_model_member(archive, *, file_selector=None):
    """Pick a supported model/print file from a ZIP without trusting paths.

    When *file_selector* is omitted, picks the best member by extension
    priority (then archive order). When *file_selector* is given, matches by
    sanitized filename, archive path, or 1-based index and raises ``ValueError``
    listing available files if nothing matches.
    """
    candidates = _zip_model_candidates(archive)
    if not candidates:
        return None, None
    source = str(getattr(archive, "filename", None) or "archive.zip")
    catalog, info_by_index = _catalog_from_zip_candidates(candidates, source)
    chosen = catalog.select(file_selector)
    return info_by_index[chosen.index], chosen.name


def _extract_zip_model(zip_path, outdir, args, *, noncolliding_path=None, file_selector=None):
    """Extract exactly one supported model/print file from a downloaded ZIP.

    ``noncolliding_path`` is injectable for tests (defaults to the real helper).
    ``file_selector`` selects a specific member by sanitized filename, archive
    path, or 1-based index (falling back to ``args.file`` if omitted).
    """
    _noncolliding = noncolliding_path if noncolliding_path is not None else _noncolliding_path
    selector = file_selector if file_selector is not None else _namespace_get(args, "file")

    try:
        with zipfile.ZipFile(zip_path) as archive:
            info, member_filename = _select_zip_model_member(archive, file_selector=selector)
            if info is None:
                raise ValueError("ZIP archive did not contain a supported model or printer-ready file.")
            raw_max_mb = _namespace_get(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)
            max_mb = DEFAULT_MAX_DOWNLOAD_MB if raw_max_mb is None else int(raw_max_mb)
            max_bytes = max_mb * 1024 * 1024
            if info.file_size > max_bytes:
                raise ValueError(_archive_member_too_large_message(member_filename, info.file_size, max_bytes))
            if _namespace_get(args, "name"):
                filename = _download_filename_with_extension(
                    _sanitize_download_filename(_namespace_get(args, "name")),
                    member_filename,
                    fallback_name=member_filename,
                )
            else:
                filename = member_filename
            outpath = _noncolliding(os.path.join(outdir, filename))
            partial_path = None
            replace_on_success = False
            try:
                filename = _portable_basename(outpath)
                partial_path, replace_on_success = _download_partial_path(outpath)
                with archive.open(info, "r") as src, open(partial_path, "wb") as dst:
                    extracted = 0
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        extracted += len(chunk)
                        if extracted > max_bytes:
                            raise ValueError(_archive_member_exceeded_limit_message(member_filename, max_bytes))
                        dst.write(chunk)
                size = os.path.getsize(partial_path)
                if size <= 0:
                    raise ValueError(f"ZIP member is empty: {member_filename}")
                if replace_on_success:
                    os.replace(partial_path, outpath)
            except BaseException:
                # BaseException, not Exception: a Ctrl-C or failure during setup or
                # extraction must not leave a .part file or a 0-byte placeholder behind.
                _remove_partial_file(partial_path)
                if replace_on_success or partial_path is None:
                    _remove_partial_file(outpath)
                raise
            logger.info(f"📦 Extracted from ZIP: {member_filename} → {_path_for_message(outpath)} ({size // 1024}KB)")
            return outpath, filename, member_filename, size
    except zipfile.BadZipFile as exc:
        raise ValueError("Downloaded ZIP archive is invalid or corrupt.") from exc
    except _CORRUPT_DATA_ERRORS as exc:
        raise ValueError(f"ZIP member data is corrupt and cannot be decompressed: {exc}") from exc
    except NotImplementedError as exc:
        # zipfile raises NotImplementedError("compression type N") for members it
        # can't decompress, e.g. Deflate64 (type 9) archives produced by Windows
        # Explorer's "Send to compressed folder" for large files. Translate to a
        # ValueError so both the job pipeline and the wizard surface a clean
        # extract-step abort instead of an uncaught traceback.
        raise ValueError(f"ZIP archive uses an unsupported compression method: {exc}") from exc
    except RuntimeError as exc:
        # zipfile raises RuntimeError (not a subclass of OSError/ValueError) for an
        # encrypted/password-protected member. Map it to ValueError so the caller
        # reports it as a completed-download extract failure (EXIT_FILE_ERROR)
        # instead of a misleading network error.
        raise ValueError(f"ZIP member is encrypted or unsupported: {exc}") from exc
