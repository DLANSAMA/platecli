"""Behavior tests salvaged from former coverage-padding modules.

These assert observable outcomes for netsafety handlers and preflight edge cases.
"""

from __future__ import annotations

import email.message
import ipaddress
import socket
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from bambu_cli import netsafety
from bambu_cli.errors import BambuError
from bambu_cli.logging_utils import reset_logger, set_logger
from bambu_cli.netsafety import (
    MAX_DOWNLOAD_REDIRECT_HOPS,
    BlockedAddressError,
    SafeHTTPHandler,
    SafeHTTPRedirectHandler,
    SafeHTTPSHandler,
    _get_safe_connection,
    _is_safe_ip,
    build_safe_opener,
    polite_open,
)
from bambu_cli.setup_cmd import preflight as preflight_mod
from tests.bambu_test_base import settings_ctx


@pytest.fixture(autouse=True)
def _clear_dns_cache():
    netsafety._dns_cache.clear()
    yield
    netsafety._dns_cache.clear()


def test_redirect_hop_success_tracks_count():
    handler = SafeHTTPRedirectHandler()
    req = urllib.request.Request("https://example.com/start")
    fp = MagicMock()
    headers = {"Location": "https://example.com/next"}
    new_req = urllib.request.Request("https://example.com/next")
    with patch.object(
        urllib.request.HTTPRedirectHandler,
        "redirect_request",
        return_value=new_req,
    ) as super_redirect:
        out = handler.redirect_request(req, fp, 302, "Found", headers, "https://example.com/next")
    super_redirect.assert_called_once_with(req, fp, 302, "Found", headers, "https://example.com/next")
    assert out is new_req
    assert out._bambu_redirect_hops == 1


def test_redirect_hop_none_from_parent():
    handler = SafeHTTPRedirectHandler()
    req = urllib.request.Request("https://example.com/start")
    with patch.object(
        urllib.request.HTTPRedirectHandler,
        "redirect_request",
        return_value=None,
    ):
        assert handler.redirect_request(req, None, 302, "Found", {}, "https://example.com/next") is None


def test_safe_http_handler_open_delegates():
    handler = SafeHTTPHandler()
    req = urllib.request.Request("http://example.com/")
    with patch.object(handler, "do_open", return_value="resp") as do_open:
        assert handler.http_open(req) == "resp"
    do_open.assert_called_once_with(netsafety.SafeHTTPConnection, req)


def test_safe_https_handler_open_with_context_attrs():
    handler = SafeHTTPSHandler()
    handler._context = object()
    handler._check_hostname = False
    req = urllib.request.Request("https://example.com/")
    with patch.object(handler, "do_open", return_value="resp") as do_open:
        assert handler.https_open(req) == "resp"
    do_open.assert_called_once_with(
        netsafety.SafeHTTPSConnection,
        req,
        context=handler._context,
        check_hostname=False,
    )


def test_require_mqtt_import_error_aborts():
    from bambu_cli.protocols import mqtt_tls

    prev = mqtt_tls.mqtt
    try:
        mqtt_tls.mqtt = None
        with patch.dict("sys.modules", {"paho": None, "paho.mqtt": None, "paho.mqtt.client": None}):
            import builtins

            real_import = builtins.__import__

            def _boom(name, *a, **k):
                if name.startswith("paho"):
                    raise ImportError("no paho")
                return real_import(name, *a, **k)

            with patch("builtins.__import__", side_effect=_boom), pytest.raises(BambuError) as ei:
                mqtt_tls._require_mqtt()
            assert ei.value.exit_code != 0
    finally:
        mqtt_tls.mqtt = prev


def test_preflight_permission_win32_skips(monkeypatch):
    monkeypatch.setattr(preflight_mod.sys, "platform", "win32")
    assert preflight_mod._file_permission_check("/tmp/x", "access_code") is None


def test_preflight_module_available_exception(monkeypatch):
    def boom(_name):
        raise ValueError("bad")

    monkeypatch.setattr(preflight_mod.importlib.util, "find_spec", boom)
    assert preflight_mod._module_available("nonexistent_module_xyz") is False


# --- _is_safe_ip boundary matrix --------------------------------------------


@pytest.mark.parametrize(
    "ip_str",
    [
        "127.0.0.1",
        "127.255.255.254",
        "10.0.0.1",
        "172.16.0.1",
        "172.31.255.254",
        "192.168.1.1",
        "169.254.169.254",
        "100.64.0.1",  # CGNAT RFC 6598
        "100.127.255.254",
        "0.0.0.0",
        "240.0.0.1",
        "255.255.255.255",
        "::1",
        "::",
        "fe80::1",
        "fec0::1",
        "fe00::1",
        "200::1",
        "100::1",
        "64:ff9b:1::1",
        "fc00::1",
        "fd12:3456:789a::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "::ffff:169.254.169.254",
        "::127.0.0.1",
        "::10.0.0.1",
        "64:ff9b::127.0.0.1",
        "64:ff9b::10.0.0.1",
        "2002:7f00:1::",
        "2002:0a00:0001::",
        "2002:c0a8:0101::",
        "2002:5db8:d822::",  # 6to4 is deprecated/non-global in Python 3.12+
    ],
)
def test_is_safe_ip_blocks_non_public_by_default_and_allows_when_opted_in(ip_str):
    ip_obj = ipaddress.ip_address(ip_str)
    assert _is_safe_ip(ip_obj, allow_private=False) is False
    assert _is_safe_ip(ip_obj, allow_private=True) is True


@pytest.mark.parametrize(
    "ip_str",
    [
        "224.0.0.1",
        "239.255.255.250",
        "ff02::1",
        "ff0e::1",
        "::ffff:224.0.0.1",
    ],
)
def test_is_safe_ip_unconditionally_blocks_multicast(ip_str):
    ip_obj = ipaddress.ip_address(ip_str)
    assert _is_safe_ip(ip_obj, allow_private=False) is False
    assert _is_safe_ip(ip_obj, allow_private=True) is False


@pytest.mark.parametrize(
    "ip_str",
    [
        "93.184.216.34",
        "8.8.8.8",
        "2606:2800:220:1::248",
        "::ffff:93.184.216.34",
        "::93.184.216.34",
        "64:ff9b::93.184.216.34",
    ],
)
def test_is_safe_ip_allows_public_and_unwrapped_public_addresses(ip_str):
    ip_obj = ipaddress.ip_address(ip_str)
    assert _is_safe_ip(ip_obj, allow_private=False) is True
    assert _is_safe_ip(ip_obj, allow_private=True) is True


# --- _get_safe_connection ---------------------------------------------------


def _addrinfo_list(*ips, port=443):
    out = []
    for ip in ips:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
        out.append((family, socket.SOCK_STREAM, 6, "", (ip, port)))
    return out


def test_get_safe_connection_skips_private_ip_and_connects_to_public_with_timeout():
    sentinel = object()
    addrs = _addrinfo_list("127.0.0.1", "10.0.0.1", "93.184.216.34", port=8443)
    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=addrs) as ga,
        patch.object(netsafety.socket, "create_connection", return_value=sentinel) as conn,
    ):
        sock = _get_safe_connection("mixed.example.com", "8443", 12.5, ("0.0.0.0", 0))
    assert sock is sentinel
    ga.assert_called_once_with("mixed.example.com", "8443", 0, socket.SOCK_STREAM)
    conn.assert_called_once_with(("93.184.216.34", 8443), 12.5, ("0.0.0.0", 0))


def test_get_safe_connection_mixed_private_and_unreachable_public_raises_urlerror_not_blocked():
    addrs = _addrinfo_list("127.0.0.1", "93.184.216.34")
    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=addrs),
        patch.object(netsafety.socket, "create_connection", side_effect=OSError("timed out")),
        pytest.raises(urllib.error.URLError) as excinfo,
    ):
        _get_safe_connection("mixed-fail.example.com", 443, 5, None)
    assert not isinstance(excinfo.value, BlockedAddressError)


def test_get_safe_connection_only_private_ips_raises_blocked_address_error():
    addrs = _addrinfo_list("127.0.0.1", "10.0.0.1", "127.0.0.1")
    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=addrs),
        patch.object(netsafety.socket, "create_connection") as conn,
        pytest.raises(BlockedAddressError) as excinfo,
    ):
        _get_safe_connection("private.example.com", 443, 5, None)
    conn.assert_not_called()
    assert excinfo.value.host == "private.example.com"
    assert excinfo.value.addresses == ["127.0.0.1", "10.0.0.1"]


def test_get_safe_connection_logs_warning_when_refusing_non_public_ip():
    warnings = []

    class _Recorder:
        def warning(self, text):
            warnings.append(text)

    addrs = _addrinfo_list("10.0.0.1", "100.64.0.1", "fe00::1")
    set_logger(_Recorder())
    try:
        with (
            patch.object(netsafety.socket, "getaddrinfo", return_value=addrs),
            patch.object(netsafety.socket, "create_connection") as conn,
            pytest.raises(BlockedAddressError),
        ):
            _get_safe_connection("internal.example.com", 443, 5, None)
    finally:
        reset_logger()

    conn.assert_not_called()
    assert len(warnings) == 3
    assert all(isinstance(w, str) and "internal.example.com" in w for w in warnings)
    assert any("10.0.0.1" in w for w in warnings)
    assert any("100.64.0.1" in w for w in warnings)
    assert any("fe00::1" in w for w in warnings)


def test_get_safe_connection_empty_getaddrinfo_raises_and_invalidates_cache():
    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=[]) as ga,
        patch.object(netsafety.socket, "create_connection") as conn,
    ):
        with pytest.raises(urllib.error.URLError) as excinfo:
            _get_safe_connection("empty.example.com", None, 5, None)
        assert not isinstance(excinfo.value, BlockedAddressError)
        assert ("empty.example.com", None) not in netsafety._dns_cache
        # Subsequent attempt re-queries DNS rather than hitting stale cache.
        with pytest.raises(urllib.error.URLError):
            _get_safe_connection("empty.example.com", None, 5, None)
    conn.assert_not_called()
    assert ga.call_count == 2


def test_get_safe_connection_none_port_uses_zero_and_caches_per_port():
    sentinel = object()
    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=_addrinfo_list("93.184.216.34", port=0)) as ga,
        patch.object(netsafety.socket, "create_connection", return_value=sentinel) as conn,
    ):
        _get_safe_connection("port.example.com", None, 3.0, None)
        _get_safe_connection("port.example.com", 443, 3.0, None)
    assert ga.call_count == 2
    assert conn.call_args_list[0][0] == (("93.184.216.34", 0), 3.0, None)
    assert conn.call_args_list[1][0] == (("93.184.216.34", 443), 3.0, None)


# --- SafeHTTPRedirectHandler & scheme/origin/UA boundaries ------------------


def test_redirect_at_exact_max_hops_succeeds_and_above_max_redacts_creds():
    handler = SafeHTTPRedirectHandler()
    req_ok = urllib.request.Request("https://example.com/hop4")
    req_ok._bambu_redirect_hops = MAX_DOWNLOAD_REDIRECT_HOPS - 1
    out = handler.redirect_request(req_ok, None, 302, "Found", {}, "https://example.com/hop5")
    assert out is not None
    assert out._bambu_redirect_hops == MAX_DOWNLOAD_REDIRECT_HOPS

    cred_url = "https://" + "user:s3cr3t" + "@example.com/hop5"
    req_over = urllib.request.Request(cred_url)
    req_over._bambu_redirect_hops = MAX_DOWNLOAD_REDIRECT_HOPS
    fp = MagicMock()
    with pytest.raises(urllib.error.URLError) as excinfo:
        handler.redirect_request(req_over, fp, 302, "Found", {}, "https://example.com/hop6")
    fp.close.assert_called_once_with()
    assert "s3cr3t" not in str(excinfo.value)
    assert "https://example.com/hop5" in str(excinfo.value)


@pytest.mark.parametrize("code", [301, 302, 307, 308])
def test_redirect_preserves_hop_count_and_method_semantics(code):
    handler = SafeHTTPRedirectHandler()
    get_req = urllib.request.Request("https://example.com/start")
    out_get = handler.redirect_request(get_req, None, code, "Redirect", {}, "https://example.com/target")
    assert out_get is not None
    assert out_get._bambu_redirect_hops == 1
    assert out_get.get_method() == "GET"

    if code in (301, 302):
        post_req = urllib.request.Request("https://example.com/submit", data=b"body", method="POST")
        out_post = handler.redirect_request(post_req, None, code, "Redirect", {}, "https://example.com/target")
        assert out_post is not None
        assert out_post._bambu_redirect_hops == 1
        assert out_post.get_method() == "GET"


def test_redirect_rejects_file_scheme_and_opener_rejects_ftp_scheme():
    opener = build_safe_opener()
    handler = next(h for h in opener.handlers if isinstance(h, SafeHTTPRedirectHandler))
    req = urllib.request.Request("https://example.com/start")
    headers = email.message.Message()
    headers["Location"] = "file:///etc/passwd"
    with pytest.raises(urllib.error.HTTPError):
        handler.http_error_302(req, MagicMock(), 302, "Found", headers)

    # Even if redirect_request permits ftp://, build_safe_opener has no FTPHandler.
    with pytest.raises(urllib.error.URLError):
        opener.open(urllib.request.Request("ftp://example.com/model.stl"))


def test_redirect_missing_location_raises_http_error_through_opener():
    opener = build_safe_opener()
    req = urllib.request.Request("https://example.com/start")
    fp = MagicMock()
    with pytest.raises(urllib.error.HTTPError) as excinfo:
        opener.error("http", req, fp, 302, "Found", email.message.Message())
    assert excinfo.value.code == 302


def test_redirect_cross_host_updates_user_agent_only_when_present():
    handler = SafeHTTPRedirectHandler()

    # Generic host -> Printables API host switches UA to honest platecli token.
    req_with_ua = urllib.request.Request("https://cdn.example.com/a.stl", headers={"User-Agent": "CustomUA/1.0"})
    out1 = handler.redirect_request(req_with_ua, None, 302, "Found", {}, "https://api.printables.com/model.stl")
    assert out1 is not None
    assert out1.get_header("User-agent") == netsafety.platecli_user_agent()

    # Printables API host -> generic host switches UA to browser-shaped default.
    req_api = urllib.request.Request(
        "https://api.printables.com/a.stl",
        headers={"User-Agent": netsafety.platecli_user_agent()},
    )
    out2 = handler.redirect_request(req_api, None, 302, "Found", {}, "https://files.other.example/a.stl")
    assert out2 is not None
    assert out2.get_header("User-agent") == netsafety._default_user_agent()

    # Without an initial User-Agent header, redirect does not invent one.
    req_no_ua = urllib.request.Request("https://cdn.example.com/a.stl")
    out3 = handler.redirect_request(req_no_ua, None, 302, "Found", {}, "https://api.printables.com/model.stl")
    assert out3 is not None
    assert not out3.has_header("User-agent")

    # Same-host redirect preserves the caller's custom User-Agent untouched.
    req_same = urllib.request.Request("https://cdn.example.com/a.stl", headers={"User-Agent": "CustomUA/1.0"})
    out4 = handler.redirect_request(req_same, None, 302, "Found", {}, "https://cdn.example.com/b.stl")
    assert out4 is not None
    assert out4.get_header("User-agent") == "CustomUA/1.0"


def test_user_agent_for_url_exact_host_match_prevents_lookalike():
    assert netsafety.user_agent_for_url("https://api.printables.com/graphql/") == netsafety.platecli_user_agent()
    assert netsafety.user_agent_for_url("https://printables.com.evil.example/x.stl") == netsafety._default_user_agent()


def test_host_of_and_origin_of_handle_invalid_inputs():
    assert netsafety._host_of(None) == ""
    assert netsafety._host_of(12345) == ""
    assert netsafety._host_of("http://[::1") == ""
    assert netsafety._host_of("https://API.Example.COM/path") == "api.example.com"

    assert netsafety._origin_of(None) == ("", "", None)
    assert netsafety._origin_of("http://[::1") == ("", "", None)
    assert netsafety._origin_of("http://Example.COM/a") == ("http", "example.com", 80)
    assert netsafety._origin_of("https://Example.COM/a") == ("https", "example.com", 443)
    assert netsafety._origin_of("ftp://Example.COM/a") == ("ftp", "example.com", None)


# --- polite_open, _retry_after_seconds, _throttle_host ----------------------


def test_polite_open_forwards_timeout_and_does_not_retry_urlerror():
    opener = MagicMock()
    sentinel = object()
    opener.open.return_value = sentinel
    req = urllib.request.Request("https://example.com/a.stl")
    assert polite_open(opener, req, timeout=17.5, sleep=lambda _: None) is sentinel
    opener.open.assert_called_once_with(req, timeout=17.5)

    opener.reset_mock()
    opener.open.side_effect = BlockedAddressError("example.com", ["127.0.0.1"])
    with pytest.raises(BlockedAddressError):
        polite_open(opener, req, timeout=5.0, sleep=lambda _: None)
    assert opener.open.call_count == 1


def test_polite_open_succeeds_on_final_retry_and_sleeps_exact_delays(monkeypatch):
    monkeypatch.setattr(netsafety, "MIN_HOST_REQUEST_INTERVAL", 0.0)
    hdrs1 = email.message.Message()
    hdrs1["Retry-After"] = "1.5"
    hdrs2 = email.message.Message()
    hdrs2["Retry-After"] = "-4"  # clamped to 0.0
    err1 = urllib.error.HTTPError("https://example.com/a", 429, "limit", hdrs1, None)
    err2 = urllib.error.HTTPError("https://example.com/a", 503, "busy", hdrs2, None)
    sentinel = object()

    opener = MagicMock()
    opener.open.side_effect = [err1, err2, sentinel]
    slept = []
    req = urllib.request.Request("https://example.com/a")

    with settings_ctx():
        res = polite_open(opener, req, timeout=9.0, sleep=slept.append)
    assert res is sentinel
    assert opener.open.call_count == 3
    assert slept == [1.5, 0.0]


def test_retry_after_seconds_boundary_values(monkeypatch):
    monkeypatch.setattr(netsafety, "MIN_HOST_REQUEST_INTERVAL", 2.5)
    assert netsafety._retry_after_seconds(object()) == 2.5
    hdrs = email.message.Message()
    hdrs["Retry-After"] = "0"
    assert netsafety._retry_after_seconds(urllib.error.HTTPError("u", 429, "m", hdrs, None)) == 0.0
    hdrs_neg = email.message.Message()
    hdrs_neg["Retry-After"] = "-10"
    assert netsafety._retry_after_seconds(urllib.error.HTTPError("u", 429, "m", hdrs_neg, None)) == 0.0


def test_throttle_host_prunes_stale_entries_at_capacity(monkeypatch):
    monkeypatch.setattr(netsafety, "MIN_HOST_REQUEST_INTERVAL", 1.0)
    netsafety._last_request_at.clear()
    now = 1000.0
    for i in range(999):
        netsafety._last_request_at[f"stale-{i}.example"] = now - 60.0
    netsafety._last_request_at["fresh.example"] = now - 59.0

    with patch.object(netsafety.time, "monotonic", return_value=now):
        netsafety._throttle_host("new.example", sleep=lambda _: None)

    assert "fresh.example" in netsafety._last_request_at
    assert "new.example" in netsafety._last_request_at
    assert "stale-0.example" not in netsafety._last_request_at
    assert len(netsafety._last_request_at) == 2


def test_throttle_host_clears_when_all_capacity_entries_are_fresh(monkeypatch):
    monkeypatch.setattr(netsafety, "MIN_HOST_REQUEST_INTERVAL", 1.0)
    netsafety._last_request_at.clear()
    now = 1000.0
    for i in range(1000):
        netsafety._last_request_at[f"fresh-{i}.example"] = now - 10.0

    with patch.object(netsafety.time, "monotonic", return_value=now):
        netsafety._throttle_host("new.example", sleep=lambda _: None)

    assert list(netsafety._last_request_at) == ["new.example"]


def test_is_safe_ip_default_denies_private_and_blocks_6to4_multicast():
    assert _is_safe_ip(ipaddress.ip_address("127.0.0.1")) is False
    assert _is_safe_ip(ipaddress.ip_address("8.8.8.8")) is True
    # 2002:e000:1:: embeds multicast 224.0.0.1 and must stay blocked under allow_private=True.
    assert _is_safe_ip(ipaddress.ip_address("2002:e000:1::"), allow_private=True) is False


def test_get_safe_connection_dns_cache_boundaries_and_failover():
    from bambu_cli.constants import DNS_CACHE_TTL

    sentinel = object()
    # Exact TTL boundary (now - timestamp == DNS_CACHE_TTL) must expire and re-resolve.
    times = iter([1000.0, 1000.0 + DNS_CACHE_TTL])
    with (
        patch.object(netsafety.time, "time", side_effect=lambda: next(times)),
        patch.object(netsafety.socket, "getaddrinfo", return_value=_addrinfo_list("93.184.216.34")) as ga,
        patch.object(netsafety.socket, "create_connection", return_value=sentinel),
    ):
        _get_safe_connection("exact-ttl.example", 443, 5, None)
        _get_safe_connection("exact-ttl.example", 443, 5, None)
    assert ga.call_count == 2

    # Exactly 1000 entries must not clear; 1001 entries must clear.
    netsafety._dns_cache.clear()
    for i in range(1000):
        netsafety._dns_cache[(f"h{i}.example", 443)] = (_addrinfo_list("93.184.216.34"), 1000.0)
    with (
        patch.object(netsafety.time, "time", return_value=1000.0),
        patch.object(netsafety.socket, "getaddrinfo", return_value=_addrinfo_list("93.184.216.34")),
        patch.object(netsafety.socket, "create_connection", return_value=sentinel),
    ):
        _get_safe_connection("h1000.example", 443, 5, None)
    assert len(netsafety._dns_cache) == 1001

    # Multiple public IPs: first fails with OSError, second succeeds.
    netsafety._dns_cache.clear()
    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=_addrinfo_list("93.184.216.34", "8.8.8.8")),
        patch.object(netsafety.socket, "create_connection", side_effect=[OSError("down"), sentinel]) as conn,
    ):
        assert _get_safe_connection("multi.example", 443, 5, None) is sentinel
    assert conn.call_count == 2

    # Concurrent cache eviction during a failed connect must still raise URLError, not KeyError.
    netsafety._dns_cache.clear()

    def _evict_and_fail(*_args):
        netsafety._dns_cache.clear()
        raise OSError("refused")

    with (
        patch.object(netsafety.socket, "getaddrinfo", return_value=_addrinfo_list("8.8.8.8")),
        patch.object(netsafety.socket, "create_connection", side_effect=_evict_and_fail),
        pytest.raises(urllib.error.URLError),
    ):
        _get_safe_connection("raced.example", 443, 5, None)


def test_safe_http_and_https_connections_forward_all_args():
    sock = object()
    http_conn = netsafety.SafeHTTPConnection("example.com", 8080, timeout=7.5, source_address=("192.0.2.1", 1234))
    with patch.object(netsafety, "_get_safe_connection", return_value=sock) as get_conn:
        http_conn.connect()
    get_conn.assert_called_once_with("example.com", 8080, 7.5, ("192.0.2.1", 1234))
    assert http_conn.sock is sock

    wrapped = MagicMock()
    ctx = MagicMock()
    ctx.wrap_socket.return_value = wrapped
    https_conn = netsafety.SafeHTTPSConnection(
        "secure.example.com", 8443, timeout=9.0, source_address=("192.0.2.2", 4321), context=ctx
    )
    with patch.object(netsafety, "_get_safe_connection", return_value=sock) as get_conn:
        https_conn.connect()
    get_conn.assert_called_once_with("secure.example.com", 8443, 9.0, ("192.0.2.2", 4321))
    ctx.wrap_socket.assert_called_once_with(sock, server_hostname="secure.example.com")
    assert https_conn.sock is wrapped


def test_polite_open_throttles_same_host_and_tolerates_missing_full_url(monkeypatch):
    monkeypatch.setattr(netsafety, "MIN_HOST_REQUEST_INTERVAL", 1.0)
    netsafety._last_request_at.clear()
    slept = []
    opener = MagicMock()
    opener.open.return_value = "ok"
    req = urllib.request.Request("https://example.com/a.stl")

    assert polite_open(opener, req, timeout=5.0, sleep=slept.append) == "ok"
    assert slept == []
    assert polite_open(opener, req, timeout=5.0, sleep=slept.append) == "ok"
    assert len(slept) == 1 and 0 < slept[0] <= 1.0

    # Request object without a `full_url` attribute falls back cleanly.
    assert polite_open(opener, object(), timeout=5.0, sleep=slept.append) == "ok"


def test_polite_open_logs_rate_limit_warning_with_host_or_server_fallback(monkeypatch):
    monkeypatch.setattr(netsafety, "MIN_HOST_REQUEST_INTERVAL", 0.0)
    warnings = []

    class _Recorder:
        def warning(self, text):
            warnings.append(text)

    hdrs = email.message.Message()
    hdrs["Retry-After"] = "2"
    err_host = urllib.error.HTTPError("https://api.printables.com/graphql/", 429, "limit", hdrs, None)
    opener = MagicMock()
    opener.open.side_effect = [err_host, "ok"]

    set_logger(_Recorder())
    try:
        assert (
            polite_open(opener, urllib.request.Request("https://api.printables.com/graphql/"), sleep=lambda _: None)
            == "ok"
        )
        err_no_host = urllib.error.HTTPError("https://example.com/", 503, "busy", hdrs, None)
        opener.open.side_effect = [err_no_host, "ok2"]
        assert polite_open(opener, object(), sleep=lambda _: None) == "ok2"
    finally:
        reset_logger()

    assert len(warnings) == 2
    assert isinstance(warnings[0], str)
    assert "api.printables.com" in warnings[0]
    assert "429" in warnings[0]
    assert "server" not in warnings[0].lower()

    assert isinstance(warnings[1], str)
    assert "server" in warnings[1]
    assert "503" in warnings[1]


def test_retry_after_seconds_accepts_plain_dict_headers():
    err = urllib.error.HTTPError("u", 429, "m", {"Retry-After": "3"}, None)
    assert netsafety._retry_after_seconds(err) == 3.0


def test_build_safe_opener_ignores_env_proxies(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    opener = build_safe_opener()
    assert not any(getattr(h, "proxies", None) for h in opener.handlers)
