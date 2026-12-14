"""Model download pipeline: SSRF-safe HTTP, URL/filename validation, ZIP
extraction, HTML link scraping, and Printables GraphQL resolution.

Collaborators used by the download command (HTTP opener, Printables resolver,
collision-safe paths) are **injected** into ``_cmd_download`` /
``_extract_zip_model`` — tests pass fakes rather than patching this package
namespace. Re-exports below are for convenient imports, not for mock targets.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from bambu_cli.download.downloader import (
        DownloadResult,
        _cmd_download,
        _response_header,
        _response_url,
        emit_file_catalog,
        inspect_source_catalog,
    )
    from bambu_cli.download.extract import (
        _archive_member_exceeded_limit_message,
        _archive_member_too_large_message,
        _extract_zip_model,
        _is_archive_download,
        _is_zip_content_type,
        _select_zip_model_member,
        list_zip_files,
    )
    from bambu_cli.download.html_links import (
        _is_html_content_type,
        _ModelLinkParser,
        _resolve_html_model_link,
    )
    from bambu_cli.download.naming import (
        _download_filename_with_extension,
        _download_source_extension,
        _download_target_filename,
        _file_extension,
        _filename_from_content_disposition,
        _has_command_injection_chars,
        _is_print_ready_name,
        _name_for_message,
        _print_ready_error_message,
        _reject_non_print_ready,
        _safe_remote_name,
        _sanitize_download_filename,
    )
    from bambu_cli.download.validation import (
        _is_http_url,
        _known_unsupported_content_type,
        _known_unsupported_download_extension,
        _looks_like_url,
        _max_download_mb_error,
        _normalize_url_input,
        _reject_oversized_download,
        _reject_unsupported_content_type,
        _reject_unsupported_download_extension,
        _unsupported_download_message,
        _validate_download_url_or_exit,
        _validate_http_url_or_exit,
        _validate_max_download_mb_or_exit,
    )
    from bambu_cli.fsutil import (
        _download_partial_path,
        _noncolliding_path,
        _portable_basename,
        _remove_partial_file,
    )
    from bambu_cli.netsafety import (
        MAX_DOWNLOAD_REDIRECT_HOPS,
        SafeHTTPHandler,
        SafeHTTPRedirectHandler,
        SafeHTTPSHandler,
        _default_user_agent,
        _dns_cache,
        _get_safe_connection,
        build_safe_opener,
        platecli_user_agent,
        polite_open,
        user_agent_for_url,
    )
    from bambu_cli.printables import (
        is_printables_url,
        resolve_printables_url,
    )

_EXPORTS: dict[str, tuple[str, str]] = {
    "DownloadResult": ("bambu_cli.download.downloader", "DownloadResult"),
    "_cmd_download": ("bambu_cli.download.downloader", "_cmd_download"),
    "_response_header": ("bambu_cli.download.downloader", "_response_header"),
    "_response_url": ("bambu_cli.download.downloader", "_response_url"),
    "emit_file_catalog": ("bambu_cli.download.downloader", "emit_file_catalog"),
    "inspect_source_catalog": ("bambu_cli.download.downloader", "inspect_source_catalog"),
    "_archive_member_exceeded_limit_message": (
        "bambu_cli.download.extract",
        "_archive_member_exceeded_limit_message",
    ),
    "_archive_member_too_large_message": ("bambu_cli.download.extract", "_archive_member_too_large_message"),
    "_extract_zip_model": ("bambu_cli.download.extract", "_extract_zip_model"),
    "_is_archive_download": ("bambu_cli.download.extract", "_is_archive_download"),
    "_is_zip_content_type": ("bambu_cli.download.extract", "_is_zip_content_type"),
    "_select_zip_model_member": ("bambu_cli.download.extract", "_select_zip_model_member"),
    "list_zip_files": ("bambu_cli.download.extract", "list_zip_files"),
    "_is_html_content_type": ("bambu_cli.download.html_links", "_is_html_content_type"),
    "_ModelLinkParser": ("bambu_cli.download.html_links", "_ModelLinkParser"),
    "_resolve_html_model_link": ("bambu_cli.download.html_links", "_resolve_html_model_link"),
    "_download_filename_with_extension": ("bambu_cli.download.naming", "_download_filename_with_extension"),
    "_download_source_extension": ("bambu_cli.download.naming", "_download_source_extension"),
    "_download_target_filename": ("bambu_cli.download.naming", "_download_target_filename"),
    "_file_extension": ("bambu_cli.download.naming", "_file_extension"),
    "_filename_from_content_disposition": ("bambu_cli.download.naming", "_filename_from_content_disposition"),
    "_has_command_injection_chars": ("bambu_cli.download.naming", "_has_command_injection_chars"),
    "_is_print_ready_name": ("bambu_cli.download.naming", "_is_print_ready_name"),
    "_name_for_message": ("bambu_cli.download.naming", "_name_for_message"),
    "_print_ready_error_message": ("bambu_cli.download.naming", "_print_ready_error_message"),
    "_reject_non_print_ready": ("bambu_cli.download.naming", "_reject_non_print_ready"),
    "_safe_remote_name": ("bambu_cli.download.naming", "_safe_remote_name"),
    "_sanitize_download_filename": ("bambu_cli.download.naming", "_sanitize_download_filename"),
    "_is_http_url": ("bambu_cli.download.validation", "_is_http_url"),
    "_known_unsupported_content_type": ("bambu_cli.download.validation", "_known_unsupported_content_type"),
    "_known_unsupported_download_extension": (
        "bambu_cli.download.validation",
        "_known_unsupported_download_extension",
    ),
    "_looks_like_url": ("bambu_cli.download.validation", "_looks_like_url"),
    "_max_download_mb_error": ("bambu_cli.download.validation", "_max_download_mb_error"),
    "_normalize_url_input": ("bambu_cli.download.validation", "_normalize_url_input"),
    "_reject_oversized_download": ("bambu_cli.download.validation", "_reject_oversized_download"),
    "_reject_unsupported_content_type": ("bambu_cli.download.validation", "_reject_unsupported_content_type"),
    "_reject_unsupported_download_extension": (
        "bambu_cli.download.validation",
        "_reject_unsupported_download_extension",
    ),
    "_unsupported_download_message": ("bambu_cli.download.validation", "_unsupported_download_message"),
    "_validate_download_url_or_exit": ("bambu_cli.download.validation", "_validate_download_url_or_exit"),
    "_validate_http_url_or_exit": ("bambu_cli.download.validation", "_validate_http_url_or_exit"),
    "_validate_max_download_mb_or_exit": ("bambu_cli.download.validation", "_validate_max_download_mb_or_exit"),
    "_download_partial_path": ("bambu_cli.fsutil", "_download_partial_path"),
    "_noncolliding_path": ("bambu_cli.fsutil", "_noncolliding_path"),
    "_portable_basename": ("bambu_cli.fsutil", "_portable_basename"),
    "_remove_partial_file": ("bambu_cli.fsutil", "_remove_partial_file"),
    "MAX_DOWNLOAD_REDIRECT_HOPS": ("bambu_cli.netsafety", "MAX_DOWNLOAD_REDIRECT_HOPS"),
    "SafeHTTPHandler": ("bambu_cli.netsafety", "SafeHTTPHandler"),
    "SafeHTTPRedirectHandler": ("bambu_cli.netsafety", "SafeHTTPRedirectHandler"),
    "SafeHTTPSHandler": ("bambu_cli.netsafety", "SafeHTTPSHandler"),
    "_default_user_agent": ("bambu_cli.netsafety", "_default_user_agent"),
    "_dns_cache": ("bambu_cli.netsafety", "_dns_cache"),
    "_get_safe_connection": ("bambu_cli.netsafety", "_get_safe_connection"),
    "build_safe_opener": ("bambu_cli.netsafety", "build_safe_opener"),
    "platecli_user_agent": ("bambu_cli.netsafety", "platecli_user_agent"),
    "polite_open": ("bambu_cli.netsafety", "polite_open"),
    "user_agent_for_url": ("bambu_cli.netsafety", "user_agent_for_url"),
    "is_printables_url": ("bambu_cli.printables", "is_printables_url"),
    "resolve_printables_url": ("bambu_cli.printables", "resolve_printables_url"),
}

__all__ = [
    "DownloadResult",
    "MAX_DOWNLOAD_REDIRECT_HOPS",
    "SafeHTTPHandler",
    "SafeHTTPRedirectHandler",
    "SafeHTTPSHandler",
    "_ModelLinkParser",
    "_archive_member_exceeded_limit_message",
    "_archive_member_too_large_message",
    "_cmd_download",
    "_default_user_agent",
    "_dns_cache",
    "_download_filename_with_extension",
    "_download_partial_path",
    "_download_source_extension",
    "_download_target_filename",
    "_extract_zip_model",
    "_file_extension",
    "_filename_from_content_disposition",
    "_get_safe_connection",
    "_has_command_injection_chars",
    "_is_archive_download",
    "_is_html_content_type",
    "_is_http_url",
    "_is_print_ready_name",
    "_is_zip_content_type",
    "_known_unsupported_content_type",
    "_known_unsupported_download_extension",
    "_looks_like_url",
    "_max_download_mb_error",
    "_name_for_message",
    "_noncolliding_path",
    "_normalize_url_input",
    "_portable_basename",
    "_print_ready_error_message",
    "_reject_non_print_ready",
    "_reject_oversized_download",
    "_reject_unsupported_content_type",
    "_reject_unsupported_download_extension",
    "_remove_partial_file",
    "_resolve_html_model_link",
    "_response_header",
    "_response_url",
    "_safe_remote_name",
    "_sanitize_download_filename",
    "_select_zip_model_member",
    "_unsupported_download_message",
    "_validate_download_url_or_exit",
    "_validate_http_url_or_exit",
    "_validate_max_download_mb_or_exit",
    "build_safe_opener",
    "emit_file_catalog",
    "inspect_source_catalog",
    "is_printables_url",
    "list_zip_files",
    "platecli_user_agent",
    "polite_open",
    "resolve_printables_url",
    "user_agent_for_url",
]


def __getattr__(name: str) -> Any:
    target = _EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(importlib.import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
