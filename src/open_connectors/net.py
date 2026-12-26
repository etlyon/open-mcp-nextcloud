"""The one guarded road from the connector to a person's own server.

Every request the connector makes to an address a person typed goes through
:func:`client_for`. It:

* accepts only ``https`` on port 443, a public host name (no IP literal, no
  user name or password in the address, no query, no fragment);
* resolves the name once per request, refuses the request if ANY resolved
  address is not public unicast (private, loopback, link-local, site-local,
  carrier-grade NAT, multicast, reserved, cloud metadata, IPv6 forms embedding
  those). An IPv6 answer must also sit in 2000::/3 and outside 5f00::/16;
* connects to the checked IP itself, with the ``Host`` header and the TLS name
  (SNI and certificate check) set to the typed host, so a DNS answer cannot
  change between the check and the connection;
* never follows a redirect, never reads proxy settings from the environment;
* caps time and response size.

Error messages are generic on purpose: they never name a resolved IP address.
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary

import httpx
import idna
from fastmcp.server.auth.ssrf import is_ip_allowed

_IPV6_GLOBAL = ipaddress.IPv6Network("2000::/3")
_IPV6_SEGMENT_ROUTING = ipaddress.IPv6Network("5f00::/16")

DEFAULT_TIMEOUT = 10.0
PROBE_TIMEOUT = 5.0
DEFAULT_MAX_BYTES = 8 * 1024 * 1024
PROBE_MAX_BYTES = 64 * 1024
MAX_DNS_LOOKUPS = 4
MAX_ADDRESS_ATTEMPTS = 3

_DNS_EXECUTOR = ThreadPoolExecutor(max_workers=MAX_DNS_LOOKUPS, thread_name_prefix="open-connectors-dns")
_DNS_LIMITERS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = WeakKeyDictionary()


class AddressError(ValueError):
    """The typed address cannot be used. ``code`` selects the person-facing words."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class Origin:
    """A checked server origin: ``https://<host>`` plus an optional base path."""

    host: str          # ASCII (IDNA/UTS-46) host name, lower case, no trailing dot
    base_path: str     # "" or "/sub/path" without trailing slash

    @property
    def url(self) -> str:
        return f"https://{self.host}{self.base_path}"

    def join(self, path: str) -> str:
        return self.url + (path if path.startswith("/") else "/" + path)


def normalize_address(raw: str, strip_suffixes: tuple[str, ...] = (), root_only: bool = False) -> Origin:
    """Turn what a person typed into a checked :class:`Origin` (no network).

    ``cloud.example.com`` becomes ``https://cloud.example.com``. A trailing path that
    the person copied from the app's own pages (``strip_suffixes``)
    is removed. ``root_only`` (an app used at the host root): path, query and
    fragment of a pasted page address are dropped, only the host is kept.
    """
    text = (raw or "").strip()
    if not text:
        raise AddressError("empty")
    if any(ch.isspace() for ch in text):
        raise AddressError("invalid")
    if "://" not in text:
        text = "https://" + text
    try:
        parts = urlsplit(text)
    except ValueError as exc:
        raise AddressError("invalid", str(exc)) from None
    if parts.scheme.lower() != "https":
        raise AddressError("not_https")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise AddressError("userinfo")
    if not root_only and (parts.query or parts.fragment or text.endswith("?") or text.endswith("#")):
        raise AddressError("query")
    try:
        port = parts.port
    except ValueError:
        raise AddressError("invalid") from None
    if port not in (None, 443):
        raise AddressError("port")
    host = (parts.hostname or "").rstrip(".")
    if not host:
        raise AddressError("invalid")
    if _is_ip_literal(host):
        raise AddressError("ip_literal")
    try:
        ascii_host = idna.encode(host, uts46=True).decode("ascii").lower()
    except idna.IDNAError:
        raise AddressError("invalid") from None
    if "." not in ascii_host or ascii_host.endswith(".local") or ascii_host == "localhost" \
            or ascii_host.endswith(".localhost") or ascii_host.endswith(".internal"):
        raise AddressError("not_public")
    if root_only:
        return Origin(host=ascii_host, base_path="")
    path = parts.path or ""
    while path.endswith("/"):
        path = path[:-1]
    for suffix in strip_suffixes:
        if suffix and (path == suffix or path.endswith(suffix)):
            path = path[: -len(suffix)]
            break
    while path.endswith("/"):
        path = path[:-1]
    if ".." in path.split("/") or "//" in path or "\\" in path or "%" in path:
        raise AddressError("invalid")
    return Origin(host=ascii_host, base_path=path)


def _public_address(ip_str: str) -> bool:
    """True when the address is public unicast.

    The shared check misses site-local ``fec0::/10`` and reserved IPv6 outside
    ``2000::/3``, including ``5f00::/16``. Those stay refused here.
    """
    if not is_ip_allowed(ip_str):
        return False
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if not isinstance(ip, ipaddress.IPv6Address):
        return True
    return ip in _IPV6_GLOBAL and not ip.is_site_local and not ip.is_reserved and ip not in _IPV6_SEGMENT_ROUTING


def _ascii_host(url: httpx.URL) -> str:
    """ASCII form of the host, shared by the lookup, TLS and the allow and deny lists.

    ``url.host`` turns a name that begins with ``xn--`` back into letters. The
    raw host is the form that was in the address.
    """
    raw = url.raw_host or b""
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return ""
    return text.lower().rstrip(".")


def _is_ip_literal(host: str) -> bool:
    candidate = host.strip("[]")
    try:
        ipaddress.ip_address(candidate)
        return True
    except ValueError:
        pass
    # Integer, octal and hex forms that resolvers turn into IPv4 addresses.
    try:
        socket.inet_aton(candidate)
        return True
    except (OSError, ValueError, UnicodeError):
        return False


# The name service's own word that there is no such name, or no address for it. EAI_NODATA is not in every C library.
_NO_SUCH_NAME = frozenset({socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)})


async def resolve_public(host: str) -> list[str]:
    """Resolve ``host`` and return its addresses, or refuse if any is not public.

    ``not_found`` says the address is wrong, so only the name service's own word gives it. Silent, slow, busy or broken,
    it says nothing about the address: ``unreachable``, and trying again helps.
    """
    loop = asyncio.get_running_loop()
    limiter = _DNS_LIMITERS.get(loop)
    if limiter is None:
        limiter = asyncio.Semaphore(MAX_DNS_LOOKUPS)
        _DNS_LIMITERS[loop] = limiter
    try:
        await asyncio.wait_for(limiter.acquire(), timeout=PROBE_TIMEOUT)
    except asyncio.TimeoutError:
        raise AddressError("unreachable") from None
    try:
        lookup = loop.run_in_executor(
            _DNS_EXECUTOR,
            lambda: socket.getaddrinfo(host, 443, socket.AF_UNSPEC, socket.SOCK_STREAM),
        )
    except Exception:
        limiter.release()
        raise
    lookup.add_done_callback(lambda _finished: limiter.release())
    try:
        infos = await asyncio.wait_for(asyncio.shield(lookup), timeout=PROBE_TIMEOUT)
    except UnicodeError:
        raise AddressError("not_found") from None
    except (OSError, asyncio.TimeoutError) as exc:
        # gaierror is an OSError. Python gives a plain OSError when the system itself failed (EAI_SYSTEM).
        no_such_name = isinstance(exc, socket.gaierror) and exc.errno in _NO_SUCH_NAME
        raise AddressError("not_found" if no_such_name else "unreachable") from None
    ips = list(dict.fromkeys(info[4][0] for info in infos))
    if not ips:
        raise AddressError("not_found")
    if not all(_public_address(ip) for ip in ips):
        raise AddressError("not_public")
    return ips[:MAX_ADDRESS_ATTEMPTS]


class PinnedTransport(httpx.AsyncBaseTransport):
    """Send each request to a freshly checked public IP of its own host.

    The request keeps its real host name for ``Host`` and for TLS; only the TCP
    destination is the checked IP. A request to any other scheme, port or an IP
    literal is refused before anything leaves the machine.
    """

    def __init__(self, *, denied_hosts: frozenset[str] = frozenset(), verify: bool | str = True,
                 allowed_hosts: frozenset[str] = frozenset(), exact_hosts: frozenset[str] = frozenset()):
        # trust_env stays off on the transport itself. The client's flag does not apply to a
        # transport the caller supplies, and the default would honour SSL_CERT_FILE / SSL_CERT_DIR.
        self._inner = httpx.AsyncHTTPTransport(verify=verify, retries=0, http2=False, trust_env=False)
        # A denied host also stops every name under it. An exact host stops only that name.
        self._denied = frozenset(h.lower().rstrip(".") for h in denied_hosts if h)
        self._exact = frozenset(h.lower().rstrip(".") for h in exact_hosts if h)
        # An app that talks to fixed hosts only (``allowed_hosts``): any other host is refused before any DNS lookup.
        self._allowed = frozenset(h.lower() for h in allowed_hosts)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host = _ascii_host(url)
        if url.scheme != "https" or (url.port not in (None, 443)) or not host or _is_ip_literal(host):
            raise AddressError("not_https")
        if self._allowed and host not in self._allowed:
            raise AddressError("not_public")
        if host in self._exact or host in self._denied or any(host.endswith("." + d) for d in self._denied):
            raise AddressError("not_public")
        ips = await resolve_public(host)
        last_error: Exception | None = None
        for ip in ips:
            pinned = request.url.copy_with(host=ip, port=None)
            headers = httpx.Headers(request.headers)
            headers["Host"] = host
            extensions = dict(request.extensions)
            extensions["sni_hostname"] = host
            pinned_request = httpx.Request(
                request.method, pinned, headers=headers, stream=request.stream, extensions=extensions,
            )
            try:
                return await self._inner.handle_async_request(pinned_request)
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                last_error = exc
                continue
        raise AddressError("unreachable", type(last_error).__name__ if last_error else "")

    async def aclose(self) -> None:
        await self._inner.aclose()


class _DeadlineStream(httpx.AsyncByteStream):
    """Keep the request's one deadline while its response body is read."""

    def __init__(self, stream: httpx.AsyncByteStream, deadline: float, request: httpx.Request):
        self._stream = stream
        self._deadline = deadline
        self._request = request

    async def __aiter__(self):
        try:
            async with asyncio.timeout_at(self._deadline):
                async for chunk in self._stream:
                    yield chunk
        except TimeoutError as exc:
            raise httpx.ReadTimeout(
                "The request exceeded its total timeout.", request=self._request,
            ) from exc

    async def aclose(self) -> None:
        await self._stream.aclose()


class _DeadlineTransport(httpx.AsyncBaseTransport):
    """Apply one wall-clock allowance to response headers and body together."""

    def __init__(self, transport: httpx.AsyncBaseTransport, timeout: float):
        self._transport = transport
        self._timeout = timeout

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        deadline = asyncio.get_running_loop().time() + self._timeout
        try:
            async with asyncio.timeout_at(deadline):
                response = await self._transport.handle_async_request(request)
        except TimeoutError as exc:
            raise httpx.ReadTimeout(
                "The request exceeded its total timeout.", request=request,
            ) from exc
        response.stream = _DeadlineStream(response.stream, deadline, request)
        return response

    async def aclose(self) -> None:
        await self._transport.aclose()


def client_for(
    *,
    timeout: float = DEFAULT_TIMEOUT,
    denied_hosts: frozenset[str] = frozenset(),
    headers: dict[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    allowed_hosts: frozenset[str] = frozenset(),
    exact_hosts: frozenset[str] = frozenset(),
) -> httpx.AsyncClient:
    """An HTTP client that can only reach checked public https hosts.

    ``allowed_hosts``, when given, is the only set of hosts it may reach.
    ``transport`` is for tests only (an in-process fake server); production
    callers never pass it.
    """
    request_headers = httpx.Headers(headers or {})
    request_headers["Accept-Encoding"] = "identity"
    guarded_transport = transport or PinnedTransport(
        denied_hosts=denied_hosts, allowed_hosts=allowed_hosts, exact_hosts=exact_hosts,
    )
    return httpx.AsyncClient(
        transport=_DeadlineTransport(guarded_transport, timeout),
        timeout=httpx.Timeout(timeout, connect=PROBE_TIMEOUT),
        follow_redirects=False,
        trust_env=False,
        headers=request_headers,
    )


async def read_capped(response: httpx.Response, max_bytes: int) -> bytes:
    """Read raw response bytes, refusing encoding or more than ``max_bytes``."""
    if "content-encoding" in response.headers:
        raise AddressError("too_large")
    if getattr(response, "is_stream_consumed", False):
        body = response.content
        if len(body) > max_bytes:
            raise AddressError("too_large")
        return body
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_raw():
        size += len(chunk)
        if size > max_bytes:
            raise AddressError("too_large")
        chunks.append(chunk)
    return b"".join(chunks)
