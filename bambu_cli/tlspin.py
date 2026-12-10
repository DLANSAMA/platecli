"""Single source of truth for TLS certificate-fingerprint pin verification.

MQTT, FTPS (control + data channels), and the direct camera grab all pin the
printer's self-signed certificate by its SHA-256 fingerprint. Rolling three
hand-written copies of security-critical compare logic is where a fail-open bug
hides, so every call site funnels through :func:`verify_cert_fingerprint` here.

Design guarantees (all fail *closed* — a failure never verifies as OK):

* No pin configured where a pin is required, a mismatched pin, or an
  unobtainable peer cert all raise; none of them return normally.
* The compare is constant-time (``hmac.compare_digest``) on normalized hex.
* Inputs are normalized by :func:`normalize_fingerprint`: lowercased with ``:``
  and ASCII spaces stripped. Accepted pin formats therefore include
  ``AA:BB:CC...`` (colon-separated, any case), ``aa bb cc ...`` (space-separated),
  and the bare 64-hex-char digest.

Domain callers that need a ``BambuError`` pass an ``exc_factory`` so the raised
type matches their own error contract (the camera path relies on a distinct
exception to steer its fallback policy); the default raised type is
``ssl.SSLError``, matching the historical MQTT/FTPS behaviour.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import ssl
from collections.abc import Callable

from bambu_cli.errors import ConfigError, TLSError

# A normalized SHA-256 fingerprint: exactly 64 lowercase hex chars, no separators.
_HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")


class PinVerificationError(ssl.SSLError):
    """Deterministic certificate-pin verification failure (subclass of ``ssl.SSLError``)."""

    def __init__(self, message: str, *, reason: str = "pin_mismatch") -> None:
        super().__init__(message)
        self.tls_reason = reason


def _pin_error_message(transport: str, reason: str, cause: str) -> str:
    label = transport.upper()
    if reason == "pin_mismatch":
        return (
            f"{label} TLS certificate fingerprint mismatch: {cause}. "
            "The printer's certificate may have rotated; run `plate doctor` to inspect and update cert_fingerprint."
        )
    if reason == "missing_pin":
        return f"{label} TLS error: {cause}. Run `plate doctor` to inspect and pin cert_fingerprint."
    if reason == "malformed_pin":
        return f"{label} TLS error: {cause}. Run `plate doctor` to inspect and fix cert_fingerprint."
    return f"{label} TLS error: {cause}. Run `plate doctor` to inspect printer TLS settings."


def classify_tls_error(
    exc: BaseException,
    *,
    transport: str,
    during_connect: bool = True,
) -> TLSError | None:
    """Return a structured non-retryable ``TLSError`` for deterministic TLS failures, else ``None``.

    Deterministic failures include certificate pin mismatches, missing or
    malformed pins, missing peer certificates, ``ssl.SSLCertVerificationError``,
    and TLS handshake errors during connection setup. Transient mid-transfer
    EOF / close-notify / timeout errors return ``None`` so callers keep retry
    and remote-size recovery active.
    """
    if isinstance(exc, TLSError):
        return exc

    cause = str(exc).strip() or type(exc).__name__

    if isinstance(exc, PinVerificationError):
        reason = getattr(exc, "tls_reason", "pin_mismatch")
        return TLSError(
            _pin_error_message(transport, reason, cause),
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )

    if isinstance(exc, ssl.SSLCertVerificationError):
        reason = "cert_verify_failed"
        return TLSError(
            f"{transport.upper()} TLS certificate verification failed: {cause}. "
            "Bambu printers use self-signed certificates; run `plate doctor` to inspect and pin cert_fingerprint.",
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )

    if not isinstance(exc, ssl.SSLError):
        return None

    lower = cause.lower()
    if "fingerprint mismatch" in lower:
        reason = "pin_mismatch"
        return TLSError(
            _pin_error_message(transport, reason, cause),
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )
    if "malformed certificate fingerprint" in lower:
        reason = "malformed_pin"
        return TLSError(
            _pin_error_message(transport, reason, cause),
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )
    if "no certificate fingerprint pinned" in lower:
        reason = "missing_pin"
        return TLSError(
            _pin_error_message(transport, reason, cause),
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )
    if "no peer certificate" in lower:
        reason = "missing_peer_cert"
        return TLSError(
            _pin_error_message(transport, reason, cause),
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )

    if isinstance(exc, (ssl.SSLEOFError, ssl.SSLWantReadError, ssl.SSLWantWriteError)):
        return None
    if any(token in lower for token in ("eof", "close-notify", "close_notify", "timed out", "timeout")):
        return None

    if during_connect:
        reason = "handshake_failed"
        return TLSError(
            f"{transport.upper()} TLS handshake failed: {cause}. Run `plate doctor` to inspect printer TLS settings.",
            transport=transport,
            reason=reason,
            detail={"transport": transport, "reason": reason, "cause": cause},
            next_command=["doctor"],
        )

    return None


def normalize_fingerprint(fp: str | None) -> str | None:
    """Normalize a SHA-256 fingerprint to lowercase, separator-free hex.

    Strips ``:`` and ASCII spaces and lowercases, so ``AA:BB``, ``aa bb`` and
    ``aabb`` compare equal. Returns ``None`` for ``None``/empty input. A
    non-string (a hand-edited ``"cert_fingerprint": 5``) is a config error, not
    an ``AttributeError`` traceback.
    """
    if fp is None:
        return None
    if not isinstance(fp, str):
        raise ConfigError(f"config 'cert_fingerprint' must be a string, not {type(fp).__name__}")
    if not fp:
        return None
    return fp.lower().replace(":", "").replace(" ", "")


def fingerprint_config_problem(value: object) -> str | None:
    """Why a configured ``cert_fingerprint`` cannot work as a pin, or None.

    ``None`` (key absent/null) is "no pin" and fine; a present value that is blank,
    not a string, or not 64 hex chars would otherwise silently mean "no pin" or
    fail only at connect time.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return f"'cert_fingerprint' must be a string, not {type(value).__name__}"
    normalized = normalize_fingerprint(value)
    if not normalized:
        return "'cert_fingerprint' is blank, which means no pin; remove it or set the printer's SHA-256"
    if not _HEX64_RE.match(normalized):
        return "'cert_fingerprint' is not a 64-hex-character SHA-256"
    return None


def fingerprint_sha256(der_cert: bytes | None) -> str | None:
    """Hex SHA-256 of a DER-encoded certificate, or None if no cert."""
    if not der_cert:
        return None
    return hashlib.sha256(der_cert).hexdigest()


def verify_cert_fingerprint(
    peer_der: bytes | None,
    expected_fingerprint: str | None,
    *,
    exc_factory: Callable[[str], BaseException] = ssl.SSLError,
) -> str:
    """Verify a peer certificate's SHA-256 against a pinned fingerprint.

    Fails closed: raises (never returns) when no pin is configured, when the pin
    is malformed (not 64 hex chars after normalization), when the peer
    certificate is unavailable, or when the fingerprints differ. On a match
    returns the normalized actual fingerprint (useful for callers that also want
    the value, e.g. to export the verified cert as PEM).

    Args:
        peer_der: The peer certificate in DER form (``getpeercert(binary_form=True)``).
            ``None``/empty means no cert was presented — a fail-closed error.
        expected_fingerprint: The pinned SHA-256 in any accepted format (see module
            docstring). ``None``/empty means no pin is configured — a fail-closed
            error, because this function is only called on paths where a pin is
            required.
        exc_factory: Builds the exception raised on any failure. Defaults to
            ``ssl.SSLError``; domain callers pass a ``BambuError`` subclass.

    Raises:
        Whatever ``exc_factory`` produces, on a missing pin, a malformed pin, a
        missing peer cert, or a mismatch. Never a raw ``TypeError``/``ValueError``
        that would slip past a caller's transport-specific error handling.
    """

    def _fail(message: str, reason: str) -> BaseException:
        if exc_factory is ssl.SSLError:
            return PinVerificationError(message, reason=reason)
        return exc_factory(message)

    expected = normalize_fingerprint(expected_fingerprint)
    if not expected:
        raise _fail("No certificate fingerprint pinned to verify against", "missing_pin")
    # Validate the pin is exactly 64 lowercase hex chars *before* comparing.
    # normalize_fingerprint only strips ':' and ASCII spaces, so a stray
    # non-ASCII char (a copy-pasted NBSP, a Cyrillic homoglyph, ...) or a
    # wrong-length value would otherwise survive. hmac.compare_digest raises
    # TypeError on a non-ASCII str, and that TypeError is *not* the caller's
    # error type — in the camera path it would escape into the broad
    # except-Exception fallback and silently downgrade to the unpinned Docker
    # streamer. Fail closed here with the caller's own exception instead.
    if not _HEX64_RE.match(expected):
        raise _fail("Malformed certificate fingerprint pin (expected 64 hex chars for a SHA-256)", "malformed_pin")
    if not peer_der:
        raise _fail("No peer certificate to verify fingerprint against", "missing_peer_cert")
    # ``actual`` comes from hexdigest(): always 64 lowercase ASCII hex chars,
    # so it needs no validation before the constant-time compare.
    actual = hashlib.sha256(peer_der).hexdigest()
    if not hmac.compare_digest(actual, expected):
        raise _fail(f"Certificate fingerprint mismatch: expected {expected}, got {actual}", "pin_mismatch")
    return actual
