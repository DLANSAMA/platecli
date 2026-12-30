"""Turn urllib failures into one plain report: exit code, message, extra fields.

The download command, the ``--list-files`` path and the job runner all meet the
same HTTP and network errors. They share this module so a refusal, a blocked
address or a dead connection reads the same everywhere.
"""

from __future__ import annotations

import http.client
import ssl
import urllib.error
from dataclasses import dataclass, field
from typing import Any

from bambu_cli.constants import EXIT_COMMAND_ERROR, EXIT_NETWORK_ERROR
from bambu_cli.netsafety import BlockedAddressError
from bambu_cli.textsafe import display_safe

# Everything the network can raise. The last three are OSErrors, so catch these
# before a plain OSError, which means the local disk.
NETWORK_ERRORS = (
    urllib.error.URLError,
    http.client.HTTPException,
    TimeoutError,
    ConnectionError,
    ssl.SSLError,
)

# The site said no. platecli accepts that answer: no retry, no second route.
REFUSAL_STATUS_CODES = frozenset({401, 403, 429})


@dataclass(frozen=True)
class Failure:
    """What went wrong with a request, ready to hand to ``emit_json_error``."""

    exit_code: int
    failed_step: str
    message: str
    extra: dict[str, Any] = field(default_factory=dict)
    hint: str | None = None


def _retry_after(exc: urllib.error.HTTPError) -> str | None:
    headers = getattr(exc, "headers", None)
    raw = headers.get("Retry-After") if headers else None
    if not isinstance(raw, str) or not raw.strip():
        return None
    return display_safe(raw.strip())[:64]


def http_failure(exc: urllib.error.HTTPError) -> Failure:
    """Report an HTTP error status. Closes the error response."""
    code = exc.code
    retry_after = _retry_after(exc) if code == 429 else None
    reason = display_safe(exc.reason)
    try:
        exc.close()
    except Exception:
        pass
    if code in REFUSAL_STATUS_CODES:
        if code == 429:
            message = "The site refused the download: too many requests (HTTP 429). platecli does not retry. "
            if retry_after:
                message += f"The site asks you to wait: Retry-After {retry_after}. "
        else:
            message = (
                f"The site refused the download (HTTP {code}). platecli does not retry or look for another way in. "
            )
        message += "Open the page in your browser, download the file there, and give platecli the downloaded file."
        detail: dict[str, Any] = {"cause": "site_refused", "http_status": code}
        if retry_after:
            detail["retry_after"] = retry_after
        return Failure(
            EXIT_NETWORK_ERROR,
            "download",
            message,
            {"http_status": code, "detail": detail},
        )
    hint = "The requested file does not exist. Check that the URL is correct." if code == 404 else None
    return Failure(
        EXIT_NETWORK_ERROR,
        "download",
        f"Download failed: HTTP Error {code} ({reason})",
        {"http_status": code},
        hint,
    )


def network_failure(exc: OSError | http.client.HTTPException, *, allow_private_ips: bool) -> Failure:
    """Report a connection-level failure, or the guard's refusal of a private address."""
    # urllib wraps a connect-time error in a second URLError, so the guard's
    # refusal arrives either bare or as ``.reason``.
    blocked = exc if isinstance(exc, BlockedAddressError) else getattr(exc, "reason", None)
    if isinstance(blocked, BlockedAddressError):
        message = (
            f"Refusing to download from {blocked.host}: it resolves only to private or local addresses "
            f"({', '.join(blocked.addresses)})."
        )
        # Multicast stays refused even with the override, so only suggest it
        # when it would actually help.
        if not allow_private_ips:
            message += " Pass --allow-private-ips to allow a LAN download."
        return Failure(EXIT_COMMAND_ERROR, "validate", message, {"blocked_addresses": blocked.addresses})
    return Failure(
        EXIT_NETWORK_ERROR,
        "download",
        f"Network error during download: {exc}",
        {},
        "Please check your internet connection or verify the domain name resolves correctly.",
    )
