"""Unit tests for the shared TLS pin verifier (roadmap B.5).

``bambu_cli.tlspin.verify_cert_fingerprint`` is the single source of truth that
MQTT, FTPS, and the direct camera grab all call. These tests exercise it
directly; the per-transport suites (``test_tls_pinning.py``, ``test_camera_capture``)
prove each call site still fails closed through its own path.
"""

from __future__ import annotations

import hashlib
import ssl

import pytest

from bambu_cli.errors import TLSError
from bambu_cli.tlspin import (
    classify_tls_error,
    fingerprint_config_problem,
    normalize_fingerprint,
    verify_cert_fingerprint,
)

pytestmark = pytest.mark.security

_DER = b"\x30\x82fake-der-bytes-for-pin-tests"
_FP = hashlib.sha256(_DER).hexdigest()  # 64 lowercase hex chars


class _DomainError(Exception):
    """Stand-in for a BambuError subclass passed as exc_factory."""


# --- match ---


def test_match_returns_normalized_actual():
    assert verify_cert_fingerprint(_DER, _FP) == _FP


def test_match_uppercase_pin():
    assert verify_cert_fingerprint(_DER, _FP.upper()) == _FP


def test_match_colon_separated_pin():
    colonized = ":".join(_FP[i : i + 2] for i in range(0, len(_FP), 2))
    assert verify_cert_fingerprint(_DER, colonized) == _FP


def test_match_space_separated_pin():
    spaced = " ".join(_FP[i : i + 2] for i in range(0, len(_FP), 2))
    assert verify_cert_fingerprint(_DER, spaced) == _FP


def test_match_mixed_case_and_colons():
    mixed = ":".join(_FP[i : i + 2] for i in range(0, len(_FP), 2)).upper()
    assert verify_cert_fingerprint(_DER, mixed) == _FP


# --- mismatch (fail closed) ---


def test_mismatch_raises_sslerror_by_default():
    with pytest.raises(ssl.SSLError, match="fingerprint mismatch"):
        verify_cert_fingerprint(_DER, "ab" * 32)


def test_mismatch_uses_exc_factory():
    with pytest.raises(_DomainError, match="fingerprint mismatch"):
        verify_cert_fingerprint(_DER, "ab" * 32, exc_factory=_DomainError)


def test_almost_right_pin_still_fails():
    # Flip the last hex digit: must not verify.
    near = _FP[:-1] + ("0" if _FP[-1] != "0" else "1")
    with pytest.raises(ssl.SSLError):
        verify_cert_fingerprint(_DER, near)


# --- missing pin (fail closed) ---


@pytest.mark.parametrize("pin", [None, "", ":", "   "])
def test_no_pin_configured_fails_closed(pin):
    with pytest.raises(ssl.SSLError, match="No certificate fingerprint pinned"):
        verify_cert_fingerprint(_DER, pin)


def test_no_pin_uses_exc_factory():
    with pytest.raises(_DomainError):
        verify_cert_fingerprint(_DER, None, exc_factory=_DomainError)


# --- malformed pin (fail closed, must NOT raise TypeError/ValueError) ---


@pytest.mark.parametrize(
    "bad_pin",
    [
        "а" + "b" * 63,  # leading Cyrillic 'а' homoglyph (non-ASCII)
        "ab" * 31 + "a ",  # trailing non-breaking space survives normalize
        "xy" * 32,  # 64 chars but not hex
        "ab" * 31,  # too short (62 chars)
        "ab" * 33,  # too long (66 chars)
        _FP + "cd",  # valid prefix, extra chars
    ],
)
def test_malformed_pin_fails_closed_not_typeerror(bad_pin):
    with pytest.raises(ssl.SSLError, match="[Mm]alformed"):
        verify_cert_fingerprint(_DER, bad_pin)


def test_malformed_pin_uses_exc_factory():
    with pytest.raises(_DomainError, match="[Mm]alformed"):
        verify_cert_fingerprint(_DER, "а" + "b" * 63, exc_factory=_DomainError)


def test_non_ascii_pin_does_not_raise_typeerror():
    """A non-ASCII pin must never reach hmac.compare_digest (which raises
    TypeError on a non-ASCII str) — it must fail closed with exc_factory first."""
    with pytest.raises(ssl.SSLError):
        verify_cert_fingerprint(_DER, "аб" * 32)  # Cyrillic 'аб' x32


# --- unobtainable peer cert (fail closed) ---


@pytest.mark.parametrize("der", [None, b""])
def test_no_peer_cert_fails_closed(der):
    with pytest.raises(ssl.SSLError, match="No peer certificate"):
        verify_cert_fingerprint(der, _FP)


def test_no_peer_cert_uses_exc_factory():
    with pytest.raises(_DomainError, match="No peer certificate"):
        verify_cert_fingerprint(None, _FP, exc_factory=_DomainError)


# --- normalize helper ---


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("", None),
        ("AABB", "aabb"),
        ("aa:bb:cc", "aabbcc"),
        ("AA BB CC", "aabbcc"),
        ("Aa:Bb Cc", "aabbcc"),
    ],
)
def test_normalize_fingerprint(raw, expected):
    assert normalize_fingerprint(raw) == expected


def test_config_and_context_delegate_to_tlspin():
    from bambu_cli.config import _expected_fingerprint
    from bambu_cli.context import _normalize_fingerprint
    from tests.bambu_test_base import config_ctx

    raw = "AA:BB:CC:DD"
    assert _normalize_fingerprint(raw) == normalize_fingerprint(raw)
    with config_ctx({"cert_fingerprint": raw}):
        assert _expected_fingerprint() == normalize_fingerprint(raw)


def test_classify_tls_error_passes_through_existing_tlserror():
    existing = TLSError("already classified", transport="mqtt", reason="pin_mismatch")
    assert classify_tls_error(existing, transport="ftps") is existing


@pytest.mark.parametrize(
    ("message", "expected_reason"),
    [
        ("Certificate fingerprint mismatch: expected aa, got bb", "pin_mismatch"),
        ("Malformed certificate fingerprint pin (expected 64 hex chars)", "malformed_pin"),
        ("No certificate fingerprint pinned to verify against", "missing_pin"),
        ("No peer certificate to verify fingerprint against", "missing_peer_cert"),
    ],
)
def test_classify_tls_error_legacy_sslerror_string_fallbacks(message, expected_reason):
    err = classify_tls_error(ssl.SSLError(message), transport="mqtt", during_connect=False)
    assert isinstance(err, TLSError)
    assert err.detail["reason"] == expected_reason
    assert err.detail["transport"] == "mqtt"
    assert err.next_command == ["doctor"]


@pytest.mark.parametrize(
    ("value", "expected_substr"),
    [
        (None, None),
        (_FP, None),
        (":".join(_FP[i : i + 2] for i in range(0, len(_FP), 2)).upper(), None),
        (123, "must be a string"),
        ("", "blank"),
        (":  :", "blank"),
        ("ab" * 31, "not a 64-hex-character SHA-256"),
        ("zz" * 32, "not a 64-hex-character SHA-256"),
    ],
)
def test_fingerprint_config_problem_cases(value, expected_substr):
    problem = fingerprint_config_problem(value)
    if expected_substr is None:
        assert problem is None
    else:
        assert problem is not None
        assert expected_substr in problem
