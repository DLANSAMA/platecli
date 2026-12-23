"""The `download` command: HTTP fetch loop, redirects, HTML resolution, limits."""

from __future__ import annotations

import http.client
import os
import tempfile
import urllib.error
import urllib.request
import zipfile
from typing import Any, cast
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
    HTML_LINK_SCAN_LIMIT,
)
from bambu_cli.contracts import CatalogFile, FileList
from bambu_cli.download.extract import (
    _extract_zip_model,
    _is_archive_download,
    _is_zip_content_type,
    list_zip_files,
)
from bambu_cli.download.html_links import _is_html_content_type, _resolve_html_model_link
from bambu_cli.download.naming import (
    _download_filename_with_extension,
    _download_target_filename,
    _file_extension,
    _filename_from_content_disposition,
    _sanitize_download_filename,
)
from bambu_cli.download.validation import (
    _iri_to_uri,
    _is_http_url,
    _known_unsupported_content_type,
    _known_unsupported_download_extension,
    _names_a_model_file,
    _normalize_url_input,
    _reject_oversized_download,
    _reject_unsupported_content_type,
    _reject_unsupported_download_extension,
    _validate_download_url_or_exit,
    _validate_http_url_or_exit,
    _validate_max_download_mb_or_exit,
)
from bambu_cli.errors import BambuError
from bambu_cli.fsutil import _download_partial_path, _noncolliding_path, _portable_basename, _remove_partial_file
from bambu_cli.jsonio import redact_url_credentials as _redact_url_credentials
from bambu_cli.logging_utils import logger
from bambu_cli.netsafety import BlockedAddressError, build_safe_opener, polite_open, user_agent_for_url
from bambu_cli.operation import OperationCancelled, OperationControl
from bambu_cli.paths import exception_for_message as _exception_for_message
from bambu_cli.paths import expand_path as _expand_path
from bambu_cli.paths import path_for_message as _path_for_message
from bambu_cli.printables import PrintablesResolution, is_printables_url
from bambu_cli.printables import list_printables_files as _default_list_printables_files
from bambu_cli.printables import resolve_printables as _default_resolve_printables
from bambu_cli.textsafe import display_safe
from bambu_cli.utils import _ensure_output_dir, _record_download_success, emit_json, emit_json_error

# Appended to the two "this HTML page is not a model" errors so the next step is
# in the ERROR line itself (one concrete example of a source that works).
_HTML_SOURCE_HINT = (
    "Use a direct model URL such as https://example.com/model.stl (.stl/.step/.stp/.obj/.3mf/.gcode/.zip), "
    "a Printables model page, or a local file."
)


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
    source_kind = catalog.source_kind if catalog.source_kind in ("printables", "zip", "file") else "file"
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
            title=catalog.title,
        )
        emit_json(payload)
        return

    title = f" ({catalog.title})" if catalog.title else ""
    logger.info(f"📋 Found {len(catalog.entries)} supported file(s) in {catalog.source_kind}{title}:")
    for entry in catalog.entries:
        logger.info(f"   {entry.index}. {format_catalog_entry(entry)}")
    if len(catalog.entries) > 1:
        logger.info("   Use --file <name|index> to select a specific file.")


def _stream_url_to_temp_for_catalog(
    url: str,
    *,
    max_download_mb: int = DEFAULT_MAX_DOWNLOAD_MB,
    opener_factory=None,
) -> tuple[str, str, int, bool]:
    """Download *url* into a temporary file (within *max_download_mb*) for catalog inspection.

    Returns ``(temp_path, filename, size_bytes, is_archive)``. Caller must unlink ``temp_path``.
    """
    _openers = opener_factory if opener_factory is not None else build_safe_opener
    safe_opener = _openers()
    max_bytes = int(max_download_mb) * 1024 * 1024
    _validate_http_url_or_exit(url)

    req = urllib.request.Request(_iri_to_uri(url), headers={"Accept": "*/*", "User-Agent": user_agent_for_url(url)})
    tmp_path: str | None = None
    try:
        with polite_open(safe_opener, req, timeout=DOWNLOAD_TIMEOUT) as resp:
            final_url = _response_url(resp) or url
            if final_url != url:
                _validate_http_url_or_exit(final_url)
            content_type = _response_header(resp, "Content-Type")
            cd_name = _filename_from_content_disposition(_response_header(resp, "Content-Disposition"))
            media_type = (content_type or "").split(";", 1)[0].strip().lower()
            if _is_html_content_type(content_type):
                raise ValueError(
                    f"Unsupported source file type: download URL returned HTML content type '{media_type}', "
                    "not a model file or ZIP archive."
                )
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
                    chunk = resp.read(65536)
                    if not chunk:
                        break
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
    list_printables=None,
) -> FileCatalog:
    """Inspect a Printables URL, ZIP archive (local or remote), or local model file into a :class:`FileCatalog`."""
    normalized = _normalize_url_input(source)
    if is_printables_url(normalized):
        _list_fn = list_printables if list_printables is not None else _default_list_printables_files
        res = _list_fn(normalized)
        if not res.ok or res.catalog is None:
            extra_err: dict[str, Any] = {}
            if res.reason:
                extra_err["reason"] = res.reason
            if res.remedy:
                extra_err["remedy"] = res.remedy
            raise BambuError(
                res.error or "Failed to list files from Printables model URL.",
                exit_code=EXIT_COMMAND_ERROR,
                failed_step="resolve",
                extra=extra_err,
            )
        return res.catalog

    if _is_http_url(normalized):
        tmp_path, filename, size, is_archive = _stream_url_to_temp_for_catalog(
            normalized,
            max_download_mb=max_download_mb,
            opener_factory=opener_factory,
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


def _cmd_download(
    args,
    *,
    opener_factory=None,
    resolve_printables=None,
    list_printables=None,
    noncolliding_path=None,
    control: OperationControl | None = None,
):
    """Download a model or printer-ready file from a URL. Auto-resolves Printables page URLs.

    Collaborators (opener factory, Printables resolver, collision path helper)
    are injectable so tests pass fakes instead of patching module globals.
    Defaults are the real production implementations.
    """
    from bambu_cli import utils

    _openers = opener_factory if opener_factory is not None else build_safe_opener
    _resolve = resolve_printables if resolve_printables is not None else _default_resolve_printables
    _noncolliding = noncolliding_path if noncolliding_path is not None else _noncolliding_path

    utils._LAST_DOWNLOAD_PAYLOAD = None
    source_url = args.url
    url = _normalize_url_input(source_url)
    normalized_source = url if url != source_url else None
    source_report = _redact_url_credentials(source_url)
    normalized_source_report = _redact_url_credentials(normalized_source)
    max_download_bytes = _validate_max_download_mb_or_exit(args)
    _validate_download_url_or_exit(args, source_url, normalized_source, url, "validate", "Invalid URL source")
    is_printables_model = is_printables_url(url)
    if not is_printables_model:
        _reject_unsupported_download_extension(args, source_url, normalized_source, url, urlparse(url).path)

    if _namespace_get(args, "list_files", False):
        try:
            catalog = inspect_source_catalog(
                url,
                max_download_mb=int(_namespace_get(args, "max_download_mb", DEFAULT_MAX_DOWNLOAD_MB)),
                opener_factory=_openers,
                list_printables=list_printables,
            )
        except BambuError as exc:
            extra_list: dict[str, str] = {}
            exc_extra = exc.extra if isinstance(getattr(exc, "extra", None), dict) else {}
            if exc_extra.get("reason"):
                extra_list["reason"] = str(exc_extra["reason"])
            if exc_extra.get("remedy"):
                extra_list["remedy"] = str(exc_extra["remedy"])
            emit_json_error(
                args,
                "download",
                getattr(exc, "exit_code", None) or EXIT_COMMAND_ERROR,
                str(exc) or "Failed to list files.",
                failed_step=getattr(exc, "failed_step", None) or "resolve",
                source=source_report,
                normalized_source=normalized_source_report,
                **extra_list,
            )
        except urllib.error.HTTPError as exc:
            message = f"Download failed: HTTP Error {exc.code} ({display_safe(exc.reason)})"
            if exc.code == 404:
                logger.info("   The requested file or model does not exist. Check that the URL is correct.")
            elif exc.code == 403:
                logger.info("   Access is forbidden. Printables or the host may be blocking automated requests.")
            try:
                exc.close()
            except Exception:
                pass
            emit_json_error(
                args,
                "download",
                EXIT_NETWORK_ERROR,
                message,
                failed_step="download",
                source=source_report,
                normalized_source=normalized_source_report,
                download_url=_redact_url_credentials(url),
                http_status=exc.code,
            )
        except (urllib.error.URLError, http.client.HTTPException) as exc:
            # urllib wraps a connect-time error in a second URLError, so the guard's
            # refusal arrives either bare or as ``.reason``.
            blocked = exc if isinstance(exc, BlockedAddressError) else getattr(exc, "reason", None)
            if isinstance(blocked, BlockedAddressError):
                from bambu_cli.context import current_settings

                message = (
                    f"Refusing to download from {blocked.host}: it resolves only to private or local addresses "
                    f"({', '.join(blocked.addresses)})."
                )
                if not current_settings().allow_private_ips:
                    message += " Pass --allow-private-ips to allow a LAN download."
                emit_json_error(
                    args,
                    "download",
                    EXIT_COMMAND_ERROR,
                    message,
                    failed_step="validate",
                    source=source_report,
                    normalized_source=normalized_source_report,
                    download_url=_redact_url_credentials(url),
                    blocked_addresses=blocked.addresses,
                )
            message = f"Network error during download: {exc}"
            logger.info("   Please check your internet connection or verify the domain name resolves correctly.")
            emit_json_error(
                args,
                "download",
                EXIT_NETWORK_ERROR,
                message,
                failed_step="download",
                source=source_report,
                normalized_source=normalized_source_report,
                download_url=_redact_url_credentials(url),
            )
        except (ValueError, OSError) as exc:
            message = _exception_for_message(exc)
            emit_json_error(
                args,
                "download",
                EXIT_FILE_ERROR,
                message,
                failed_step="extract",
                source=source_report,
                normalized_source=normalized_source_report,
            )
        emit_file_catalog(args, "download", catalog)
        return None

    if args.output:
        outdir = (
            str(args.output) if _namespace_get(args, "_resolved_paths", False) is True else _expand_path(args.output)
        )
    else:
        outdir = tempfile.gettempdir()
    if outdir.startswith("-"):
        message = f"Invalid output directory: {_path_for_message(outdir)}"
        emit_json_error(
            args,
            "download",
            EXIT_COMMAND_ERROR,
            message,
            failed_step="validate",
            source=source_report,
            normalized_source=normalized_source_report,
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
            source=source_report,
            normalized_source=normalized_source_report,
            output=outdir,
        )
    headers = {
        "Accept": "*/*",
    }

    file_selector = _namespace_get(args, "file")
    if file_selector is not None and is_printables_model:
        resolution = _resolve(url, file_selector=file_selector)
    else:
        resolution = _resolve(url)
    if isinstance(resolution, PrintablesResolution):
        resolved_url = resolution.url if resolution.ok else None
        stl_name = resolution.filename if resolution.ok else None
        res_failure = resolution if not resolution.ok else None
    else:
        resolved_url, stl_name = resolution
        res_failure = None

    # If the URL was a Printables page, it may have been resolved successfully.
    # If it was a Printables page and failed, surface why and what to do.
    if is_printables_model:
        if not resolved_url:
            extra: dict[str, str] = {}
            error_message = "Failed to resolve Printables model URL."
            exit_code = EXIT_COMMAND_ERROR
            if res_failure is not None:
                if res_failure.error:
                    error_message = res_failure.error
                if res_failure.reason:
                    extra["reason"] = res_failure.reason
                    if res_failure.reason == "printables_file_not_found":
                        exit_code = EXIT_FILE_ERROR
                if res_failure.remedy:
                    extra["remedy"] = res_failure.remedy
            emit_json_error(
                args,
                "download",
                exit_code,
                error_message,
                failed_step="resolve",
                source=source_report,
                normalized_source=normalized_source_report,
                **extra,
            )
        url = resolved_url
        _validate_download_url_or_exit(
            args, source_url, normalized_source, url, "validate", "Invalid resolved download URL"
        )
        _reject_unsupported_download_extension(args, source_url, normalized_source, url, stl_name)
        _reject_unsupported_download_extension(args, source_url, normalized_source, url, urlparse(url).path)
    else:
        # Security: Validate URL scheme to prevent SSRF (e.g. file://)
        _validate_download_url_or_exit(
            args, source_url, normalized_source, url, "validate", "Invalid resolved download URL"
        )

    partial_path = None
    replace_on_success = False
    outpath = None
    header_filename: str | None = None
    safe_opener = _openers()
    # `_noncolliding` reserves the final output name by CREATING a 0-byte file
    # (ftps._noncolliding_path uses O_CREAT|O_EXCL). Every reservation is tracked
    # here so an abandoned placeholder (retarget, HTML re-resolve, or any failure
    # path) is unlinked instead of leaking a 0-byte model file with the requested
    # name that a later run/agent could mistake for a real download.
    reserved_paths: set[str] = set()

    def _reserve(path):
        reserved = _noncolliding(path)
        reserved_paths.add(reserved)
        return reserved

    def _release_reserved(path):
        """Stop tracking a reserved placeholder without deleting it (kept as real output)."""
        reserved_paths.discard(path)

    def _cleanup_reserved():
        """Unlink every still-tracked placeholder, ignoring errors.

        On success a kept output is removed from tracking first via
        ``_release_reserved`` before this runs, so it is never unlinked here.
        """
        for path in list(reserved_paths):
            try:
                os.unlink(path)
            except OSError:
                pass
            reserved_paths.discard(path)

    try:
        for _html_resolution_attempt in range(3):
            # A previous loop pass may have reserved a placeholder before deciding
            # to re-resolve an HTML page; drop it so it never leaks.
            _cleanup_reserved()
            archive_download = _is_archive_download(url, stl_name)
            if archive_download:
                archive_temp = tempfile.NamedTemporaryFile(  # noqa: SIM115 — closed immediately; only the name is used
                    prefix=".bambu-download-", suffix=".zip", dir=outdir, delete=False
                )
                outpath = archive_temp.name
                archive_temp.close()
                filename = _portable_basename(outpath)
                partial_path = outpath
                replace_on_success = False
            else:
                filename = _download_target_filename(args, url, stl_name)
                outpath = os.path.join(outdir, filename)
                outpath = _reserve(outpath)
                filename = _portable_basename(outpath)
            req = urllib.request.Request(_iri_to_uri(url), headers={**headers, "User-Agent": user_agent_for_url(url)})
            with polite_open(safe_opener, req, timeout=DOWNLOAD_TIMEOUT) as resp:
                final_url = _response_url(resp)
                redirected = bool(final_url and final_url != url)
                if redirected and final_url:
                    try:
                        _validate_download_url_or_exit(
                            args,
                            source_url,
                            normalized_source,
                            final_url,
                            "download",
                            "Invalid redirected download URL",
                        )
                        if _known_unsupported_download_extension(urlparse(final_url).path):
                            _remove_partial_file(partial_path)
                            partial_path = None
                        _reject_unsupported_download_extension(
                            args,
                            source_url,
                            normalized_source,
                            final_url,
                            urlparse(final_url).path,
                            failed_step="download",
                        )
                    except BambuError:
                        _remove_partial_file(partial_path)
                        partial_path = None
                        raise
                    url = final_url
                    if not stl_name and not _namespace_get(args, "name") and not archive_download:
                        _cleanup_reserved()  # old-name placeholder is abandoned by the rename
                        filename = _download_target_filename(args, url, stl_name)
                        outpath = os.path.join(outdir, filename)
                        outpath = _reserve(outpath)
                        filename = _portable_basename(outpath)
                content_type = _response_header(resp, "Content-Type")
                if redirected and _names_a_model_file(url) and not _is_zip_content_type(content_type):
                    archive_download = False
                    if stl_name and _file_extension(stl_name) in ARCHIVE_DOWNLOAD_EXTENSIONS:
                        stl_name = None
                    if partial_path and filename.startswith(".bambu-download-"):
                        _remove_partial_file(partial_path)
                        partial_path = None
                        filename = _download_target_filename(args, url, stl_name)
                        outpath = os.path.join(outdir, filename)
                        outpath = _reserve(outpath)
                        filename = _portable_basename(outpath)
                        replace_on_success = False
                else:
                    archive_download = archive_download or _is_archive_download(url, stl_name, content_type)
                if archive_download and not filename.startswith(".bambu-download-"):
                    if partial_path and partial_path != outpath:
                        _remove_partial_file(partial_path)
                    # The resolved-name placeholder (if any) is abandoned for an archive temp.
                    _cleanup_reserved()
                    archive_temp = tempfile.NamedTemporaryFile(  # noqa: SIM115 — closed immediately; only the name is used
                        prefix=".bambu-download-", suffix=".zip", dir=outdir, delete=False
                    )
                    outpath = archive_temp.name
                    archive_temp.close()
                    filename = _portable_basename(outpath)
                    partial_path = outpath
                    replace_on_success = False
                if _is_html_content_type(content_type):
                    if partial_path == outpath and outpath and filename.startswith(".bambu-download-"):
                        _remove_partial_file(partial_path)
                        partial_path = None
                    page_bytes = resp.read(HTML_LINK_SCAN_LIMIT + 1)
                    resolved_html_url, resolved_html_name = _resolve_html_model_link(page_bytes, url)
                    if resolved_html_url and resolved_html_url != url:
                        logger.info(
                            f"🔗 Found model file link on page: {display_safe(resolved_html_name or resolved_html_url)}"
                        )
                        url = resolved_html_url
                        stl_name = resolved_html_name or stl_name
                        _validate_download_url_or_exit(
                            args,
                            source_url,
                            normalized_source,
                            url,
                            "resolve",
                            "Invalid resolved HTML model URL",
                        )
                        _reject_unsupported_download_extension(
                            args, source_url, normalized_source, url, stl_name, failed_step="resolve"
                        )
                        _reject_unsupported_download_extension(
                            args, source_url, normalized_source, url, urlparse(url).path, failed_step="resolve"
                        )
                        continue
                    # emit_json_error logs once and raises, so the next step has to
                    # live in the message itself.
                    message = f"HTML page did not contain a direct model file link. {_HTML_SOURCE_HINT}"
                    emit_json_error(
                        args,
                        "download",
                        EXIT_FILE_ERROR,
                        message,
                        failed_step="resolve",
                        source=source_report,
                        normalized_source=normalized_source_report,
                        download_url=_redact_url_credentials(url),
                    )
                if not archive_download:
                    _reject_unsupported_content_type(args, source_url, normalized_source, url, content_type)

                header_filename = _filename_from_content_disposition(_response_header(resp, "Content-Disposition"))
                if header_filename and _is_archive_download(url, header_filename, content_type):
                    archive_download = True
                # An archive upgrade (URL/content-type OR a Content-Disposition
                # filename) always needs an archive temp to stream into. Creating
                # it must NOT be gated on `--name`/stl_name: when stl_name is set
                # and no --name is given that gate is False, so without this branch
                # partial_path stays None and the transfer body would open(None).
                if archive_download and not filename.startswith(".bambu-download-"):
                    if partial_path != outpath and partial_path:
                        _remove_partial_file(partial_path)
                    # Drop the resolved-name placeholder reserved for this outpath.
                    _cleanup_reserved()
                    archive_temp = tempfile.NamedTemporaryFile(  # noqa: SIM115 — closed immediately; only the name is used
                        prefix=".bambu-download-", suffix=".zip", dir=outdir, delete=False
                    )
                    outpath = archive_temp.name
                    archive_temp.close()
                    filename = _portable_basename(outpath)
                    partial_path = outpath
                    replace_on_success = False
                # Non-archive Content-Disposition rename (the archive case is fully
                # handled by the archive-temp block above).
                if not archive_download and header_filename and (_namespace_get(args, "name") or not stl_name):
                    _reject_unsupported_download_extension(
                        args, source_url, normalized_source, url, header_filename, failed_step="download"
                    )
                    if _namespace_get(args, "name"):
                        filename = _download_filename_with_extension(
                            _sanitize_download_filename(_namespace_get(args, "name")),
                            url,
                            fallback_name=header_filename,
                        )
                    else:
                        filename = _download_filename_with_extension(
                            header_filename, url, fallback_name=header_filename
                        )
                    _cleanup_reserved()  # old-name placeholder abandoned by the CD rename
                    outpath = os.path.join(outdir, filename)
                    outpath = _reserve(outpath)
                    filename = _portable_basename(outpath)

                logger.info(f"⬇️  Downloading {filename}...")
                # Safety net: an archive upgrade path may leave partial_path unset;
                # a partial path must always exist before the transfer body opens it.
                if not archive_download or partial_path is None:
                    partial_path, replace_on_success = _download_partial_path(outpath)
                content_length = _response_header(resp, "Content-Length")
                try:
                    total_size = int(content_length) if content_length else None
                except ValueError:
                    total_size = None
                if total_size is not None and total_size > max_download_bytes:
                    _remove_partial_file(partial_path)
                    _reject_oversized_download(
                        args,
                        source_url,
                        normalized_source,
                        url,
                        outpath,
                        0,
                        max_download_bytes,
                        content_length=total_size,
                    )

                chunk_size = 65536  # 64KB chunks
                downloaded = 0
                last_percent_reported = -10
                download_exceeded_limit = False
                download_cancelled = False

                if control is not None:
                    control.check_cancelled("Download cancelled.")
                    control.report("Downloading", 0 if total_size else None, filename)

                # partial_path is always set before the transfer body (archive or
                # _download_partial_path); cast keeps mypy happy without a runtime branch.
                download_path = cast(str, partial_path)
                progress = None
                task_id = None
                try:
                    if control is None and not getattr(args, "json", False) and getattr(args, "progress", True):
                        try:
                            from rich.progress import (
                                BarColumn,
                                DownloadColumn,
                                Progress,
                                TextColumn,
                                TimeRemainingColumn,
                                TransferSpeedColumn,
                            )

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
                            task_id = progress.add_task("Downloading", total=total_size)
                        except ImportError:
                            pass

                    with open(download_path, "wb") as f:
                        while True:
                            if control is not None and control.is_cancelled:
                                download_cancelled = True
                                break
                            chunk = resp.read(chunk_size)
                            if not chunk:
                                break
                            if control is not None and control.is_cancelled:
                                download_cancelled = True
                                break
                            f.write(chunk)
                            downloaded += len(chunk)
                            if downloaded > max_download_bytes:
                                download_exceeded_limit = True
                                break

                            if control is not None:
                                pct = int((downloaded / total_size) * 100) if (total_size and total_size > 0) else None
                                control.report("Downloading", pct, filename)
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

                if download_cancelled:
                    _remove_partial_file(download_path)
                    _cleanup_reserved()
                    raise OperationCancelled("Download cancelled.")

                if download_exceeded_limit:
                    _remove_partial_file(download_path)
                    _reject_oversized_download(
                        args,
                        source_url,
                        normalized_source,
                        url,
                        outpath,
                        downloaded,
                        max_download_bytes,
                    )

                if total_size is not None and downloaded < total_size:
                    _remove_partial_file(download_path)
                    message = f"Download ended early: received {downloaded} of {total_size} bytes."
                    emit_json_error(
                        args,
                        "download",
                        EXIT_NETWORK_ERROR,
                        message,
                        failed_step="download",
                        source=source_report,
                        normalized_source=normalized_source_report,
                        download_url=_redact_url_credentials(url),
                        path=outpath,
                        received_bytes=downloaded,
                        expected_bytes=total_size,
                    )

            finished_path = cast(str, partial_path)
            size = os.path.getsize(finished_path)
            if size <= 0:
                _remove_partial_file(finished_path)
                _cleanup_reserved()  # drop the 0-byte reserved placeholder
                message = "Downloaded file is empty; refusing to use it."
                emit_json_error(
                    args,
                    "download",
                    EXIT_FILE_ERROR,
                    message,
                    failed_step="download",
                    source=source_report,
                    normalized_source=normalized_source_report,
                    download_url=_redact_url_credentials(url),
                    path=outpath,
                    bytes=size,
                )
            if replace_on_success:
                os.replace(finished_path, outpath)
                partial_path = None
                # outpath now holds the real bytes; keep it (stop tracking as a placeholder).
                _release_reserved(outpath)
            if archive_download:
                if control is not None:
                    control.check_cancelled("Download cancelled.")
                    control.report("Extracting", None, filename)
                archive_path = outpath
                try:
                    extracted_path, extracted_filename, archive_entry, size = _extract_zip_model(
                        archive_path, outdir, args, noncolliding_path=_noncolliding
                    )
                except OSError as exc:
                    _remove_partial_file(archive_path)
                    message = f"Failed to extract archive: {_exception_for_message(exc)}"
                    emit_json_error(
                        args,
                        "download",
                        EXIT_FILE_ERROR,
                        message,
                        failed_step="extract",
                        source=source_report,
                        normalized_source=normalized_source_report,
                        download_url=_redact_url_credentials(url),
                        path=archive_path,
                    )
                except ValueError as exc:
                    _remove_partial_file(archive_path)
                    partial_path = None
                    message = str(exc)
                    emit_json_error(
                        args,
                        "download",
                        EXIT_FILE_ERROR,
                        message,
                        failed_step="extract",
                        source=source_report,
                        normalized_source=normalized_source_report,
                        download_url=_redact_url_credentials(url),
                        path=archive_path,
                    )
                models_in_archive = 0
                try:
                    models_in_archive = len(list_zip_files(archive_path).entries)
                except Exception:
                    models_in_archive = 0

                ephemeral_output = bool(_namespace_get(args, "ephemeral_output", False))
                if models_in_archive > 1 and not ephemeral_output:
                    # The name is URL-derived, so it goes through the same
                    # sanitizer as every other write path: control characters,
                    # Windows-illegal characters and reserved device stems out,
                    # length capped. Skipping it left os.replace to fail with
                    # ENAMETOOLONG on a long URL path -- swallowed below, which
                    # silently stranded the archive under its hidden temp name.
                    url_basename = _portable_basename(unquote(urlparse(url).path))
                    if not url_basename.lower().endswith(".zip"):
                        header_stem = os.path.splitext(header_filename)[0] if header_filename else ""
                        raw_name = (
                            _sanitize_download_filename(header_stem) if header_stem else (url_basename or "archive.zip")
                        )
                    else:
                        raw_name = url_basename
                    canonical_name = _sanitize_download_filename(raw_name)
                    if not canonical_name.lower().endswith(".zip"):
                        canonical_name = _download_filename_with_extension(
                            canonical_name, "archive.zip", fallback_name="archive.zip"
                        )
                    target_archive_path = _noncolliding(os.path.join(outdir, canonical_name))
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
                partial_path = None
                logger.info(f"✅ Downloaded: {_path_for_message(extracted_path)} ({size // 1024}KB)")
                _record_download_success(
                    args,
                    {
                        "status": "downloaded",
                        "command": "download",
                        "source": source_report,
                        "normalized_source": normalized_source_report,
                        "download_url": _redact_url_credentials(url),
                        "path": extracted_path,
                        "filename": extracted_filename,
                        "archive_entry": archive_entry,
                        "bytes": size,
                    },
                )
                return DownloadResult(extracted_path, archive_entry=archive_entry, extracted_path=extracted_path)
            logger.info(f"✅ Downloaded: {_path_for_message(outpath)} ({size // 1024}KB)")
            _record_download_success(
                args,
                {
                    "status": "downloaded",
                    "command": "download",
                    "source": source_report,
                    "normalized_source": normalized_source_report,
                    "download_url": _redact_url_credentials(url),
                    "path": outpath,
                    "filename": filename,
                    "bytes": size,
                },
            )
            return DownloadResult(outpath)

        message = f"Could not resolve HTML page to a direct model file. {_HTML_SOURCE_HINT}"
        emit_json_error(
            args,
            "download",
            EXIT_FILE_ERROR,
            message,
            failed_step="resolve",
            source=source_report,
            normalized_source=normalized_source_report,
            download_url=_redact_url_credentials(url),
        )
    except urllib.error.HTTPError as e:
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        message = f"Download failed: HTTP Error {e.code} ({display_safe(e.reason)})"
        if e.code == 404:
            logger.info("   The requested file or model does not exist. Check that the URL is correct.")
        elif e.code == 403:
            logger.info("   Access is forbidden. Printables or the host may be blocking automated requests.")
        try:
            e.close()
        except Exception:
            pass
        emit_json_error(
            args,
            "download",
            EXIT_NETWORK_ERROR,
            message,
            failed_step="download",
            source=source_report,
            normalized_source=normalized_source_report,
            download_url=_redact_url_credentials(url),
            http_status=e.code,
            path=outpath,
        )
    except (urllib.error.URLError, http.client.HTTPException) as e:
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        # urllib wraps a connect-time error in a second URLError, so the guard's
        # refusal arrives either bare or as ``.reason``.
        blocked = e if isinstance(e, BlockedAddressError) else getattr(e, "reason", None)
        if isinstance(blocked, BlockedAddressError):
            from bambu_cli.context import current_settings

            message = (
                f"Refusing to download from {blocked.host}: it resolves only to private or local addresses "
                f"({', '.join(blocked.addresses)})."
            )
            # Multicast stays refused even with the override, so only suggest it
            # when it would actually help.
            if not current_settings().allow_private_ips:
                message += " Pass --allow-private-ips to allow a LAN download."
            emit_json_error(
                args,
                "download",
                EXIT_COMMAND_ERROR,
                message,
                failed_step="validate",
                source=source_report,
                normalized_source=normalized_source_report,
                download_url=_redact_url_credentials(url),
                path=outpath,
                blocked_addresses=blocked.addresses,
            )
        message = f"Network error during download: {e}"
        logger.info("   Please check your internet connection or verify the domain name resolves correctly.")
        emit_json_error(
            args,
            "download",
            EXIT_NETWORK_ERROR,
            message,
            failed_step="download",
            source=source_report,
            normalized_source=normalized_source_report,
            download_url=_redact_url_credentials(url),
            path=outpath,
        )
    except OSError as e:
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        message = f"Local file error during download: {_exception_for_message(e)}"
        emit_json_error(
            args,
            "download",
            EXIT_FILE_ERROR,
            message,
            failed_step="download",
            source=source_report,
            normalized_source=normalized_source_report,
            download_url=_redact_url_credentials(url),
            path=outpath,
        )
    except BambuError:
        # Internal abort() paths (oversized, early-end, extract failure, etc.)
        # and cooperative cancellation (OperationCancelled) raise BambuError;
        # drop any partial transfer and 0-byte reserved placeholder left behind.
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        raise
    except KeyboardInterrupt:
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        raise
    except Exception as e:
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        message = f"Download failed: {e}"
        emit_json_error(
            args,
            "download",
            EXIT_NETWORK_ERROR,
            message,
            failed_step="download",
            source=source_report,
            normalized_source=normalized_source_report,
            download_url=_redact_url_credentials(url),
            path=outpath,
        )
    except BaseException:
        # Catch non-Exception BaseExceptions (e.g. SystemExit; KeyboardInterrupt is
        # already handled above), remove partial transfers and placeholders, then re-raise.
        _remove_partial_file(partial_path)
        _cleanup_reserved()
        raise
