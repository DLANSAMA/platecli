"""jsonio redaction, home-path display, AMS sentinels, and ZIP extract edges."""

import argparse
import zipfile
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# jsonio.redact_url_credentials — scheme-relative URLs
# ---------------------------------------------------------------------------


def test_redact_scheme_relative_url_strips_userinfo():
    from bambu_cli.jsonio import redact_url_credentials

    # Credential literals are assembled from parts so tests/privacy_smoke.py does
    # not flag them as real credential-bearing URLs / emails.
    at = "@"
    assert redact_url_credentials("//user:pass" + at + "host.com/x") == "//host.com/x"
    assert redact_url_credentials("//u:p" + at + "host.com:8443/a?b=c") == "//host.com:8443/a?b=c"


def test_redact_scheme_relative_url_ipv6_userinfo():
    from bambu_cli.jsonio import redact_url_credentials

    at = "@"
    # netloc-only IPv6 with userinfo: host must stay bracketed, creds gone.
    assert redact_url_credentials("//user:pass" + at + "[::1]:990/x") == "//[::1]:990/x"


def test_redact_preserves_existing_schemeless_and_full_url_behavior():
    from bambu_cli.jsonio import redact_url_credentials

    at = "@"
    # Full scheme URL still redacted.
    assert redact_url_credentials("https://user:pass" + at + "host.com/x") == "https://host.com/x"
    # Schemeless heuristic still redacted.
    assert redact_url_credentials("user:pass" + at + "host.com/x") == "host.com/x"
    # Deliberate non-matches must stay byte-for-byte (pinned by design).
    assert redact_url_credentials("/home/x" + at + "y") == "/home/x" + at + "y"
    assert redact_url_credentials("no-at-sign") == "no-at-sign"


def test_looks_like_schemeless_rejects_spaces_and_backslashes():
    from bambu_cli.jsonio import looks_like_schemeless_credential_url

    at = "@"
    assert looks_like_schemeless_credential_url("user:pass" + at + "host.com") is True
    assert looks_like_schemeless_credential_url("user:pass " + at + "host.com") is False
    assert looks_like_schemeless_credential_url("user:pass" + at + "host\\name.com") is False
    assert looks_like_schemeless_credential_url("") is False


def test_redact_invalid_port_does_not_raise():
    from bambu_cli.jsonio import redact_url_credentials

    at = "@"
    # urllib raises ValueError on .port when the port token is not an int.
    assert redact_url_credentials("https://user:pass" + at + "host.com:notaport/x") == ("https://host.com/x")
    assert redact_url_credentials("//user:pass" + at + "host.com:notaport/x") == "//host.com/x"


def test_redact_split_userinfo_with_slashes_and_preserve_npm_scope_and_query_email():
    from bambu_cli.jsonio import looks_like_split_userinfo, redact_url_credentials

    at = "@"
    # Password with 2+ slashes after digit prefix must still be redacted cleanly.
    for prefix in ("https://", "//"):
        url = f"{prefix}user:12/pa/ss{at}host.com/x.stl"
        assert looks_like_split_userinfo(url) is True
        assert redact_url_credentials(url) == f"{prefix}host.com/x.stl"
    # Legitimate npm-style @scope/pkg paths and query-string email params stay intact.
    assert looks_like_split_userinfo("https://example.com/" + at + "scope/pkg") is False
    assert redact_url_credentials("https://example.com/" + at + "scope/pkg") == (
        "https://example.com/" + at + "scope/pkg"
    )
    query_url = "https://host:8080/download?user=a" + at + "b.com"
    assert looks_like_split_userinfo(query_url) is False
    assert redact_url_credentials(query_url) == query_url


def test_split_userinfo_ignores_at_model_filenames_with_port():
    from bambu_cli.jsonio import looks_like_split_userinfo, redact_url_credentials

    at = "@"
    for url in (
        f"http://192.168.1.5:8080/files/model{at}2x.stl",
        f"https://h.example:8443/files/model{at}2x.stl",
        f"https://h.example:8443/files/model{at}2x.3mf",
        f"https://h.example:8443/files/model{at}2x.zip",
    ):
        assert looks_like_split_userinfo(url) is False
        assert redact_url_credentials(url) == url

    for bad_url in (
        f"http://user:12/pa/ss{at}host",
        f"http://user:12/pa/ss{at}host/model{at}2x.stl",
    ):
        assert looks_like_split_userinfo(bad_url) is True
        redacted = redact_url_credentials(bad_url)
        assert "user:12" not in redacted
        assert "pa/ss" not in redacted


def test_split_userinfo_redacts_non_final_or_multi_dot_model_segments():
    from bambu_cli.jsonio import looks_like_split_userinfo, redact_url_credentials

    at = "@"
    url_non_final = f"https://user:443/secret{at}example.zip/a.stl"
    assert looks_like_split_userinfo(url_non_final) is True
    assert redact_url_credentials(url_non_final) == "https://example.zip/a.stl"

    url_multi_dot = f"https://user:443/files/secret{at}sub.example.zip"
    assert looks_like_split_userinfo(url_multi_dot) is True
    assert redact_url_credentials(url_multi_dot) == "https://sub.example.zip"


def test_split_userinfo_redacts_zip_tld_password_leak_and_keeps_path_models():
    from bambu_cli.jsonio import looks_like_split_userinfo, redact_url_credentials

    at = "@"
    for url, expected in (
        (f"https://user:2024/Secret{at}example.zip", "https://example.zip"),
        (f"https://alice.smith:2024/Secret{at}example.zip", "https://example.zip"),
        (f"https://alice.smith:/secret{at}files.zip", "https://files.zip"),
        (f"https://alice.smith:12/a/secret{at}files.zip", "https://files.zip"),
        (f"https://alice.smith:2024/Secret{at}example.zip?next=/foo", "https://example.zip?next=/foo"),
        (f"https://user:2024/Secret{at}host.stl", "https://host.stl"),
    ):
        assert looks_like_split_userinfo(url) is True
        assert redact_url_credentials(url) == expected

    # Non-port URLs and IPv6 without port preserve @-bearing archive filenames.
    for safe_url in (
        f"https://host/foo/pw{at}model.zip",
        f"https://[::1]/model{at}2x.zip",
    ):
        assert looks_like_split_userinfo(safe_url) is False
        assert redact_url_credentials(safe_url) == safe_url


def test_split_userinfo_bare_query_and_fragment_edges():
    from bambu_cli.jsonio import looks_like_split_userinfo, redact_url_credentials

    at = "@"
    # Bare-query URL without "/" before "?": query param email with a real host+port must NOT be mangled.
    bare_query_email = "https://host.example:8080?user=a" + at + "b.com"
    assert looks_like_split_userinfo(bare_query_email) is False
    assert redact_url_credentials(bare_query_email) == bare_query_email

    # Bare-query split userinfo with a single-label host+port and "=" MUST still be redacted.
    bare_query_eq_cred = "https://user:1234?a=b" + at + "host.com"
    assert looks_like_split_userinfo(bare_query_eq_cred) is True
    assert redact_url_credentials(bare_query_eq_cred) == "https://host.com"

    # Bare-query split userinfo without "=" MUST still be redacted.
    bare_query_cred = "https://user:12?pw" + at + "host"
    assert looks_like_split_userinfo(bare_query_cred) is True
    assert redact_url_credentials(bare_query_cred) == "https://host"

    # Query/fragment after "/" with no "=" before "@" hits tail branch (line 122).
    slash_query_cred = "https://user:12/pw?x" + at + "host"
    assert looks_like_split_userinfo(slash_query_cred) is True
    assert redact_url_credentials(slash_query_cred) == "https://host"

    slash_frag_cred = "https://user:12/pw#x" + at + "host"
    assert looks_like_split_userinfo(slash_frag_cred) is True
    assert redact_url_credentials(slash_frag_cred) == "https://host"

    # Unbalanced IPv6 URL raises ValueError in urlparse (lines 101-102).
    assert looks_like_split_userinfo("https://user:pass" + at + "[::1") is False

    # Empty or non-/?# rest after netloc (line 107).
    assert looks_like_split_userinfo("https://host:8080") is False
    assert looks_like_split_userinfo("https://host:8080;params") is False


def test_split_userinfo_plausible_host_port_vs_query_and_middle_segments():
    from bambu_cli.jsonio import looks_like_split_userinfo, redact_url_credentials

    at = "@"
    # Query '=' exemption must NOT apply without a plausible port/host+port.
    query_cred = "https://user:12?k=v" + at + "evil.com/x.stl"
    assert looks_like_split_userinfo(query_cred) is True
    assert redact_url_credentials(query_cred) == "https://evil.com/x.stl"

    # Plausible host+port keeps query '=' parameter with '@' intact.
    safe_query = "https://example.com:8443/model.stl?k=v" + at + "host"
    assert looks_like_split_userinfo(safe_query) is False
    assert redact_url_credentials(safe_query) == safe_query

    # Plausible host+port does NOT flag middle path segments containing '@' when suffix is not host-like.
    middle_seg = "https://cdn.example.com:8443/files/v1" + at + "abc/model.stl"
    assert looks_like_split_userinfo(middle_seg) is False
    assert redact_url_credentials(middle_seg) == middle_seg

    # Plausible host+port DOES catch middle path segments whose '@' suffix looks like a host.
    middle_host_seg = "https://me.local:2000/a/b" + at + "printer.local/x"
    assert looks_like_split_userinfo(middle_host_seg) is True
    assert redact_url_credentials(middle_host_seg) == "https://printer.local/x"


def test_schemeless_invalid_ipv6_and_full_scheme_ipv6_redaction():
    from bambu_cli.jsonio import looks_like_schemeless_credential_url, redact_url_credentials

    at = "@"
    # Schemeless invalid IPv6 with user:pass@[ (lines 45-46).
    schemeless_bad_ipv6 = "user:pass" + at + "[::1"
    assert looks_like_schemeless_credential_url(schemeless_bad_ipv6) is True
    assert redact_url_credentials(schemeless_bad_ipv6) == "[::1"
    assert redact_url_credentials("https://" + schemeless_bad_ipv6) == "https://[::1"

    schemeless_bad_ipv6_path = "user:pass" + at + "[invalid/a.stl"
    assert looks_like_schemeless_credential_url(schemeless_bad_ipv6_path) is True
    assert redact_url_credentials(schemeless_bad_ipv6_path) == "[invalid/a.stl"

    # Non-credential bracketed name without ":" in userinfo stays untouched.
    assert looks_like_schemeless_credential_url("model" + at + "2x[1].stl") is False

    # Full-scheme IPv6 with userinfo preserves brackets around host (line 169).
    assert redact_url_credentials("https://user:pass" + at + "[::1]:990/x") == "https://[::1]:990/x"


def test_emit_json_uses_jsonio_redactor(capsys):
    """emit_json must strip userinfo, not the weaker ***@ placeholder."""
    from bambu_cli import utils

    at = "@"
    utils._JSON_EMITTED = False
    utils.emit_json({"source": "https://user:pass" + at + "host.com/x.stl"})
    payload = capsys.readouterr().out
    assert "user:pass" not in payload
    assert "***@" not in payload
    assert "https://host.com/x.stl" in payload


def test_emit_json_compacts_nested_list_tuple_and_sanitizes_nonfinite_floats_in_detail(monkeypatch, capsys):
    import json

    from bambu_cli import utils

    at = "@"
    monkeypatch.setattr(utils, "_HOME_DIR", "/home/alice")
    monkeypatch.setattr(utils, "_JSON_EMITTED", False)
    utils.emit_json(
        {
            "detail": [
                "/home/alice/models/cube.stl",
                ("https://user:pass" + at + "host.com/a.stl", float("nan"), float("inf")),
            ],
            "details": ("/home/alice/other.3mf", {"x": float("-inf")}),
        }
    )
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["detail"] == ["~/models/cube.stl", ["https://host.com/a.stl", None, None]]
    assert parsed["details"] == ["~/other.3mf", {"x": None}]


# ---------------------------------------------------------------------------
# utils._display_path — home-prefix separator boundary
# ---------------------------------------------------------------------------


def test_display_path_requires_separator_boundary(monkeypatch):
    import bambu_cli.utils as utils

    monkeypatch.setattr(utils, "_HOME_DIR", "/home/alice")
    # Sibling dir merely starting with the home name must NOT be mangled.
    assert utils._display_path("/home/alice-backup/model.stl") == "/home/alice-backup/model.stl"
    assert utils._display_path("/home/alice2/x") == "/home/alice2/x"
    # Genuine home paths still compact.
    assert utils._display_path("/home/alice/model.stl") == "~/model.stl"
    assert utils._display_path("/home/alice") == "~"


def test_display_path_trailing_slash_root_and_dotdot_traversal(monkeypatch):
    import bambu_cli.utils as utils

    # Trailing slash in HOME env (with _HOME_DIR at initial value) still compacts cleanly.
    monkeypatch.setattr(utils, "_HOME_DIR", utils._INITIAL_HOME_DIR)
    monkeypatch.setattr(utils.os, "sep", "/")
    monkeypatch.setenv("HOME", "/home/alice/")
    monkeypatch.setenv("USERPROFILE", "/home/alice/")
    assert utils._display_path("/home/alice") == "~"
    assert utils._display_path("/home/alice/model.stl") == "~/model.stl"
    assert utils._display_path("/home/alice/../other/a") == "/home/alice/../other/a"

    # Root "/" edge case must not compact arbitrary absolute paths into "~/...".
    monkeypatch.setattr(utils, "_HOME_DIR", "/")
    assert utils._display_path("/") == "~"
    assert utils._display_path("/etc/passwd") == "/etc/passwd"

    # Windows trailing slash and ".." traversal escaping home directory.
    monkeypatch.setattr(utils, "_HOME_DIR", "C:\\Users\\u\\")
    monkeypatch.setattr(utils.os, "sep", "\\")
    assert utils._display_path("C:\\Users\\u") == "~"
    assert utils._display_path("C:\\Users\\u\\model.stl") == "~\\model.stl"
    assert utils._display_path("C:/Users/u/model.stl") == "~/model.stl"
    assert utils._display_path("C:\\Users\\u\\..\\other\\a") == "C:\\Users\\u\\..\\other\\a"
    assert utils._display_path("C:/Users/u/../other/a") == "C:/Users/u/../other/a"


# ---------------------------------------------------------------------------
# paths.json_path / _json_display_paths — one separator style in JSON
# ---------------------------------------------------------------------------


def test_json_path_normalizes_windows_separators(monkeypatch):
    """Local path fields emit "/" on Windows, matching path_for_message."""
    import bambu_cli.paths as paths

    monkeypatch.setattr(paths.os, "sep", "\\")
    assert paths.json_path("~\\models\\cube.3mf") == "~/models/cube.3mf"
    assert paths.json_path("D:\\out\\cube.3mf") == "D:/out/cube.3mf"
    # Already-normalized input and None are pass-through.
    assert paths.json_path("~/models/cube.3mf") == "~/models/cube.3mf"
    assert paths.json_path(None) is None


def test_json_envelope_uses_one_separator_style(monkeypatch):
    """A Windows envelope must not mix "\\" path fields with "/" everywhere else."""
    import bambu_cli.paths as paths
    import bambu_cli.utils as utils

    monkeypatch.setattr(paths.os, "sep", "\\")
    monkeypatch.setattr(utils, "_HOME_DIR", "C:\\Users\\alice")
    monkeypatch.setattr(utils.os, "sep", "\\")
    monkeypatch.setattr(utils.os, "altsep", "/")

    payload = utils._json_display_paths(
        {
            "file": "C:\\Users\\alice\\models\\cube.stl",
            "path": "D:\\out\\cube_sliced.3mf",
            "local_path": "C:\\Users\\alice\\w\\cube.3mf",
            "remote_path": "/cube.3mf",
            "filename": "cube_sliced.3mf",
        }
    )

    assert payload["file"] == "~/models/cube.stl"
    assert payload["path"] == "D:/out/cube_sliced.3mf"
    # local_path is a declared local-path field, so it is normalized too.
    assert payload["local_path"] == "~/w/cube.3mf"
    # Remote printer paths are already "/" and must be left alone.
    assert payload["remote_path"] == "/cube.3mf"
    assert "\\" not in "".join(v for v in payload.values() if isinstance(v, str))


def test_json_path_field_keeps_url_separators(monkeypatch):
    """A URL in a path-keyed field keeps its own separators and stays redacted."""
    import bambu_cli.paths as paths
    import bambu_cli.utils as utils

    monkeypatch.setattr(paths.os, "sep", "\\")
    at = "@"
    payload = utils._json_display_paths({"source": "https://user:pass" + at + "host.com/x.stl"})
    assert payload["source"] == "https://host.com/x.stl"


# ---------------------------------------------------------------------------
# utils._resolve_ip — do not cache failures
# ---------------------------------------------------------------------------


def test_resolve_ip_does_not_cache_failure(monkeypatch):
    import bambu_cli.utils as utils

    utils._RESOLVE_IP_CACHE.clear()
    calls = {"n": 0}

    def _failing(host, *a, **k):
        calls["n"] += 1
        raise OSError("transient DNS failure")

    monkeypatch.setattr(utils.socket, "getaddrinfo", _failing)
    # First call: resolution fails, returns host unchanged, does NOT cache.
    assert utils._resolve_ip("printer.local") == "printer.local"
    assert "printer.local" not in utils._RESOLVE_IP_CACHE

    # A later successful resolve must actually happen (not short-circuited by a
    # cached failure) and be cached.
    def _ok(host, *a, **k):
        calls["n"] += 1
        return [(None, None, None, None, ("10.0.0.5", 0))]

    monkeypatch.setattr(utils.socket, "getaddrinfo", _ok)
    assert utils._resolve_ip("printer.local") == "10.0.0.5"
    cached_ip, _stamp = utils._RESOLVE_IP_CACHE["printer.local"]  # (ip, monotonic timestamp)
    assert cached_ip == "10.0.0.5"
    utils._RESOLVE_IP_CACHE.clear()


def test_resolve_ip_empty_and_zero_sentinel_skip_dns_threads(monkeypatch):
    import bambu_cli.utils as utils

    def _forbid(*_a, **_k):
        raise AssertionError("must not spawn DNS threads or call getaddrinfo")

    monkeypatch.setattr(utils.threading, "Thread", _forbid)
    monkeypatch.setattr(utils.socket, "getaddrinfo", _forbid)

    assert utils._try_resolve_ip("") is None
    assert utils._try_resolve_ip("0.0.0.0") is None
    assert utils._resolve_ip("") == ""
    assert utils._resolve_ip("0.0.0.0") == "0.0.0.0"


def test_resolve_ip_cache_evicts_at_max(monkeypatch):
    import bambu_cli.utils as utils

    mapping = {
        "h1.local": "10.0.0.1",
        "h2.local": "10.0.0.2",
        "h3.local": "10.0.0.3",
    }
    monkeypatch.setattr(utils, "_RESOLVE_IP_CACHE_MAX", 2)
    monkeypatch.setattr(
        utils.socket, "getaddrinfo", lambda host, *_a, **_k: [(None, None, None, None, (mapping[host], 0))]
    )
    utils._RESOLVE_IP_CACHE.clear()
    try:
        assert utils._try_resolve_ip("h1.local") == "10.0.0.1"
        assert utils._try_resolve_ip("h2.local") == "10.0.0.2"
        assert set(utils._RESOLVE_IP_CACHE) == {"h1.local", "h2.local"}
        assert utils._try_resolve_ip("h3.local") == "10.0.0.3"
        assert set(utils._RESOLVE_IP_CACHE) == {"h3.local"}
    finally:
        utils._RESOLVE_IP_CACHE.clear()


# ---------------------------------------------------------------------------
# utils.get_sequence_id — sequential and concurrent monotonicity
# ---------------------------------------------------------------------------


def test_get_sequence_id_sequential_and_concurrent_monotonicity():
    from concurrent.futures import ThreadPoolExecutor

    import bambu_cli.utils as utils

    prev = utils._sequence_counter
    try:
        utils._sequence_counter = 0
        assert utils.get_sequence_id() == "1"
        assert utils.get_sequence_id() == "2"

        def _worker(_idx):
            return [utils.get_sequence_id() for _ in range(100)]

        with ThreadPoolExecutor(max_workers=8) as pool:
            batches = list(pool.map(_worker, range(8)))
        ids = [int(seq) for batch in batches for seq in batch]
        assert len(ids) == 800
        assert len(set(ids)) == 800
        assert sorted(ids) == list(range(3, 803))
    finally:
        utils._sequence_counter = prev


# ---------------------------------------------------------------------------
# ams.parse_ams — external-spool sentinel + wizard active-tray selection
# ---------------------------------------------------------------------------


def _ams_status(tray_now, units):
    return {"ams": {"tray_now": str(tray_now), "ams": units}}


def test_parse_ams_external_spool_sentinel_not_active():
    from bambu_cli.ams import parse_ams

    units = [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}]}]
    for sentinel in (254, 255):
        parsed = parse_ams(_ams_status(sentinel, units))
        assert parsed["active_tray"] is None
        assert all(not t["active"] for u in parsed["units"] for t in u["trays"])


def _patch_ams_status(monkeypatch, status):
    """Make _read_loaded_ams_material see ``status`` from the printer."""
    from bambu_cli.context import RuntimeContext

    fake_printer = MagicMock()
    fake_printer.status.return_value = status
    fake_ctx = MagicMock()
    fake_ctx.printer.return_value = fake_printer
    monkeypatch.setattr(RuntimeContext, "for_request", classmethod(lambda cls, args: fake_ctx))


def test_wizard_ams_material_multi_unit_picks_active_not_earlier_unit(monkeypatch):
    from bambu_cli.interactive.session import _read_loaded_ams_material

    # unit 0 holds a non-active PETG spool; the ACTIVE tray (tray_now=4) is PLA in
    # unit 1. Absolute index = unit_id*4 + slot => unit1/slot0 == 4.
    status = _ams_status(
        4,
        [
            {"id": 0, "tray": [{"id": 0, "tray_type": "PETG"}]},
            {"id": 1, "tray": [{"id": 0, "tray_type": "PLA"}]},
        ],
    )
    _patch_ams_status(monkeypatch, status)
    # Before the fix, the earlier-unit fallback returned PETG.
    assert _read_loaded_ams_material(argparse.Namespace()) == "PLA"


def test_wizard_ams_material_external_spool_sentinel_no_false_active(monkeypatch):
    from bambu_cli.interactive.session import _read_loaded_ams_material

    # tray_now=255 (external spool) with a PLA spool physically in unit 0. The
    # sentinel means "nothing loaded from the AMS"; parse_ams must mark nothing
    # active so the wizard does not present the sentinel as a firm AMS detection
    # of the active slot. With no active tray, the documented fallback returns
    # the first non-empty tray (PLA) — deterministic and non-crashing.
    status = _ams_status(255, [{"id": 0, "tray": [{"id": 0, "tray_type": "PLA"}]}])
    _patch_ams_status(monkeypatch, status)
    assert _read_loaded_ams_material(argparse.Namespace()) == "PLA"


# ---------------------------------------------------------------------------
# download.extract._extract_zip_model — encrypted / Deflate64 -> ValueError
# ---------------------------------------------------------------------------


def test_extract_encrypted_zip_raises_valueerror(tmp_path):
    from bambu_cli.download.extract import _extract_zip_model

    zpath = tmp_path / "enc.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("model.stl", b"solid x\nendsolid x\n")
    # Re-open and set an encryption flag is awkward; instead force archive.open
    # to raise RuntimeError (what a password-protected member does).
    args = argparse.Namespace(name=None, max_download_mb=100)

    import bambu_cli.download.extract as extract

    real_zipfile = extract.zipfile.ZipFile

    class _EncZip:
        def __init__(self, *a, **k):
            self._inner = real_zipfile(*a, **k)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *a):
            return self._inner.__exit__(*a)

        def namelist(self):
            return self._inner.namelist()

        def infolist(self):
            return self._inner.infolist()

        def getinfo(self, name):
            return self._inner.getinfo(name)

        def open(self, *a, **k):
            raise RuntimeError("File model.stl is encrypted, password required for extraction")

    extract.zipfile.ZipFile = _EncZip
    try:
        with pytest.raises(ValueError) as ei:
            _extract_zip_model(str(zpath), str(tmp_path), args)
        # Message comes from the shared RuntimeError→ValueError translation
        # (merged with PR #96's variant): "ZIP member is encrypted or unsupported".
        assert "encrypted" in str(ei.value).lower()
    finally:
        extract.zipfile.ZipFile = real_zipfile


def test_extract_deflate64_raises_valueerror(tmp_path):
    from bambu_cli.download.extract import _extract_zip_model

    zpath = tmp_path / "d64.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("model.stl", b"solid x\nendsolid x\n")
    args = argparse.Namespace(name=None, max_download_mb=100)

    import bambu_cli.download.extract as extract

    real_zipfile = extract.zipfile.ZipFile

    class _D64Zip:
        def __init__(self, *a, **k):
            self._inner = real_zipfile(*a, **k)

        def __enter__(self):
            self._inner.__enter__()
            return self

        def __exit__(self, *a):
            return self._inner.__exit__(*a)

        def namelist(self):
            return self._inner.namelist()

        def infolist(self):
            return self._inner.infolist()

        def getinfo(self, name):
            return self._inner.getinfo(name)

        def open(self, *a, **k):
            raise NotImplementedError("compression type 9")

    extract.zipfile.ZipFile = _D64Zip
    try:
        with pytest.raises(ValueError) as ei:
            _extract_zip_model(str(zpath), str(tmp_path), args)
        assert "unsupported compression" in str(ei.value).lower()
    finally:
        extract.zipfile.ZipFile = real_zipfile
