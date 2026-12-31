"""The `download` command: one HTTP fetch of a direct file link, with limits.

Only an address that serves the file itself is fetched. A model-site page is
handed back to the user (see ``bambu_cli.model_sites``); an HTML answer is
refused as "a web page, not a file".
"""

from __future__ import annotations

import http.client
import os
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, NoReturn, cast
from urllib.parse import unquote, urlparse

from bambu_cli.argutils import namespace_get as _namespace_get
from bambu_cli.catalog import CatalogEntry, FileCatalog, format_catalog_entry
from bambu_cli.constants import (
    ARCHIVE_DOWNLOAD_EXTENSIONS,
    DEFAULT_MAX_DOWNLOAD_MB,
    DOWNLOAD_TIMEOUT,
    DOWNLOADABLE_EXTENSIONS,
    EXIT_COMMAND_ERROR,
    EXIT_FILE_ERROR,
    EXIT_NETWORK_ERROR,
)
from bambu_cli.contracts import CatalogFile, FileList
from bambu_cli.download.extract import (
    _extract_zip_model,
    _is_archive_download,
    _is_zip_content_type,
    list_zip_files,
)
from bambu_cli.download.failures import NETWORK_ERRORS, Failure, http_failure, network_failure
from bambu_cli.download.naming import (
    _download_filename_with_extension,
    _download_target_filename,
    _file_extension,
    _filename_from_content_disposition,
    _sanitize_download_filename,
)
from bambu_cli.download.validation import (
    _iri_to_uri,
    _is_html_content_type,
    _is_http_url,
    _known_unsupported_content_type,
    _known_unsupported_download_extension,
    _names_a_model_file,
    _normalize_url_input,
    _reject_html_page,
    _reject_oversized_download,
    _reject_unsupported_content_type,
    _reject_unsupported_download_extension,
    _validate_download_url_or_exit,
    _validate_http_url_or_exit,
    _validate_max_download_mb_or_exit,
    check_download_deadline,
    download_deadline_seconds,
    fail_download_deadline,
)
from bambu_cli.errors import BambuError
from bambu_cli.fsutil import _download_partial_path, _noncolliding_path, _portable_basename, _remove_partial_file
from bambu_cli.jsonio import redact_url_credentials as _redact_url_credentials
from bambu_cli.logging_utils import logger
from bambu_cli.model_sites import refuse_model_site_url
from bambu_cli.netsafety import TransferWatchdog, build_safe_opener, platecli_user_agent, polite_open, redirect_refusal
from bambu_cli.operation import OperationCancelled, OperationControl
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.utils import _ensure_output_dir, _record_download_success, emit_json, emit_json_error

_ARCHIVE_TEMP_PREFIX = ".bambu-download-"
_CHUNK_SIZE = 65536  # 64KB chunks


class DownloadResult(str):
    """Downloaded local path carrying structured archive metadata.

    Subclasses ``str`` so callers and tests treating ``cmd_download``'s return
    value as a path string keep working unchanged, while orchestrators read
    ``archive_entry`` / ``extracted_path`` directly instead of the legacy
    ``utils._LAST_DOWNLOAD_PAYLOAD`` global.
    """

    archive_entry: str | None
    extracted_path: str | None

    def __new__(
        cls,
        path: str,
        *,
        archive_entry: str | None = None,
        extracted_path: str | None = None,
    ) -> DownloadResult:
        obj = super().__new__(cls, path)
        obj.archive_entry = archive_entry
        obj.extracted_path = extracted_path
        return obj


def _response_header(resp, name):
    value = resp.getheader(name)
    return value if isinstance(value, str) else None


def _response_url(resp):
    """Return the final response URL after redirects when urllib exposes it."""
    geturl = getattr(resp, "geturl", None)
    if not callable(geturl):
        return None
    try:
        value = geturl()
    except Exception:
        return None
    return value if isinstance(value, str) and value else None


def emit_file_catalog(args, command: str, catalog: FileCatalog) -> None:
    """Emit a :class:`FileCatalog` as JSON (``--json``) or human-readable lines."""
    cmd_name = command if command in ("download", "job", "send") else "download"
    source_kind = catalog.source_kind if catalog.source_kind in ("zip", "file") else "file"
    if getattr(args, "json", False):
        payload = FileList(
            status="ok",
            command=cast("Any", cmd_name),
            action="list_files",
            source=_redact_url_credentials(catalog.source),
            source_kind=cast("Any", source_kind),
            count=len(catalog.entries),
            files=[
                CatalogFile(
                    index=entry.index,
                    name=entry.name,
                    format=entry.format,
                    size_bytes=entry.size_bytes,
                    default=entry.is_default,
                    archive_path=entry.archive_path,
                )
                for entry in catalog.entries
            ],
        )
        emit_json(payload)
        return

    logger.info(f"📋 Found {len(catalog.entries)} supported file(s) in {catalog.source_kind}:")
    for entry in catalog.entries:
        logger.info(f"   {entry.index}. {format_catalog_entry(entry)}")
    if len(catalog.entries) > 1:
        logger.info("   Use --file <name|index> to select a specific file.")


def _read_chunk(resp, size: int) -> bytes:
    """Read what the server has sent, up to *size* bytes.

    A real response is read with ``read1``, which returns after one network
    read. Plain ``read(size)`` waits until *size* bytes have arrived, so a
    server dripping one byte at a time would keep the deadline check from ever
    running.
    """
    with _network_origin():
        if isinstance(resp, http.client.HTTPResponse):
            return resp.read1(size)
        return resp.read(size)


@contextmanager
def _network_origin() -> Iterator[None]:
    """Mark what a socket raises as a network error, so "no route to host" is not blamed on the disk."""
    try:
        yield
    except NETWORK_ERRORS:
        raise
    except OSError as exc:
        raise urllib.error.URLError(exc) from exc


def _open(opener, req):
    with _network_origin():
        return polite_open(opener, req, timeout=DOWNLOAD_TIMEOUT)


def _raise_if_stopped(dog: TransferWatchdog, deadline: float, received: int = 0) -> None:
    """Report why the watchdog cut the connection, if it did."""
    if dog.fired == "cancelled":
        raise OperationCancelled("Download cancelled.")
    if dog.fired:
        fail_download_deadline(deadline, received)


@contextmanager
def _watched(deadline: float, control: OperationControl | None = None) -> Iterator[TransferWatchdog]:
    """Run a request under a deadline and cancel that also work while a read is blocked."""
    is_cancelled = (lambda: control.is_cancelled) if control is not None else None
    with TransferWatchdog(deadline, is_cancelled) as dog:
        try:
            yield dog
        except (OSError, http.client.HTTPException, ValueError):
            # A cut connection surfaces as whatever the reader made of it.
            _raise_if_stopped(dog, deadline)
            raise


def _stream_url_to_temp_for_catalog(
    url: str,
    *,
    max_download_mb: int = DEFAULT_MAX_DOWNLOAD_MB,
    opener_factory=None,
    clock=None,
) -> tuple[str, str, int, bool]:
    """Download *url* into a temporary file (within *max_download_mb*) for catalog inspection.

    Returns ``(temp_path, filename, size_bytes, is_archive)``. Caller must unlink ``temp_path``.
    """
    _openers = opener_factory if opener_factory is not None else build_safe_opener
    _clock = clock if clock is not None else time.monotonic
    safe_opener = _openers()
    max_bytes = int(max_download_mb) * 1024 * 1024
    deadline = download_deadline_seconds(max_bytes)
    _validate_http_url_or_exit(url)
    refuse_model_site_url(url)

    req = urllib.request.Request(_iri_to_uri(url), headers={"Accept": "*/*", "User-Agent": platecli_user_agent()})
    tmp_path: str | None = None
    started = _clock()
    try:
        with _watched(deadline) as dog, _open(safe_opener, req) as resp:
            final_url = _response_url(resp) or url
            if final_url != url:
                _validate_http_url_or_exit(final_url)
                refusal = redirect_refusal(url, final_url)
                if refusal is not None:
                    raise refusal
            content_type = _response_header(resp, "Content-Type")
            cd_name = _filename_from_content_disposition(_response_header(resp, "Content-Disposition"))
            media_type = (content_type or "").split(";", 1)[0].strip().lower()
            if _is_html_content_type(content_type):
                _reject_html_page(url, None, final_url, content_type)
            unsupported_type = _known_unsupported_content_type(content_type)
            if unsupported_type and not (
                unsupported_type == "text/plain"
                and (
                    _names_a_model_file(final_url)
                    or (cd_name and _file_extension(cd_name) in DOWNLOADABLE_EXTENSIONS)
                    or _is_archive_download(final_url, cd_name, None)
                )
            ):
                raise ValueError(
                    f"Unsupported source file type: download URL returned content type '{unsupported_type}', "
                    "not a model file or ZIP archive."
                )
            if media_type.startswith(("video/", "audio/")):
                raise ValueError(
                    f"Unsupported source file type: download URL returned content type '{media_type}', "
                    "not a model file or ZIP archive."
                )
            content_length = _response_header(resp, "Content-Length")
            try:
                total_size = int(content_length) if content_length else None
            except ValueError:
                total_size = None
            if total_size is not None and total_size > max_bytes:
                raise ValueError(f"Download exceeds the {max_download_mb} MB safety limit ({total_size} bytes).")
            tmp = tempfile.NamedTemporaryFile(prefix=".bambu-catalog-", suffix=".tmp", delete=False)  # noqa: SIM115
            tmp_path = tmp.name
            tmp.close()
            downloaded = 0
            with open(tmp_path, "wb") as dst:
                while True:
                    chunk = _read_chunk(resp, _CHUNK_SIZE)
                    if not chunk:
                        _raise_if_stopped(dog, deadline, downloaded)
                        break
                    check_download_deadline(started, deadline, _clock, downloaded)
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise ValueError(f"Download exceeded the {max_download_mb} MB safety limit.")
                    dst.write(chunk)
            if total_size is not None and total_size > 0 and downloaded < total_size:
                raise BambuError(
                    f"Download ended early: received {downloaded} of {total_size} bytes.",
                    exit_code=EXIT_NETWORK_ERROR,
                    failed_step="download",
                )
            if downloaded <= 0:
                raise ValueError("Downloaded file is empty; cannot list files.")
            filename = _sanitize_download_filename(
                cd_name or _portable_basename(unquote(urlparse(final_url).path)) or "download"
            )
            is_archive = _is_archive_download(final_url, cd_name, content_type) or zipfile.is_zipfile(tmp_path)
            return tmp_path, filename, downloaded, is_archive
    except BaseException:
        _remove_partial_file(tmp_path)
        raise


def inspect_source_catalog(
    source: str,
    *,
    max_download_mb: int = DEFAULT_MAX_DOWNLOAD_MB,
    opener_factory=None,
    clock=None,
) -> FileCatalog:
    """Inspect a ZIP archive (local or remote) or local model file into a :class:`FileCatalog`.

    A link on a model site is refused before any request is made.
    """
    normalized = _normalize_url_input(source)
    if _is_http_url(normalized):
        refuse_model_site_url(normalized)
        tmp_path, filename, size, is_archive = _stream_url_to_temp_for_catalog(
            normalized,
            max_download_mb=max_download_mb,
            opener_factory=opener_factory,
            clock=clock,
        )
        try:
            if is_archive:
                catalog = list_zip_files(tmp_path, source=source)
                if not catalog.entries:
                    raise ValueError("ZIP archive did not contain a supported model or printer-ready file.")
                return catalog
            ext = _file_extension(filename)
            if ext in DOWNLOADABLE_EXTENSIONS:
                return FileCatalog(
                    source=source,
                    source_kind="file",
                    entries=(
                        CatalogEntry(
                            index=1,
                            name=filename,
                            format=ext.lstrip("."),
                            size_bytes=size,
                            is_default=True,
                        ),
                    ),
                )
            raise ValueError(f"Unsupported source file type '{ext or 'none'}'.")
        finally:
            _remove_partial_file(tmp_path)

    path = _expand_path(source)
    if not os.path.exists(path):
        raise ValueError(f"File not found: {_path_for_message(path)}")
    if os.path.isdir(path):
        raise ValueError(f"Expected a file, got a directory: {_path_for_message(path)}")
    ext = _file_extension(path)
    if ext in ARCHIVE_DOWNLOAD_EXTENSIONS:
        catalog = list_zip_files(path, source=source)
        if not catalog.entries:
            raise ValueError("ZIP archive did not contain a supported model or printer-ready file.")
        return catalog
    if ext in DOWNLOADABLE_EXTENSIONS:
        return FileCatalog(
            source=source,
            source_kind="file",
            entries=(
                CatalogEntry(
                    index=1,
                    name=_portable_basename(path),
                    format=ext.lstrip("."),
                    size_bytes=os.path.getsize(path),
                    is_default=True,
                ),
            ),
        )
    raise ValueError(f"Unsupported source file type '{ext or 'none'}'.")


@dataclass(frozen=True)
class _Source:
    """The address as typed, as normalized, and as reported (credentials redacted)."""

    original: str
    url: str
    normalized: str | None

    @classmethod
    def from_args(cls, args) -> _Source:
        original = args.url
        url = _normalize_url_input(original)
        return cls(original=original, url=url, normalized=url if url != original else None)

    def report_fields(self) -> dict[str, Any]:
        return {
            "source": _redact_url_credentials(self.original),
            "normalized_source": _redact_url_credentials(self.normalized),
        }


def _fail_with_failure(args, source: _Source, failure: Failure, **extra) -> NoReturn:
    """Log the hint, then raise *failure* as the command's error."""
    if failure.hint:
        logger.info(f"   {failure.hint}")
    emit_json_error(
        args,
        "download",
        failure.exit_code,
        failure.message,
        failed_step=failure.failed_step,
        **source.report_fields(),
        **failure.extra,
        **extra,
    )


def _allow_private_ips() -> bool:
    from bambu_cli.context import current_settings

    return bool(current_settings().allow_private_ips)


def _list_files(args, source: _Source, *, opener_factory, clock) -> None:
    """``download --list-files``: print the catalog for a ZIP or a single file, then stop."""
    url = source.url
    try:
        catalog = inspect_source_catalog(
            url,
            max_download_mb=int(_namespace_get(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)),
            opener_factory=opener_factory,
            clock=clock,
        )
    except BambuError as exc:
        exc.extra = {**(exc.extra or {}), **source.report_fields()}
        if exc.failed_step is None:
            exc.failed_step = "resolve"
        raise
    except urllib.error.HTTPError as exc:
        _fail_with_failure(args, source, http_failure(exc), download_url=_redact_url_credentials(url))
    except NETWORK_ERRORS as exc:
        failure = network_failure(exc, allow_private_ips=_allow_private_ips())
        _fail_with_failure(args, source, failure, download_url=_redact_url_credentials(url))
    except (ValueError, OSError) as exc:
        emit_json_error(
            args,
            "download",
            EXIT_FILE_ERROR,
            _exception_for_message(exc),
            failed_step="extract",
            **source.report_fields(),
        )
    emit_file_catalog(args, "download", catalog)


def _prepare_output_dir(args, source: _Source) -> str:
    if args.output:
        outdir = (
            str(args.output) if _namespace_get(args, "_resolved_paths", False) is True else _expand_path(args.output)
        )
    else:
        outdir = tempfile.gettempdir()
    if outdir.startswith("-"):
        emit_json_error(
            args,
            "download",
            EXIT_COMMAND_ERROR,
            f"Invalid output directory: {_path_for_message(outdir)}",
            failed_step="validate",
            **source.report_fields(),
            output=outdir,
        )
    try:
        _ensure_output_dir(outdir)
    except BambuError as exc:
        emit_json_error(
            args,
            "download",
            getattr(exc, "exit_code", None) or EXIT_FILE_ERROR,
            f"Could not prepare output directory: {_path_for_message(outdir)}",
            failed_step="validate",
            **source.report_fields(),
            output=outdir,
        )
    return outdir


def _cmd_download(
    args,
    *,
    opener_factory=None,
    noncolliding_path=None,
    control: OperationControl | None = None,
    clock=None,
):
    """Download a model or printer-ready file from a direct URL.

    A link on a model site is refused before any network access, as is a link
    to a web page; see :mod:`bambu_cli.model_sites`. Collaborators (opener
    factory, collision path helper, clock) are injectable so tests pass fakes
    instead of patching module globals. Defaults are the production versions.
    """
    from bambu_cli import utils

    utils._LAST_DOWNLOAD_PAYLOAD = None
    source = _Source.from_args(args)
    max_download_bytes = _validate_max_download_mb_or_exit(args)
    _validate_download_url_or_exit(
        args, source.original, source.normalized, source.url, "validate", "Invalid URL source"
    )
    refuse_model_site_url(source.url, "download")
    _reject_unsupported_download_extension(
        args, source.original, source.normalized, source.url, urlparse(source.url).path
    )

    openers = opener_factory if opener_factory is not None else build_safe_opener
    if _namespace_get(args, "list_files", False):
        _list_files(args, source, opener_factory=openers, clock=clock)
        return None

    outdir = _prepare_output_dir(args, source)
    return _DownloadRun(
        args,
        source,
        outdir=outdir,
        max_download_bytes=max_download_bytes,
        opener=openers(),
        noncolliding=noncolliding_path if noncolliding_path is not None else _noncolliding_path,
        control=control,
        clock=clock if clock is not None else time.monotonic,
    ).execute()


class _DownloadRun:
    """One download from request to finished file.

    Tracks the files it creates. ``_noncolliding`` reserves the final output
    name by CREATING a 0-byte file (``fsutil._noncolliding_path`` uses
    ``O_CREAT|O_EXCL``). Every reservation is recorded in ``reserved_paths`` so
    an abandoned placeholder (retarget, or any failure path) is unlinked
    instead of leaking a 0-byte model file with the requested name that a later
    run or agent could mistake for a real download.
    """

    def __init__(
        self,
        args,
        source: _Source,
        *,
        outdir: str,
        max_download_bytes: int,
        opener,
        noncolliding,
        control: OperationControl | None,
        clock,
    ) -> None:
        self.args = args
        self.source = source
        self.url = source.url
        self.outdir = outdir
        self.max_download_bytes = max_download_bytes
        self.opener = opener
        self.noncolliding = noncolliding
        self.control = control
        self.clock = clock
        self.deadline_seconds = download_deadline_seconds(max_download_bytes)
        self.reserved_paths: set[str] = set()
        self.partial_path: str | None = None
        self.replace_on_success = False
        self.outpath: str | None = None
        self.filename = ""
        self.header_filename: str | None = None
        self.archive_download = False
        self.redirected = False

    # --- running -------------------------------------------------------------

    def execute(self):
        """Run the download; every failure becomes a ``BambuError`` after cleanup."""
        try:
            return self._run()
        except urllib.error.HTTPError as exc:
            self._cleanup()
            self._fail_with_failure(http_failure(exc))
        except NETWORK_ERRORS as exc:
            self._cleanup()
            self._fail_with_failure(network_failure(exc, allow_private_ips=_allow_private_ips()))
        except OSError as exc:
            self._cleanup()
            self._fail(
                EXIT_FILE_ERROR,
                f"Local file error during download: {_exception_for_message(exc)}",
                "download",
            )
        except BambuError:
            # Internal abort() paths (oversized, early-end, extract failure, etc.)
            # and cooperative cancellation (OperationCancelled) raise BambuError;
            # drop any partial transfer and 0-byte reserved placeholder left behind.
            self._cleanup()
            raise
        except Exception as exc:
            self._cleanup()
            self._fail(EXIT_NETWORK_ERROR, f"Download failed: {exc}", "download")
        except BaseException:
            # KeyboardInterrupt, SystemExit: remove partial transfers and placeholders, then re-raise.
            self._cleanup()
            raise

    def _run(self):
        self._choose_first_target()
        req = urllib.request.Request(
            _iri_to_uri(self.url), headers={"Accept": "*/*", "User-Agent": platecli_user_agent()}
        )
        started = self.clock()
        with (
            _watched(self.deadline_seconds, self.control) as dog,
            _open(self.opener, req) as resp,
        ):
            self._follow_redirect(resp)
            content_type = _response_header(resp, "Content-Type")
            self._settle_target(resp, content_type)
            total_size = self._announce(resp)
            self._transfer(resp, total_size, started, dog)
        return self._finish()

    # --- failures ------------------------------------------------------------

    def _fail(self, exit_code: int, message: str, failed_step: str, **extra) -> NoReturn:
        emit_json_error(
            self.args,
            "download",
            exit_code,
            message,
            failed_step=failed_step,
            **self.source.report_fields(),
            download_url=_redact_url_credentials(self.url),
            **extra,
        )

    def _fail_with_failure(self, failure: Failure) -> NoReturn:
        if failure.hint:
            logger.info(f"   {failure.hint}")
        self._fail(failure.exit_code, failure.message, failure.failed_step, path=self.outpath, **failure.extra)

    def _cleanup(self) -> None:
        _remove_partial_file(self.partial_path)
        self._cleanup_reserved()

    # --- bookkeeping of files we create --------------------------------------

    def _reserve(self, path: str) -> str:
        reserved = self.noncolliding(path)
        self.reserved_paths.add(reserved)
        return reserved

    def _release_reserved(self, path: str) -> None:
        """Stop tracking a reserved placeholder without deleting it (kept as real output)."""
        self.reserved_paths.discard(path)

    def _cleanup_reserved(self) -> None:
        """Unlink every still-tracked placeholder, ignoring errors.

        On success a kept output is released first, so it is never unlinked here.
        """
        for path in list(self.reserved_paths):
            try:
                os.unlink(path)
            except OSError:
                pass
            self.reserved_paths.discard(path)

    def _use_archive_temp(self) -> None:
        """Stream into a hidden temp file; the ZIP is unpacked after the transfer."""
        archive_temp = tempfile.NamedTemporaryFile(  # noqa: SIM115 — closed immediately; only the name is used
            prefix=_ARCHIVE_TEMP_PREFIX, suffix=".zip", dir=self.outdir, delete=False
        )
        self.outpath = archive_temp.name
        archive_temp.close()
        self.filename = _portable_basename(self.outpath)
        self.partial_path = self.outpath
        self.replace_on_success = False

    def _use_model_target(self, filename: str) -> None:
        """Reserve the final output name for a plain (non-archive) file."""
        self.outpath = self._reserve(os.path.join(self.outdir, filename))
        self.filename = _portable_basename(self.outpath)

    def _switch_to_archive_temp(self) -> None:
        """Move an upgraded-to-archive download onto an archive temp, dropping the model placeholder."""
        if not self.archive_download or self.filename.startswith(_ARCHIVE_TEMP_PREFIX):
            return
        if self.partial_path and self.partial_path != self.outpath:
            _remove_partial_file(self.partial_path)
        # The placeholder reserved for the model name is abandoned.
        self._cleanup_reserved()
        self._use_archive_temp()

    # --- before and during the response --------------------------------------

    def _choose_first_target(self) -> None:
        self.archive_download = _is_archive_download(self.url)
        if self.archive_download:
            self._use_archive_temp()
        else:
            self._use_model_target(_download_target_filename(self.args, self.url))

    def _follow_redirect(self, resp) -> None:
        """Vet the final address after redirects and retarget the output name to it."""
        final_url = _response_url(resp)
        self.redirected = bool(final_url and final_url != self.url)
        if not (self.redirected and final_url):
            return
        args, source = self.args, self.source
        try:
            _validate_download_url_or_exit(
                args, source.original, source.normalized, final_url, "download", "Invalid redirected download URL"
            )
            refusal = redirect_refusal(self.url, final_url)
            if refusal is not None:
                raise refusal
            if _known_unsupported_download_extension(urlparse(final_url).path):
                _remove_partial_file(self.partial_path)
                self.partial_path = None
            _reject_unsupported_download_extension(
                args,
                source.original,
                source.normalized,
                final_url,
                urlparse(final_url).path,
                failed_step="download",
            )
        except BambuError:
            _remove_partial_file(self.partial_path)
            self.partial_path = None
            raise
        self.url = final_url
        if not _namespace_get(args, "name") and not self.archive_download:
            self._cleanup_reserved()  # old-name placeholder is abandoned by the rename
            self._use_model_target(_download_target_filename(args, self.url))

    def _settle_target(self, resp, content_type) -> None:
        """Decide archive or plain file and the local name, from the headers."""
        args, source = self.args, self.source
        if self.redirected and _names_a_model_file(self.url) and not _is_zip_content_type(content_type):
            self.archive_download = False
            if self.partial_path and self.filename.startswith(_ARCHIVE_TEMP_PREFIX):
                _remove_partial_file(self.partial_path)
                self.partial_path = None
                self._use_model_target(_download_target_filename(args, self.url))
                self.replace_on_success = False
        else:
            self.archive_download = self.archive_download or _is_archive_download(self.url, None, content_type)
        self._switch_to_archive_temp()
        if _is_html_content_type(content_type):
            _reject_html_page(source.original, source.normalized, self.url, content_type)
        if not self.archive_download:
            _reject_unsupported_content_type(args, source.original, source.normalized, self.url, content_type)

        self.header_filename = _filename_from_content_disposition(_response_header(resp, "Content-Disposition"))
        if self.header_filename and _is_archive_download(self.url, self.header_filename, content_type):
            self.archive_download = True
        # An archive upgrade (URL/content-type OR a Content-Disposition
        # filename) always needs an archive temp to stream into, so the
        # transfer body never opens a missing partial path.
        self._switch_to_archive_temp()
        # Non-archive Content-Disposition rename (the archive case is fully
        # handled by the archive-temp switch above).
        if not self.archive_download and self.header_filename:
            _reject_unsupported_download_extension(
                args, source.original, source.normalized, self.url, self.header_filename, failed_step="download"
            )
            if _namespace_get(args, "name"):
                filename = _download_filename_with_extension(
                    _sanitize_download_filename(_namespace_get(args, "name")),
                    self.url,
                    fallback_name=self.header_filename,
                )
            else:
                filename = _download_filename_with_extension(
                    self.header_filename, self.url, fallback_name=self.header_filename
                )
            self._cleanup_reserved()  # old-name placeholder abandoned by the CD rename
            self._use_model_target(filename)

    def _announce(self, resp) -> int | None:
        """Say what is being downloaded, make sure a partial file exists, and check the declared size."""
        logger.info(f"⬇️  Downloading {self.filename}...")
        # Safety net: an archive upgrade path may leave partial_path unset;
        # a partial path must always exist before the transfer body opens it.
        if not self.archive_download or self.partial_path is None:
            self.partial_path, self.replace_on_success = _download_partial_path(cast(str, self.outpath))
        content_length = _response_header(resp, "Content-Length")
        try:
            total_size = int(content_length) if content_length else None
        except ValueError:
            total_size = None
        if total_size is not None and total_size > self.max_download_bytes:
            _remove_partial_file(self.partial_path)
            _reject_oversized_download(
                self.args,
                self.source.original,
                self.source.normalized,
                self.url,
                self.outpath,
                0,
                self.max_download_bytes,
                content_length=total_size,
            )
        return total_size

    # --- the transfer ---------------------------------------------------------

    def _start_progress(self, total_size):
        """A Rich progress bar for an interactive run, else ``(None, None)``."""
        args = self.args
        if not (self.control is None and not getattr(args, "json", False) and getattr(args, "progress", True)):
            return None, None
        try:
            from rich.progress import (
                BarColumn,
                DownloadColumn,
                Progress,
                TextColumn,
                TimeRemainingColumn,
                TransferSpeedColumn,
            )
        except ImportError:
            return None, None
        progress = Progress(
            TextColumn("[bold blue]{task.description}", justify="right"),
            BarColumn(bar_width=None),
            "[progress.percentage]{task.percentage:>3.1f}%",
            "•",
            DownloadColumn(),
            "•",
            TransferSpeedColumn(),
            "•",
            TimeRemainingColumn(),
            transient=True,
        )
        progress.start()
        try:
            return progress, progress.add_task("Downloading", total=total_size)
        except BaseException:
            progress.stop()
            raise

    def _transfer(self, resp, total_size, started, dog) -> None:
        """Stream the body to the partial file, enforcing size, cancel and deadline."""
        control = self.control
        downloaded = 0
        last_percent_reported = -10
        exceeded_limit = False
        cancelled = False

        if control is not None:
            control.check_cancelled("Download cancelled.")
            control.report("Downloading", 0 if total_size else None, self.filename)

        # partial_path is always set before the transfer body (archive or
        # _download_partial_path); cast keeps mypy happy without a runtime branch.
        download_path = cast(str, self.partial_path)
        progress = None
        task_id = None
        try:
            progress, task_id = self._start_progress(total_size)
            with open(download_path, "wb") as f:
                while True:
                    if control is not None and control.is_cancelled:
                        cancelled = True
                        break
                    chunk = _read_chunk(resp, _CHUNK_SIZE)
                    if not chunk:
                        _raise_if_stopped(dog, self.deadline_seconds, downloaded)
                        break
                    if control is not None and control.is_cancelled:
                        cancelled = True
                        break
                    check_download_deadline(started, self.deadline_seconds, self.clock, downloaded)
                    f.write(chunk)
                    downloaded += len(chunk)
                    if downloaded > self.max_download_bytes:
                        exceeded_limit = True
                        break

                    if control is not None:
                        pct = int((downloaded / total_size) * 100) if (total_size and total_size > 0) else None
                        control.report("Downloading", pct, self.filename)
                    if progress and task_id is not None:
                        progress.update(task_id, completed=downloaded)
                    elif total_size and total_size > 0:
                        percent = int((downloaded / total_size) * 100)
                        if percent - last_percent_reported >= 10:
                            logger.info(
                                f"   Download progress: {percent}% ({downloaded // 1024}KB / {total_size // 1024}KB)"
                            )
                            last_percent_reported = percent
        finally:
            if progress:
                progress.stop()

        if cancelled:
            _remove_partial_file(download_path)
            self._cleanup_reserved()
            raise OperationCancelled("Download cancelled.")

        if exceeded_limit:
            _remove_partial_file(download_path)
            _reject_oversized_download(
                self.args,
                self.source.original,
                self.source.normalized,
                self.url,
                self.outpath,
                downloaded,
                self.max_download_bytes,
            )

        if total_size is not None and downloaded < total_size:
            _remove_partial_file(download_path)
            self._fail(
                EXIT_NETWORK_ERROR,
                f"Download ended early: received {downloaded} of {total_size} bytes.",
                "download",
                path=self.outpath,
                received_bytes=downloaded,
                expected_bytes=total_size,
            )

    # --- after the transfer ----------------------------------------------------

    def _finish(self):
        """Check the file, move it into place, unpack a ZIP, record and return the result."""
        finished_path = cast(str, self.partial_path)
        size = os.path.getsize(finished_path)
        if size <= 0:
            _remove_partial_file(finished_path)
            self._cleanup_reserved()  # drop the 0-byte reserved placeholder
            self._fail(
                EXIT_FILE_ERROR,
                "Downloaded file is empty; refusing to use it.",
                "download",
                path=self.outpath,
                bytes=size,
            )
        if self.replace_on_success:
            os.replace(finished_path, cast(str, self.outpath))
            self.partial_path = None
            # outpath now holds the real bytes; keep it (stop tracking as a placeholder).
            self._release_reserved(cast(str, self.outpath))
        if self.archive_download:
            return self._finish_archive()
        outpath = cast(str, self.outpath)
        logger.info(f"✅ Downloaded: {_path_for_message(outpath)} ({size // 1024}KB)")
        self._record(outpath, self.filename, size)
        return DownloadResult(outpath)

    def _record(self, path: str, filename: str, size: int, archive_entry: str | None = None) -> None:
        payload = {
            "status": "downloaded",
            "command": "download",
            **self.source.report_fields(),
            "download_url": _redact_url_credentials(self.url),
            "path": path,
            "filename": filename,
            "bytes": size,
        }
        if archive_entry is not None:
            payload["archive_entry"] = archive_entry
        _record_download_success(self.args, payload)

    def _extract_archive(self, archive_path: str):
        """Unpack the model from the downloaded ZIP, failing with a clear error."""
        control = self.control
        if control is not None:
            control.check_cancelled("Download cancelled.")
            control.report("Extracting", None, self.filename)
        try:
            return _extract_zip_model(archive_path, self.outdir, self.args, noncolliding_path=self.noncolliding)
        except OSError as exc:
            _remove_partial_file(archive_path)
            self._fail(
                EXIT_FILE_ERROR,
                f"Failed to extract archive: {_exception_for_message(exc)}",
                "extract",
                path=archive_path,
            )
        except ValueError as exc:
            _remove_partial_file(archive_path)
            self.partial_path = None
            self._fail(EXIT_FILE_ERROR, str(exc), "extract", path=archive_path)

    def _canonical_archive_name(self) -> str:
        """URL-derived name for a kept archive, through the same sanitizer as every write path.

        Control characters, Windows-illegal characters and reserved device stems
        come out and the length is capped. Skipping it left os.replace to fail
        with ENAMETOOLONG on a long URL path, which was swallowed and silently
        stranded the archive under its hidden temp name.
        """
        url_basename = _portable_basename(unquote(urlparse(self.url).path))
        if not url_basename.lower().endswith(".zip"):
            header_stem = os.path.splitext(self.header_filename)[0] if self.header_filename else ""
            raw_name = _sanitize_download_filename(header_stem) if header_stem else (url_basename or "archive.zip")
        else:
            raw_name = url_basename
        canonical_name = _sanitize_download_filename(raw_name)
        if not canonical_name.lower().endswith(".zip"):
            canonical_name = _download_filename_with_extension(
                canonical_name, "archive.zip", fallback_name="archive.zip"
            )
        return canonical_name

    def _keep_or_drop_archive(self, archive_path: str) -> None:
        """Keep a multi-model ZIP next to the output, or delete the temp archive."""
        try:
            models_in_archive = len(list_zip_files(archive_path).entries)
        except Exception:
            models_in_archive = 0

        ephemeral_output = bool(_namespace_get(self.args, "ephemeral_output", False))
        if models_in_archive > 1 and not ephemeral_output:
            canonical_name = self._canonical_archive_name()
            target_archive_path = self.noncolliding(os.path.join(self.outdir, canonical_name))
            try:
                os.replace(archive_path, target_archive_path)
                archive_path = target_archive_path
            except OSError as exc:
                _remove_partial_file(target_archive_path)
                logger.debug(f"Could not rename preserved archive to {canonical_name}: {exc}")
            logger.info(
                f"📦 Archive contains {models_in_archive} model files; preserved archive at {_path_for_message(archive_path)}"
            )
        else:
            _remove_partial_file(archive_path)
            if models_in_archive > 1 and ephemeral_output:
                logger.info(
                    f"📦 Archive contains {models_in_archive} model files; "
                    "re-run with --file <name> to select another or --output <dir> to keep the archive."
                )

    def _finish_archive(self):
        archive_path = cast(str, self.outpath)
        extracted_path, extracted_filename, archive_entry, size = self._extract_archive(archive_path)
        self._keep_or_drop_archive(archive_path)
        self.partial_path = None
        logger.info(f"✅ Downloaded: {_path_for_message(extracted_path)} ({size // 1024}KB)")
        self._record(extracted_path, extracted_filename, size, archive_entry=archive_entry)
        return DownloadResult(extracted_path, archive_entry=archive_entry, extracted_path=extracted_path)
