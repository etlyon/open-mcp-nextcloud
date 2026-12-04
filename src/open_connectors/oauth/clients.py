"""Who is asking: the assistant (OAuth client) behind a sign-in.

Two ways an assistant identifies itself:

* **Client ID Metadata Document (CIMD)**: its ``client_id`` is an https URL of
  a JSON document it publishes. Its host is verifiable, so the "Allow?" screen
  can name it plainly when the operator lists that host.
* **Dynamic Client Registration (DCR, RFC 7591)**: it registered itself here.
  Its ``client_name`` is self-chosen, so it is shown as *not verified* unless
  the exact return address is one the operator lists for a known assistant.

Return addresses (redirect URIs) always match exactly. The only exception is
a native app's loopback address (``http://localhost`` / ``127.0.0.1`` /
``[::1]``), where the port is ignored, as RFC 8252 requires.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import SplitResult, urlsplit

import httpx

from open_connectors import net
from open_connectors.config import Assistant, Settings
from open_connectors.store import Store, StoreError

CIMD_TTL = 60 * 60
CIMD_MAX_BYTES = 16 * 1024
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")


# Only what a web address may hold (RFC 3986), and a host that is a plain name or an IPv6 address: a browser and
# urlsplit must never read two different hosts in one address.
_ADDRESS = re.compile(r"[A-Za-z0-9\-._~:/?#\[\]@!$&'()+,;=%]+")
_HOST = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*|\[[0-9A-Fa-f:.]+\])(?::[0-9]{1,5})?")
_SCHEME = re.compile(r"[a-z][a-z0-9+.-]*")
NAME_LENGTH = 40


class ClientError(Exception):
    def __init__(self, code: str, description: str):
        super().__init__(description)
        self.code = code
        self.description = description


class TransientFetch(ClientError):
    """The assistant's site did not answer: a network failure, 429 or 5xx. A stored copy may still be used."""


_REFRESHES: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class ClientInfo:
    client_id: str
    kind: str                       # 'cimd' | 'dcr'
    redirect_uris: tuple[str, ...]
    client_name: str
    application_type: str           # 'web' | 'native'
    auth_method: str                # 'none' | 'client_secret_post' | 'client_secret_basic'
    secret_hash: str | None = None


def _plain(uri: str) -> SplitResult | None:
    """The parts of an address that can be read in one way only, or None."""
    if not _ADDRESS.fullmatch(uri) or not uri.partition(":")[2]:
        return None
    try:
        parts = urlsplit(uri)
        parts.port
    except ValueError:
        return None
    if not _SCHEME.fullmatch(uri.partition(":")[0].lower()):
        return None
    if parts.scheme in ("http", "https") and not (uri.partition(":")[2].startswith("//") and _HOST.fullmatch(parts.netloc)):
        return None
    if "@" in parts.netloc:
        return None
    return parts


def is_loopback(uri: str) -> bool:
    parts = _plain(uri)
    return parts is not None and parts.scheme == "http" and (parts.hostname or "") in LOOPBACK_HOSTS


def _same_loopback(a: str, b: str) -> bool:
    if not (is_loopback(a) and is_loopback(b)):
        return False
    pa, pb = urlsplit(a), urlsplit(b)
    return pa.hostname == pb.hostname and pa.path == pb.path and pa.query == pb.query


def return_name(uri: str) -> str:
    """What decides who gets the code, for the page: the host of a web address, else the scheme."""
    parts = _plain(uri)
    if parts is None:
        return "?"
    return parts.netloc.lower() if parts.scheme in ("http", "https") else f"{parts.scheme}:"


def csp_source(uri: str) -> str:
    """The same, as a source of a Content-Security-Policy."""
    parts = _plain(uri)
    if parts is None:
        return ""
    return f"{parts.scheme}://{parts.netloc.lower()}" if parts.scheme in ("http", "https") else f"{parts.scheme}:"


def plain_name(value: object) -> str:
    """An assistant's self-chosen name: short, printable, and without the quotation marks the page puts around it."""
    name = "".join(ch for ch in str(value or "")[:400] if ch.isprintable() and ch not in "\"“”„«»")
    return name.strip()[:NAME_LENGTH].strip()


def redirect_allowed(client: ClientInfo, redirect_uri: str) -> bool:
    if "#" in redirect_uri or _plain(redirect_uri) is None:
        return False
    for registered in client.redirect_uris:
        if redirect_uri == registered:
            return True
        if client.application_type == "native" and _same_loopback(redirect_uri, registered):
            return True
    return False


def application_type_of(uris: list[str]) -> str:
    """The type of a registration that does not say it: native when every address is one only a local app can have."""
    return "native" if uris and all(_redirect_kind(uri) == "native" for uri in uris) else "web"


def validate_redirect_uri(uri: str, application_type: str) -> str:
    parts = _plain(uri)
    if parts is None or not parts.scheme or "*" in uri or "#" in uri:
        raise ClientError("invalid_redirect_uri", "redirect URIs must be exact, without wildcard, fragment or user info")
    if parts.scheme == "https" and parts.hostname:
        return uri
    if is_loopback(uri) and application_type == "native":
        return uri
    if parts.scheme not in ("http", "https", "javascript", "data", "file") and application_type == "native" and "." in parts.scheme:
        return uri   # private-use URI scheme of a native app (RFC 8252 §7.1), e.g. com.example.app:/cb
    raise ClientError("invalid_redirect_uri", "redirect URIs must use https (or loopback http for native apps)")


def _redirect_kind(uri: str) -> str:
    """``web`` for an exact https URI, ``native`` for loopback http or a private-use scheme."""
    parts = _plain(uri)
    if parts is None or not parts.scheme or "*" in uri or "#" in uri:
        raise ClientError("invalid_redirect_uri", "redirect URIs must be exact, without wildcard, fragment or user info")
    if parts.scheme == "https" and parts.hostname:
        return "web"
    if is_loopback(uri):
        return "native"
    if parts.scheme not in ("http", "https", "javascript", "data", "file") and "." in parts.scheme:
        return "native"
    raise ClientError("invalid_redirect_uri", "redirect URIs must use https (or loopback http for native apps)")


def cimd_client_redirects(uris: list[str]) -> tuple[tuple[str, ...], str]:
    """Validate every CIMD redirect. Port-ignoring native mode only when every URI is native.

    A document that mixes https with loopback stays ``web``, so one loopback address
    cannot make every other redirect ignore its port. One bad URI rejects the document.
    """
    kinds = [_redirect_kind(uri) for uri in uris]
    application_type = "native" if kinds and all(kind == "native" for kind in kinds) else "web"
    return tuple(uris), application_type


def known_assistant(settings: Settings, client: ClientInfo, redirect_uri: str) -> Assistant | None:
    """The operator-listed assistant this sign-in verifiably comes from, if any.

    A CIMD host matches a listed host by equality only. ``evil.claude.ai`` is not ``claude.ai``.
    """
    if client.kind == "cimd":
        parts = _plain(client.client_id)
        host = (parts.hostname or "").lower() if parts is not None else ""
        for assistant in settings.assistants:
            if host and any(host == h for h in assistant.cimd_hosts):
                if is_loopback(redirect_uri) and not assistant.loopback:
                    continue
                return assistant
        return None
    for assistant in settings.assistants:
        if redirect_uri in assistant.redirect_uris:
            return assistant
    return None


def client_is_listed(settings: Settings, client: ClientInfo) -> bool:
    """Whether this client is still an assistant the operator lists.

    A metadata document matches its host. A registration matches when one of its return addresses is listed.
    The loopback consent exception is only for a new sign-in; a connection already made stays listed by its host.
    """
    if client.kind == "cimd":
        parts = _plain(client.client_id)
        host = (parts.hostname or "").lower() if parts is not None else ""
        return bool(host and any(host == listed for assistant in settings.assistants for listed in assistant.cimd_hosts))
    listed = {uri for assistant in settings.assistants for uri in assistant.redirect_uris}
    return any(uri in listed for uri in client.redirect_uris)


def connection_is_listed(settings: Settings, client: ClientInfo, return_uri: str) -> bool:
    """Whether this existing connection is still an assistant the operator lists.

    A registration is kept or stopped by the return address its sign-in used.
    A connection stored before that address was kept falls back to the client.
    A metadata document stays listed by its host.
    """
    if client.kind == "cimd" or not return_uri:
        return client_is_listed(settings, client)
    return known_assistant(settings, client, return_uri) is not None


def _auth_methods(doc: dict[str, Any]) -> list[str]:
    methods: list[str] = []
    single = doc.get("token_endpoint_auth_method")
    if isinstance(single, str):
        methods.append(single)
    plural = doc.get("token_endpoint_auth_methods_supported")
    if isinstance(plural, list):
        methods.extend(m for m in plural if isinstance(m, str))
    return methods or ["none"]


def is_cimd_client_id(client_id: str) -> bool:
    parts = _plain(client_id)
    return parts is not None and parts.scheme == "https" and parts.path not in ("", "/") and "#" not in client_id


def cimd_host_listed(settings: Settings, client_id: str) -> bool:
    """Whether a metadata-document address names an operator-listed assistant host."""
    parts = _plain(client_id)
    host = (parts.hostname or "").lower() if parts is not None else ""
    return bool(host and any(host == listed for assistant in settings.assistants for listed in assistant.cimd_hosts))


async def _fetch_cimd(client_id: str, settings: Settings) -> dict[str, Any]:
    try:
        async with net.client_for(timeout=net.PROBE_TIMEOUT, denied_hosts=settings.denied_hosts,
                                  headers={"Accept": "application/json"}) as client:
            async with client.stream("GET", client_id) as response:
                if response.status_code == 429 or response.status_code >= 500:
                    raise TransientFetch("invalid_client", "the client metadata document could not be fetched")
                if response.status_code != 200:
                    raise ClientError("invalid_client", "the client metadata document could not be fetched")
                body = await net.read_capped(response, CIMD_MAX_BYTES)
    except TransientFetch:
        raise
    except ClientError:
        raise
    except httpx.TransportError:
        raise TransientFetch("invalid_client", "the client metadata document could not be fetched") from None
    except (net.AddressError, httpx.InvalidURL, httpx.DecodingError,
            UnicodeError, ValueError, TypeError, RecursionError):
        raise ClientError("invalid_client", "the client metadata document could not be fetched") from None
    try:
        doc = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ClientError("invalid_client", "the client metadata document is not JSON") from None
    if not isinstance(doc, dict) or doc.get("client_id") != client_id:
        raise ClientError("invalid_client", "the client metadata document does not name itself")
    return doc


async def _refresh_stored(client_id: str, store: Store, settings: Settings) -> None:
    """Try the same fetch again after the answer. A failure leaves the stored copy as it is."""
    try:
        doc = await _fetch_cimd(client_id, settings)
        store.save_client(client_id, "cimd", {**doc, "_fetched": time.time()})
    except (ClientError, StoreError):
        return


def _refresh_later(client_id: str, store: Store, settings: Settings) -> None:
    task = asyncio.get_running_loop().create_task(_refresh_stored(client_id, store, settings))
    _REFRESHES.add(task)
    task.add_done_callback(_REFRESHES.discard)


async def load_client(client_id: str, store: Store, settings: Settings, *, fetch_missing: bool = True) -> ClientInfo:
    if not client_id or len(client_id) > 2048:
        raise ClientError("invalid_client", "unknown client")
    if is_cimd_client_id(client_id):
        cached = store.get_client(client_id)
        stored = cached[1] if cached and cached[0] == "cimd" else None
        fresh = stored is not None and time.time() - float(stored.get("_fetched", 0)) < CIMD_TTL
        doc: dict[str, Any] | None = None
        fetched = False
        if stored is not None and (not fetch_missing or fresh):
            doc = stored
        elif not fetch_missing:
            raise ClientError("invalid_client", "unknown client")
        else:
            try:
                doc = await _fetch_cimd(client_id, settings)
                doc = {**doc, "_fetched": time.time()}
                fetched = True
            except TransientFetch:
                if stored is None:
                    raise
                doc = stored
                _refresh_later(client_id, store, settings)
        methods = _auth_methods(doc)
        if "none" not in methods:
            raise ClientError("invalid_client", "this connector accepts metadata-document clients as public clients only")
        uris = doc.get("redirect_uris")
        if not isinstance(uris, list) or not all(isinstance(u, str) for u in uris) or not uris:
            raise ClientError("invalid_client", "the client metadata document has no redirect URIs")
        checked, app_type = cimd_client_redirects(list(uris))
        if fetched:
            try:
                store.save_client(client_id, "cimd", doc)
            except StoreError:
                raise ClientError("invalid_client", "the client metadata document could not be stored") from None
        return ClientInfo(client_id=client_id, kind="cimd", redirect_uris=checked,
                          client_name=plain_name(doc.get("client_name")) or str(urlsplit(client_id).hostname),
                          application_type=app_type, auth_method="none")
    cached = store.get_client(client_id)
    if not cached or cached[0] != "dcr":
        raise ClientError("invalid_client", "unknown client")
    meta = cached[1]
    return ClientInfo(client_id=client_id, kind="dcr", redirect_uris=tuple(meta.get("redirect_uris", [])),
                      client_name=str(meta.get("client_name") or "Unnamed assistant"),
                      application_type=str(meta.get("application_type") or "web"),
                      auth_method=str(meta.get("token_endpoint_auth_method") or "none"),
                      secret_hash=cached[2])
