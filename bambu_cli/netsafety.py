"""SSRF-safe HTTP layer: safe opener construction, per-hop IP validation,
DNS caching, and redirect hop limiting. No dependency on model selection
logic — this module is purely network-safety plumbing for the download
package. Every request says who it is: ``platecli/<version> (+<project url>)``.
"""

import functools
import http.client
import ipaddress
import socket
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from bambu_cli.constants import EXIT_COMMAND_ERROR
from bambu_cli.errors import BambuError
from bambu_cli.jsonio import redact_url_credentials as _redact_url_credentials
from bambu_cli.logging_utils import logger
from bambu_cli.model_sites import manual_download_error, model_site_for_url

_dns_cache: dict = {}
_dns_cache_lock = threading.Lock()

# Explicit redirect hop cap. Each hop is independently re-validated (scheme via
# handler registration, SSRF via _get_safe_connection on the real connect), but
# without an explicit low cap a malicious/misconfigured server could otherwise
# chain redirects up to urllib's built-in default of 10.
MAX_DOWNLOAD_REDIRECT_HOPS = 5

# Request headers that carry credentials for the host they were sent to. They
# are dropped when a redirect lands on a different host. Nothing in platecli
# sets them today; the guard is here so the first caller that does cannot leak
# a token to whatever host a redirect happens to name. Capitalized the way
# urllib.request.Request stores header names.
CROSS_HOST_STRIPPED_HEADERS = ("Authorization", "Proxy-authorization", "Cookie")

_IPV6_COMPAT_NET = ipaddress.IPv6Network("::/96")
# RFC 6052 well-known NAT64 prefix. It sits inside the reserved ::/8 block, so
# without an explicit unwrap every download on a DNS64 (IPv6-only) network
# would be refused as "reserved".
_IPV6_NAT64_NET = ipaddress.IPv6Network("64:ff9b::/96")


def _is_safe_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_private: bool = False,
) -> bool:
    """Validate whether an IP is safe to connect to for download requests.

    Multicast (IPv4 and IPv6) is unconditionally blocked regardless of
    allow_private: TCP cannot connect to multicast addresses and doing so can
    trigger amplification / network errors.

    When allow_private is False (default):
    - Rejects private, loopback, link-local, unspecified, and reserved addresses.
    - Unwraps IPv4-mapped IPv6 (::ffff:0:0/96) and checks the embedded IPv4.
    - Unwraps deprecated IPv4-compatible IPv6 (::/96) and checks the embedded IPv4.
    - Unwraps 6to4 (2002::/16) and checks the embedded IPv4.
    - Unwraps NAT64 (64:ff9b::/96) and checks the embedded IPv4, so public
      hosts stay reachable on DNS64 networks while private ones are refused.
    - Rejects deprecated site-local IPv6 (fec0::/10), which stdlib calls global.
    """
    if ip_obj.is_multicast:
        return False

    if isinstance(ip_obj, ipaddress.IPv6Address):
        if ip_obj.ipv4_mapped:
            return _is_safe_ip(ip_obj.ipv4_mapped, allow_private=allow_private)
        if ip_obj in _IPV6_COMPAT_NET or ip_obj in _IPV6_NAT64_NET:
            return _is_safe_ip(ipaddress.IPv4Address(int(ip_obj) & 0xFFFFFFFF), allow_private=allow_private)
        sixtofour = getattr(ip_obj, "sixtofour", None)
        if sixtofour is not None and not _is_safe_ip(sixtofour, allow_private=allow_private):
            return False

        if allow_private:
            return True

        if (
            ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_site_local
            or ip_obj.is_unspecified
            or ip_obj.is_reserved
        ):
            return False
        return bool(ip_obj.is_global and not ip_obj.is_private)

    # IPv4Address
    if allow_private:
        return True

    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_private or ip_obj.is_reserved or ip_obj.is_unspecified:
        return False
    return bool(ip_obj.is_global)


class BlockedAddressError(urllib.error.URLError):
    """Every address ``host`` resolved to is private, local or reserved.

    A refusal by the SSRF guard, not a network failure: retrying cannot help,
    ``--allow-private-ips`` can. Distinct from the generic URLError raised when
    public addresses exist but none of them answered.
    """

    def __init__(self, host, addresses):
        self.host = host
        self.addresses = list(addresses)
        super().__init__(
            f"No safe/reachable IP addresses found for {host}: it resolves only to non-public "
            f"addresses ({', '.join(self.addresses)})"
        )


class TransferWatchdog:
    """Cuts this thread's connections when time runs out or the user cancels.

    A socket timeout limits one silence, not the whole request: a server that
    sends a byte now and then can keep a header or chunk-size line going for
    days, and nothing in between hands control back to the caller. So a helper
    thread shuts the connection down, which ends the blocked read at once.
    ``fired`` then says why: ``"deadline"`` or ``"cancelled"``.
    """

    _current = threading.local()
    _CANCEL_POLL_S = 0.2

    def __init__(self, seconds, is_cancelled=None):
        self._ends = time.monotonic() + seconds
        self._is_cancelled = is_cancelled
        self._lock = threading.Lock()
        self._sockets: list = []
        self._done = threading.Event()
        self.fired: str | None = None

    @classmethod
    def adopt_socket(cls, sock) -> None:
        """Put a new connection under the watchdog running in this thread, if any."""
        dog = getattr(cls._current, "dog", None)
        if dog is not None:
            dog._adopt(sock)

    def _adopt(self, sock) -> None:
        # A duplicate, because TLS takes the original over; shutting it down
        # closes the connection itself, whoever holds it.
        try:
            twin = sock.dup()
        except (AttributeError, OSError):
            return
        with self._lock:
            self._sockets.append(twin)
            if self.fired:
                self._shut(twin)

    @staticmethod
    def _shut(sock) -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def _watch(self) -> None:
        while True:
            left = self._ends - time.monotonic()
            reason = "deadline" if left <= 0 else None
            if self._is_cancelled is not None and self._is_cancelled():
                reason = "cancelled"
            if reason:
                with self._lock:
                    self.fired = reason
                    for sock in self._sockets:
                        self._shut(sock)
                return
            if self._done.wait(left if self._is_cancelled is None else min(left, self._CANCEL_POLL_S)):
                return

    def __enter__(self):
        self._current.dog = self
        self._thread = threading.Thread(target=self._watch, name="platecli-download-watchdog", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._current.dog = None
        self._done.set()
        self._thread.join()
        for sock in self._sockets:
            sock.close()


def _get_safe_connection(host, port, timeout, source_address):
    """Perform DNS resolution and validate IP is not internal/reserved."""
    from bambu_cli.constants import DNS_CACHE_TTL

    cache_key = (host, port)
    now = time.time()

    addr_info = None
    with _dns_cache_lock:
        if cache_key in _dns_cache:
            cached_info, timestamp = _dns_cache[cache_key]
            if now - timestamp < DNS_CACHE_TTL:
                addr_info = cached_info
            else:
                del _dns_cache[cache_key]

    if addr_info is None:
        try:
            addr_info = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
            with _dns_cache_lock:
                if len(_dns_cache) > 1000:
                    _dns_cache.clear()
                _dns_cache[cache_key] = (addr_info, now)
        except socket.gaierror as e:
            raise urllib.error.URLError(f"DNS resolution failed for {host}: {e}") from e

    refused: list[str] = []
    tried_public = False
    for res in addr_info:
        ip = res[4][0]
        try:
            ip_obj = ipaddress.ip_address(ip)
            from bambu_cli.context import current_settings

            if not _is_safe_ip(ip_obj, allow_private=current_settings().allow_private_ips):
                logger.warning(f"Refusing connection to non-public IP ({ip}) for {host}")
                if str(ip) not in refused:
                    refused.append(str(ip))
                continue
        except ValueError:
            continue
        tried_public = True

        # Connect directly to the validated IP to prevent TOCTOU/DNS rebinding
        try:
            connect_port = int(port) if port is not None else 0
            sock = socket.create_connection((str(ip), connect_port), timeout, source_address)
        except OSError:
            continue
        TransferWatchdog.adopt_socket(sock)
        return sock

    # If all IPs fail, invalidate cache so next attempt resolves DNS again
    with _dns_cache_lock:
        _dns_cache.pop(cache_key, None)

    if refused and not tried_public:
        raise BlockedAddressError(host, refused)
    raise urllib.error.URLError(f"Could not connect to {host}: No safe/reachable IP addresses found")


class SafeHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        self.sock = _get_safe_connection(
            self.host,
            self.port,
            self.timeout,
            self.source_address,  # type: ignore[attr-defined]
        )


class SafeHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        sock = _get_safe_connection(
            self.host,
            self.port,
            self.timeout,
            self.source_address,  # type: ignore[attr-defined]
        )
        # Wrap with SSL using the original hostname for SNI.
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)  # type: ignore[attr-defined]
        except Exception:
            try:
                sock.close()
            except Exception:
                pass
            raise


class SafeHTTPRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce an explicit, low redirect hop cap with a clear error.

    Each hop still passes through the Safe* connection classes (per-hop SSRF
    re-validation) and the caller re-checks scheme/extension/content-type on
    the final URL, but without this the stock handler would allow up to its
    own default of 10 hops before failing with a generic HTTPError.
    """

    # Python 3.10's urllib does not know 308 (permanent, method kept); 3.11 added it.
    http_error_308 = urllib.request.HTTPRedirectHandler.http_error_302

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        hop_count = getattr(req, "_bambu_redirect_hops", 0) + 1
        if hop_count > MAX_DOWNLOAD_REDIRECT_HOPS:
            # Close the intermediate response ourselves before bailing out.
            # HTTPRedirectHandler.http_error_302 calls this method *first* and
            # only reaches its own ``fp.read(); fp.close()`` afterwards, so
            # raising here means nothing else ever closes fp -- the 3xx
            # response's socket would be left for the garbage collector.
            _close_quietly(fp)
            raise urllib.error.URLError(
                f"Too many redirects: exceeded the {MAX_DOWNLOAD_REDIRECT_HOPS}-hop "
                f"limit while fetching {_redact_url_credentials(req.full_url)}"
            )
        refusal = redirect_refusal(req.full_url, newurl)
        if refusal is not None:
            _close_quietly(fp)
            raise refusal
        if code == 308 and req.get_method() in ("GET", "HEAD"):
            code = 307  # the same for a request without a body, and known to 3.10
        new_req = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new_req is not None:
            new_req._bambu_redirect_hops = hop_count  # type: ignore[attr-defined]
            if _origin_of(newurl) != _origin_of(req.full_url):
                # urllib copies every request header onto the redirected
                # request, whatever host, scheme, or port it names. Credentials
                # scoped to the first origin must not follow a redirect across a
                # scheme, host, or port change.
                for name in CROSS_HOST_STRIPPED_HEADERS:
                    new_req.remove_header(name)
        return new_req


def _close_quietly(fp) -> None:
    if fp is None:
        return
    try:
        fp.close()
    except Exception:
        pass


def redirect_refusal(from_url, to_url) -> BambuError | None:
    """The error for a redirect platecli must not follow, or None when it may.

    Refused before the next request is made:

    * a downgrade from https to http, which would send the rest of the
      download in the clear;
    * a landing page on a model site, which a person has to open themselves.
    """
    from_scheme, _, _ = _origin_of(from_url)
    to_scheme, _, _ = _origin_of(to_url)
    if from_scheme == "https" and to_scheme == "http":
        return BambuError(
            "The server tried to redirect this download from https to plain http, so platecli stopped. "
            "Use an https address that serves the file directly.",
            exit_code=EXIT_COMMAND_ERROR,
            failed_step="download",
            detail={
                "cause": "insecure_redirect",
                "from_url": _redact_url_credentials(from_url),
                "to_url": _redact_url_credentials(to_url),
            },
        )
    if model_site_for_url(to_url) is not None:
        return manual_download_error(to_url)
    return None


class SafeHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(SafeHTTPConnection, req)


class SafeHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        kwargs = {}
        if hasattr(self, "_context"):
            kwargs["context"] = self._context
        if hasattr(self, "_check_hostname"):
            kwargs["check_hostname"] = self._check_hostname
        return self.do_open(SafeHTTPSConnection, req, **kwargs)


PROJECT_URL = "https://github.com/DLANSAMA/platecli"


@functools.lru_cache(maxsize=1)
def platecli_user_agent() -> str:
    """The one User-Agent platecli sends: ``platecli/<version> (+<project url>)``.

    The version comes from the single source of truth: ``bambu_cli.constants``
    resolves it lazily from installed package metadata, falling back to
    pyproject.toml. Never hardcode a version literal here.
    """
    from bambu_cli import constants

    return f"platecli/{constants.VERSION} (+{PROJECT_URL})"


def _host_of(url) -> str:
    """Best-effort lowercase hostname. Never raises.

    Defensive on purpose: callers pass ``req.full_url``, which is not always a
    string, and ``urlparse`` on a non-string raises ``TypeError``. Returning
    "" means "no host policy, no throttling", which is the safe degradation.
    """
    try:
        return (urlparse(url).hostname or "").lower()
    except (TypeError, ValueError, AttributeError):
        return ""


def _origin_of(url) -> tuple[str, str, int | None]:
    """Best-effort ``(scheme, host, port)`` origin tuple. Never raises."""
    try:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except (TypeError, ValueError, AttributeError):
        return ("", "", None)
    if port is None:
        port = 80 if scheme == "http" else 443 if scheme == "https" else None
    return (scheme, host, port)


# --- polite client -----------------------------------------------------------
# Minimum wall-clock gap between two requests to the same host, plus the
# 503 backoff policy. 401, 403 and 429 are refusals and are never retried. platecli issues a handful of requests per invocation,
# so this costs users almost nothing and keeps us a well-behaved third party.
# MIN_HOST_REQUEST_INTERVAL is read at call time (not captured), so the test
# suite can zero it via the autouse fixture in tests/conftest.py.
MIN_HOST_REQUEST_INTERVAL = 1.0
MAX_RETRY_AFTER_WAIT = 30.0
MAX_BUSY_RETRIES = 2

_last_request_at: dict = {}
_last_request_lock = threading.Lock()


def _throttle_host(host, sleep=time.sleep) -> None:
    """Block until MIN_HOST_REQUEST_INTERVAL has passed since the last request
    to ``host``. ``sleep`` is injectable so tests never really wait."""
    if not host:
        return
    with _last_request_lock:
        now = time.monotonic()
        if len(_last_request_at) >= 1000:
            cutoff = now - 60.0
            stale = [h for h, t in _last_request_at.items() if t <= cutoff]
            for h in stale:
                del _last_request_at[h]
            if len(_last_request_at) >= 1000:
                _last_request_at.clear()
        previous = _last_request_at.get(host)
        wait = 0.0 if previous is None else MIN_HOST_REQUEST_INTERVAL - (now - previous)
        wait = max(wait, 0.0)
        _last_request_at[host] = now + wait
    if wait > 0:
        # Sleep the full computed wait. It can legitimately exceed
        # MIN_HOST_REQUEST_INTERVAL: `previous` is a *scheduled* timestamp, so
        # when calls queue up each one lands further in the future and the gap
        # to close is correspondingly larger. Clamping to one interval made
        # queued callers under-sleep and burst past the throttle. The upper
        # bound that matters is MAX_RETRY_AFTER_WAIT, applied here so a
        # pathological backlog still cannot park a caller indefinitely.
        sleep(min(wait, MAX_RETRY_AFTER_WAIT))


def _retry_after_seconds(err) -> float:
    """Parse Retry-After, clamped. Non-numeric (HTTP-date) values fall back to
    the normal polite interval rather than raising."""
    headers = getattr(err, "headers", None)
    raw = headers.get("Retry-After") if headers else None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError, OverflowError):
        return MIN_HOST_REQUEST_INTERVAL
    return max(0.0, min(seconds, MAX_RETRY_AFTER_WAIT))


def polite_open(opener, req, timeout=None, sleep=time.sleep):
    """``opener.open`` with per-host throttling and 503 Retry-After respect.

    Returns the live response object (callers keep using it as a context
    manager). Re-raises the final HTTPError if the server keeps answering 503.
    A 401, 403 or 429 is the site refusing platecli: it is raised at once, with
    no retry and no second way in.
    """
    host = _host_of(getattr(req, "full_url", ""))
    attempt = 0
    while True:
        _throttle_host(host, sleep=sleep)
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as err:
            if err.code != 503 or attempt >= MAX_BUSY_RETRIES:
                raise
            delay = _retry_after_seconds(err)
            try:
                err.close()
            except Exception:
                pass
            logger.warning(f"{host or 'server'} is busy (HTTP {err.code}); waiting {delay:.0f}s before retry")
            attempt += 1
            sleep(delay)


def build_safe_opener():
    """Build a urllib opener that only uses safe handlers and restricts schemes.

    ``HTTPErrorProcessor`` is not optional. ``OpenerDirector`` is built by hand
    here (rather than via ``build_opener``) so no unvetted handler sneaks in,
    and that means every default handler must be added back deliberately. The
    error processor is the one that routes a non-2xx response into
    ``parent.error()`` -- which is what makes ``HTTPDefaultErrorHandler`` raise
    ``HTTPError`` and what makes ``SafeHTTPRedirectHandler`` run at all.
    Without it the opener silently returns 3xx/4xx/5xx responses as if they
    were successful bodies: redirects are never followed, ``HTTPError`` is
    never raised, and both the redirect hop cap and the 503 retry in
    :func:`polite_open` become dead code. Regression-tested end to end (through
    a live local server, not a mocked handler) in tests/test_netsafety_opener.py.
    """
    opener = urllib.request.OpenerDirector()
    # Disable environment proxies so target IP validation cannot be bypassed by
    # asking a proxy to fetch an internal/private address on our behalf. Note
    # that an empty proxy map registers no *_open methods, so this handler adds
    # nothing to the chain; env proxies are already absent because the chain is
    # assembled by hand. It stays as an explicit statement of that intent.
    opener.add_handler(urllib.request.ProxyHandler({}))
    opener.add_handler(urllib.request.UnknownHandler())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(SafeHTTPRedirectHandler())
    opener.add_handler(SafeHTTPHandler())
    opener.add_handler(SafeHTTPSHandler())
    return opener
