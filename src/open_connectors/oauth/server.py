"""The sign-in server (OAuth 2.1 authorization server) and the gate in front of the tools.

One process serves one app on one host. Addresses:

* ``/mcp``                    the connector; the person types their server on the page
* ``/<server-host>/mcp``      the connector for one named server (not for an app with no
                              server to pick, adapter ``NO_ADDRESS``: there only ``/mcp``)
* ``/.well-known/...``        discovery (RFC 8414, RFC 9728)
* ``/register``               dynamic client registration (RFC 7591)
* ``/authorize``              start of a sign-in → the pages under ``/connect/``
* ``/token``, ``/revoke``     tokens (PKCE S256, refresh rotation) and revocation (RFC 7009)

Every authorization response carries ``iss`` (RFC 9207). Every issued token is
bound to exactly one connection and one resource address.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import time
from collections import deque
from functools import wraps
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode, urlsplit, urlunsplit, parse_qsl

import httpx
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from open_connectors import net
from open_connectors.config import Settings
from open_connectors.oauth import clients as client_registry
from open_connectors.pages import flow as pages
from open_connectors.store import Connection, Store, StoreError, digest

LOG = logging.getLogger("open_connectors.oauth")
CURRENT: contextvars.ContextVar[Connection | None] = contextvars.ContextVar("open_connectors_connection", default=None)
MAX_KEY_ATTEMPTS = 5
# A sign-in that happens in the app itself (adapter ``LOGIN_FLOW``): the waiting page
# refreshes itself; each refresh asks the app at most once per POLL_SECONDS per sign-in. The sign-ins
# waiting on one server share POLL_PER_HOST asks a minute FAIRLY: each one asks every
# max(POLL_SECONDS, 60 * waiting / POLL_PER_HOST) seconds, so many sign-ins slow every one of them down
# equally and none is starved. A sign-in counts as waiting while its page refreshed in the last
# WAITING_SECONDS. Starts have no shared per-server budget that others could use up: one sign-in may
# start at most MAX_LOGIN_STARTS login flows (then the paste fallback stays open), each visitor a few
# per 10 minutes, under the cap on open sign-ins.
POLL_SECONDS = 2.0
POLL_PER_HOST = 120
WAITING_SECONDS = 30.0
MAX_LOGIN_STARTS = 3
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
}
MAX_REQUEST_BODY_BYTES = 64 * 1024
FORM_CONTENT_TYPE = "application/x-www-form-urlencoded"


class RequestBodyRefused(ValueError):
    def __init__(self, status_code: int):
        super().__init__(str(status_code))
        self.status_code = status_code


def _content_type_is(request: Request, expected: str) -> bool:
    parts = [part.strip() for part in request.headers.get("content-type", "").split(";")]
    if not parts or parts[0].lower() != expected:
        return False
    for parameter in parts[1:]:
        name, separator, value = parameter.partition("=")
        if (not separator or name.strip().lower() != "charset"
                or value.strip().strip('"').lower() not in {"utf-8", "utf8"}):
            return False
    return True


async def _request_body(request: Request, content_type: str) -> bytes:
    if not _content_type_is(request, content_type):
        raise RequestBodyRefused(415)
    declared = request.headers.get("content-length")
    if declared:
        try:
            size = int(declared)
        except ValueError:
            raise RequestBodyRefused(400) from None
        if size < 0:
            raise RequestBodyRefused(400)
        if size > MAX_REQUEST_BODY_BYTES:
            raise RequestBodyRefused(413)
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > MAX_REQUEST_BODY_BYTES:
            raise RequestBodyRefused(413)
        chunks.append(chunk)
    return b"".join(chunks)


async def _form_body(request: Request) -> dict[str, str]:
    try:
        text = (await _request_body(request, FORM_CONTENT_TYPE)).decode("utf-8")
        return dict(parse_qsl(text, keep_blank_values=True, encoding="utf-8", errors="strict",
                              max_num_fields=100))
    except RequestBodyRefused:
        raise
    except (UnicodeDecodeError, ValueError):
        raise RequestBodyRefused(400) from None


TOOL_SCOPES = ("read", "write", "send", "offline_access")


def narrow_scope(requested: str) -> str:
    """Keep only scopes this connector advertises, in request order.

    An empty query, or ``offline_access`` alone, grants no tool. ``read``, ``write`` and
    ``send`` are never added on the client's behalf.
    """
    kept: list[str] = []
    for part in (requested or "").split():
        if part in TOOL_SCOPES and part not in kept:
            kept.append(part)
    return " ".join(kept)


class RateLimiter:
    """Small in-memory sliding-window limiter.

    One process only: a second worker or another machine does not share the counts.
    """

    def __init__(self, max_keys: int = 10_000) -> None:
        self.max_keys = max_keys
        self._hits: dict[tuple[str, str], deque[tuple[float, object]]] = {}
        self._windows: dict[tuple[str, str], float] = {}
        self._calls = 0

    def reserve(self, bucket: str, key: str, limit: int, window: float) -> object | None:
        now = time.monotonic()
        self._calls += 1
        if self._calls % 256 == 0:
            self.sweep(now)
        name = (bucket, key)
        self._prune(name, now, window)
        if name not in self._hits:
            if len(self._hits) >= self.max_keys:
                self.sweep(now)
            if len(self._hits) >= self.max_keys:
                return None
            self._hits[name] = deque()
            self._windows[name] = window
        q = self._hits[name]
        if len(q) >= limit:
            return None
        reservation = object()
        q.append((now, reservation))
        return reservation

    def allow(self, bucket: str, key: str, limit: int, window: float) -> bool:
        return self.reserve(bucket, key, limit, window) is not None

    def release(self, bucket: str, key: str, reservation: object) -> None:
        name = (bucket, key)
        q = self._hits.get(name)
        if q is None:
            return
        for hit in q:
            if hit[1] is reservation:
                q.remove(hit)
                break
        if not q:
            self._hits.pop(name, None)
            self._windows.pop(name, None)

    def _prune(self, name: tuple[str, str], now: float, window: float) -> None:
        q = self._hits.get(name)
        if q is None:
            return
        while q and now - q[0][0] > window:
            q.popleft()
        if not q:
            self._hits.pop(name, None)
            self._windows.pop(name, None)

    def sweep(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        for name in list(self._hits):
            self._prune(name, now, self._windows[name])


def client_ip(request: Request) -> str:
    # Never read X-Forwarded-For here: its first entry is whatever the visitor sent (most proxies
    # append). The server's proxy-header handling (--forwarded-allow-ips) has already replaced
    # request.client with the last address before the trusted proxies, which is the visitor.
    address = (request.client.host if request.client else "") or "-"
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return address
    if parsed.version == 6:
        return str(ipaddress.ip_network((parsed, 64), strict=False))
    return str(parsed)


# RFC 7636: a code verifier is 43 to 128 unreserved characters. The S256 challenge is the same set.
_PKCE_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~")


def _pkce_piece(value: str) -> bool:
    return 43 <= len(value) <= 128 and all(character in _PKCE_ALPHABET for character in value)


def _b64url_sha256(value: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(value.encode("ascii")).digest()).rstrip(b"=").decode("ascii")


def _text_equal(left: object, right: object) -> bool:
    """Constant-time equality for protocol text; malformed Unicode is never equal."""
    try:
        return hmac.compare_digest(str(left), str(right))
    except (TypeError, UnicodeError):
        return False


def _with_params(uri: str, params: dict[str, str | None]) -> str:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True) + [(k, v) for k, v in params.items() if v is not None]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), ""))


def _origin(uri: str) -> str:
    return client_registry.csp_source(uri)


class _Granted:
    """The login name a login flow granted, for ``secret()`` when the identity check failed."""

    def __init__(self, login_name: str):
        self.login_name = login_name


class AuthServer:
    CANCEL_RETRY_SECONDS = 60

    def __init__(self, settings: Settings, store: Store, app: Any):
        """``app`` is the app adapter: ``.NAME``, ``.check_address``, ``.identify``, ``.open_url``, ``.remote_user``, ``.display``.

        Optional: ``LOGIN_FLOW`` with ``.start_login``, ``.poll_login``, ``.login_url`` and ``LOGIN_FLOW_SECONDS``
        (the sign-in happens in the app itself, a pasted secret is the fallback); ``EXTRA_FIELD`` (the name of the
        key step's second box, default ``database``); ``async on_disconnect(server_url, secret, *, denied_hosts)``
        (called when a connection is revoked or its code exchange is refused, and when a sign-in is cancelled,
        changed or finished by a paste after the app granted a secret: always on the server that granted it);
        ``NO_ADDRESS`` with ``SERVER_URL`` (an app that works by account: no address step, the sign-in starts at
        the key step on that one server, and there is nothing to change; then no ``check_address``);
        ``connection_allowed(connection)`` (False stops a stored connection at once, e.g. the operator's list changed).
        """
        self.s = settings
        self.store = store
        self.app = app
        self.limits = RateLimiter()
        self._waiting: dict[str, dict[str, float]] = {}     # server host -> {sign-in: last refresh}
        self._polls_in_flight: set[str] = set()
        self._cancelling: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._cancelled: dict[str, tuple[float, dict[str, Any]]] = {}

    # ------------------------------------------------------------------ resources
    def parse_resource(self, resource: str) -> tuple[bool, str | None]:
        """(valid, fixed_server_host) for one of our resource addresses."""
        base = self.s.public_url
        if resource == f"{base}/mcp":
            return True, None
        if self._no_address():
            return False, None              # no server to pick: never /<host>/mcp
        if resource.startswith(base + "/") and resource.endswith("/mcp"):
            middle = resource[len(base) + 1:-len("/mcp")]
            if middle and "/" not in middle:
                try:
                    origin = net.normalize_address(middle)
                except net.AddressError:
                    return False, None
                if origin.base_path == "" and origin.host == middle.lower():
                    return True, origin.host
        return False, None

    def resource_for_path(self, path: str) -> str | None:
        resource = self.s.public_url + path
        ok, _ = self.parse_resource(resource)
        return resource if ok else None

    # ------------------------------------------------------------------ discovery
    def as_metadata(self) -> dict[str, Any]:
        base = self.s.public_url
        return {
            "issuer": self.s.issuer,
            "authorization_endpoint": f"{base}/authorize",
            "token_endpoint": f"{base}/token",
            "registration_endpoint": f"{base}/register",
            "revocation_endpoint": f"{base}/revoke",
            "response_types_supported": ["code"],
            "response_modes_supported": ["query"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "revocation_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "client_id_metadata_document_supported": True,
            "authorization_response_iss_parameter_supported": True,
            "scopes_supported": ["read", "write", "send", "offline_access"],
            "service_documentation": self.s.source_url,
        }

    async def as_metadata_route(self, request: Request) -> Response:
        return JSONResponse(self.as_metadata(), headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300"})

    async def prm_route(self, request: Request) -> Response:
        tail = request.path_params.get("rest", "")
        resource = self.resource_for_path("/" + tail) if tail else f"{self.s.public_url}/mcp"
        if not resource:
            return JSONResponse({"error": "not_found"}, status_code=404)
        return JSONResponse({
            "resource": resource,
            "authorization_servers": [self.s.issuer],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["read", "write", "send", "offline_access"],
            "resource_name": pages.APP_NAMES.get(self.app.NAME, self.app.NAME),
            "resource_documentation": self.s.source_url,
        }, headers={"Access-Control-Allow-Origin": "*", "Cache-Control": "max-age=300"})

    # ------------------------------------------------------------------ registration (RFC 7591)
    async def register(self, request: Request) -> Response:
        ip = client_ip(request)
        reservation = self.limits.reserve("register", ip, 20, 3600)
        if reservation is None:
            return JSONResponse({"error": "temporarily_unavailable"}, status_code=429,
                                headers={"Retry-After": "3600"})
        try:
            raw_body = await _request_body(request, "application/json")
            body = json.loads(raw_body.decode("utf-8"))
        except RequestBodyRefused as exc:
            return self._reg_error("invalid_client_metadata", "body was refused", exc.status_code)
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self._reg_error("invalid_client_metadata", "body must be JSON")
        if not isinstance(body, dict):
            return self._reg_error("invalid_client_metadata", "body must be a JSON object")
        uris = body.get("redirect_uris")
        if not isinstance(uris, list) or not uris or len(uris) > 10 or not all(isinstance(u, str) and len(u) < 2000 for u in uris):
            return self._reg_error("invalid_redirect_uri", "redirect_uris must be a list of URIs")
        try:
            app_type = str(body.get("application_type") or client_registry.application_type_of(uris))
            if app_type not in ("web", "native"):
                return self._reg_error("invalid_client_metadata", "application_type must be web or native")
            uris = [client_registry.validate_redirect_uri(u, app_type) for u in uris]
        except client_registry.ClientError as exc:
            return self._reg_error(exc.code, exc.description)
        if not self.s.other_assistants:
            known = {u for a in self.s.assistants for u in a.redirect_uris}
            if not all(u in known for u in uris):
                return self._reg_error("invalid_redirect_uri", "this connector accepts only the assistants its operator lists")
        method = str(body.get("token_endpoint_auth_method") or "client_secret_basic")
        if method not in ("none", "client_secret_post", "client_secret_basic"):
            return self._reg_error("invalid_client_metadata", "unsupported token_endpoint_auth_method")
        grants = body.get("grant_types") or ["authorization_code"]
        if not isinstance(grants, list) or not all(g in ("authorization_code", "refresh_token") for g in grants):
            return self._reg_error("invalid_client_metadata", "unsupported grant_types")
        responses = body.get("response_types") or ["code"]
        if responses != ["code"]:
            return self._reg_error("invalid_client_metadata", "response_types must be [\"code\"]")
        name = client_registry.plain_name(body.get("client_name"))
        client_id = "dcr-" + secrets.token_urlsafe(18)
        secret = secrets.token_urlsafe(32) if method != "none" else None
        meta = {"redirect_uris": uris, "client_name": name, "application_type": app_type,
                "token_endpoint_auth_method": method, "grant_types": grants, "response_types": ["code"]}
        try:
            self.store.save_client(client_id, "dcr", meta, digest(secret) if secret else None)
        except StoreError:
            answer = self._reg_error("temporarily_unavailable", "client storage is full", 429)
            answer.headers["Retry-After"] = "1200"
            return answer
        out = {"client_id": client_id, "client_id_issued_at": int(time.time()), **meta}
        if secret:
            out.update(client_secret=secret, client_secret_expires_at=0)
        self.limits.release("register", ip, reservation)
        return JSONResponse(out, status_code=201, headers={"Cache-Control": "no-store"})

    @staticmethod
    def _reg_error(code: str, description: str, status: int = 400) -> Response:
        return JSONResponse({"error": code, "error_description": description}, status_code=status)

    # ------------------------------------------------------------------ authorize
    def _error_page(self, request: Request, code: str, status: int = 400) -> Response:
        lang = pages.pick_language(request.headers.get("accept-language"))
        body = pages.error_page(lang=lang, app=self.app.NAME,
                                message=pages.error_text(code, lang, self.app.NAME), source_url=self.s.source_url)
        return HTMLResponse(body, status_code=status, headers={**SECURITY_HEADERS, "Content-Security-Policy": self._csp()})

    def _csp(self, form_target: str | None = None) -> str:
        form = "'self'" + (f" {form_target}" if form_target else "")
        return (f"default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self'; font-src 'self'; "
                f"form-action {form}; frame-ancestors 'none'; base-uri 'none'")

    def _client_redirect(self, uri: str, params: dict[str, str | None]) -> Response:
        return RedirectResponse(_with_params(uri, {**params, "iss": self.s.issuer}), status_code=303,
                                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})

    async def authorize(self, request: Request) -> Response:
        q = request.query_params
        ip = client_ip(request)
        reservation = self.limits.reserve("authorize", ip, 60, 3600)
        if reservation is None:
            answer = self._error_page(request, "too_many", 429)
            answer.headers["Retry-After"] = "3600"
            return answer
        client_id = q.get("client_id", "")
        redirect_uri = q.get("redirect_uri", "")
        if (not self.s.other_assistants and client_registry.is_cimd_client_id(client_id)
                and not client_registry.cimd_host_listed(self.s, client_id)):
            return self._error_page(request, "not_allowed", 403)
        try:
            client = await client_registry.load_client(client_id, self.store, self.s)
        except client_registry.ClientError:
            return self._error_page(request, "bad_request")
        if not redirect_uri and len(client.redirect_uris) == 1:
            redirect_uri = client.redirect_uris[0]
        if not client_registry.redirect_allowed(client, redirect_uri):
            return self._error_page(request, "bad_request")
        # From here on, errors go back to the assistant only when this return address is one it lists.
        # A document on a known host, or a registration, must not send people on to some other address.
        state = q.get("state")
        assistant = client_registry.known_assistant(self.s, client, redirect_uri)
        if assistant is None and not self.s.other_assistants:
            return self._error_page(request, "not_allowed", 403)
        listed_return = assistant is not None and (
            redirect_uri in assistant.redirect_uris
            or (assistant.loopback and client_registry.is_loopback(redirect_uri))
        )

        def refuse(error: str, description: str | None = None) -> Response:
            if not listed_return:
                return self._error_page(request, "bad_request")
            return self._client_redirect(redirect_uri, {"error": error, "error_description": description, "state": state})

        if q.get("response_type") != "code":
            return refuse("unsupported_response_type")
        challenge, method = q.get("code_challenge", ""), q.get("code_challenge_method", "")
        if method != "S256" or not _pkce_piece(challenge):
            return refuse("invalid_request", "PKCE S256 is required")
        resource = q.get("resource") or f"{self.s.public_url}/mcp"
        valid, fixed_host = self.parse_resource(resource)
        if not valid:
            return refuse("invalid_target")
        cookie_key = secrets.token_urlsafe(32)
        flow = {
            "client_id": client.client_id, "redirect_uri": redirect_uri, "state": state, "code_challenge": challenge,
            "resource": resource, "scope": narrow_scope(q.get("scope", "")), "fixed_host": fixed_host,
            "verified_name": assistant.name if assistant else None, "claimed_name": client.client_name,
            "document_host": (urlsplit(client.client_id).hostname or "").lower() if client.kind == "cimd" else "",
            "return_host": client_registry.return_name(redirect_uri),
            "csrf": secrets.token_urlsafe(24), "cookie_check": digest(cookie_key), "step": "server", "attempts": 0,
        }
        if self._no_address():
            # No server to pick: the sign-in starts at the key step, on the app's one server.
            flow.update(step="key", server_url=self.app.SERVER_URL, server_host=urlsplit(self.app.SERVER_URL).hostname or "")
        try:
            flow_id = self.store.new_flow(flow, max_open_flows=self.s.max_open_flows)
        except StoreError:
            return self._error_page(request, "busy", 503)
        self.limits.release("authorize", ip, reservation)
        response = RedirectResponse(f"/connect/{flow_id}", status_code=302, headers={"Cache-Control": "no-store"})
        response.set_cookie(self._cookie_name(flow_id), cookie_key, max_age=20 * 60, path="/", secure=True,
                            httponly=True, samesite="lax")
        return response

    @staticmethod
    def _cookie_name(flow_id: str) -> str:
        return "__Host-oc-" + hashlib.sha256(flow_id.encode()).hexdigest()[:16]

    # ------------------------------------------------------------------ the pages
    def _load_flow(self, request: Request, *, allow_cancelled: bool = False) -> tuple[str, dict[str, Any], str] | Response:
        flow_id = request.path_params["flow_id"]
        if not allow_cancelled and flow_id in self._cancelling:
            return self._error_page(request, "expired", 400)
        flow = self.store.get_flow(flow_id)
        retry = self._cancel_receipt(flow_id) if allow_cancelled and flow is None else None
        if retry is not None:
            flow = retry
        cookie_key = request.cookies.get(self._cookie_name(flow_id), "")
        if not flow or not cookie_key or not hmac.compare_digest(flow.get("cookie_check", ""), digest(cookie_key)):
            return self._error_page(request, "expired", 400)
        if retry is None:
            self.store.touch_flow(flow_id)
            flow["_touched"] = True
        return flow_id, flow, cookie_key

    async def _checked_post(self, request: Request, *, allow_cancelled: bool = False) -> tuple[str, dict[str, Any], str, Any] | Response:
        site = request.headers.get("sec-fetch-site")
        if site not in (None, "same-origin"):
            return self._error_page(request, "bad_request", 403)
        loaded = self._load_flow(request, allow_cancelled=allow_cancelled)
        if isinstance(loaded, Response):
            return loaded
        flow_id, flow, cookie_key = loaded
        try:
            form = await _form_body(request)
        except RequestBodyRefused as exc:
            return self._error_page(request, "bad_request", exc.status_code)
        if not _text_equal(form.get("csrf", ""), flow.get("csrf", "")):
            return self._error_page(request, "expired", 400)
        return flow_id, flow, cookie_key, form

    def _asking(self, flow: dict[str, Any]) -> pages.Asking:
        return pages.Asking(verified_name=flow.get("verified_name"), claimed_name=flow.get("claimed_name") or "?",
                            return_host=flow.get("return_host") or "?",
                            document_host=flow.get("document_host") or "")

    def _login_flow(self) -> bool:
        return bool(getattr(self.app, "LOGIN_FLOW", False))

    def _no_address(self) -> bool:
        return bool(getattr(self.app, "NO_ADDRESS", False))

    @property
    def _denied(self) -> frozenset[str]:
        return self.s.denied_hosts

    @property
    def _exact(self) -> frozenset[str]:
        """The connector's own host. It stops that name only, not a Nextcloud under the same domain."""
        host = (self.s.public_host or "").lower().rstrip(".")
        return frozenset({host}) if host else frozenset()

    def _render(self, request: Request, flow_id: str, flow: dict[str, Any], error: str = "", value: str = "",
                status: int = 200) -> Response:
        lang = self._lang(request, flow)
        err = pages.error_text(error, lang, self.app.NAME, flow.get("error_detail", "")) if error else ""
        common = dict(lang=lang, app=self.app.NAME, flow_id=flow_id, csrf=flow["csrf"], asking=self._asking(flow),
                      source_url=self.s.source_url)
        # Not now can redirect to the checked callback from any sign-in step.
        form_target = _origin(flow.get("redirect_uri", ""))
        if flow["step"] == "server":
            body = pages.server_page(**common, value=value or "", error=err)
        elif flow["step"] == "key" and flow.get("paste"):
            body = pages.paste_page(**common, host=flow["server_host"], open_url=self.app.open_url(flow["server_url"]),
                                    user=flow.get("user", ""), error=err, can_change=not flow.get("fixed_host"))
        elif flow["step"] == "key":
            login = flow.get("login") or {}
            body = pages.grant_page(**common, host=flow["server_host"], can_change=not flow.get("fixed_host"),
                                    login_url=self.app.login_url(flow["server_url"], login.get("flow_token", "")))
        else:
            ident = flow["identity"]
            who = ident.get("label") or ident.get("name") or "?"
            body = pages.allow_page(**common, host=flow["server_host"], who=who)
        headers = {**SECURITY_HEADERS, "Content-Security-Policy": self._csp(form_target)}
        return HTMLResponse(body, status_code=status, headers=headers)

    @staticmethod
    def _lang(request: Request, flow: dict[str, Any] | None = None) -> str:
        chosen = (flow or {}).get("lang")
        return chosen if chosen in pages.LANGS else pages.pick_language(request.headers.get("accept-language"))

    def _failed(self, request: Request, flow_id: str, flow: dict[str, Any], code: str, status: int = 400) -> Response:
        """Step 4 · Didn't connect: say why, Try again (the same step), Not now."""
        lang = self._lang(request, flow)
        body = pages.failed_page(lang=lang, app=self.app.NAME, flow_id=flow_id, csrf=flow["csrf"], asking=self._asking(flow),
                                 source_url=self.s.source_url, reason=pages.error_text(code, lang, self.app.NAME, flow.get("error_detail", "")),
                                 retry_url=f"/connect/{flow_id}")
        headers = {**SECURITY_HEADERS, "Content-Security-Policy": self._csp(_origin(flow.get("redirect_uri", "")))}
        return HTMLResponse(body, status_code=status, headers=headers)

    async def page(self, request: Request) -> Response:
        loaded = self._load_flow(request)
        if isinstance(loaded, Response):
            return loaded
        flow_id, flow, cookie_key = loaded
        chosen = request.query_params.get("lang")
        if chosen in pages.LANGS and chosen != flow.get("lang"):
            flow["lang"] = chosen
            self.store.update_flow(flow_id, flow)
        if flow["step"] == "server" and flow.get("fixed_host") and flow.get("verified_name") and not flow.get("auto_tried"):
            # A known assistant on a per-server address: the server is known, go straight to the key.
            flow["auto_tried"] = True
            self.store.update_flow(flow_id, flow)
            return await self._check_server(request, flow_id, flow, flow["fixed_host"])
        if flow["step"] == "key" and self._login_flow():
            if request.query_params.get("how") == "paste" and not flow.get("paste"):
                flow["paste"] = True                      # the fallback: paste a user name and app password
                self.store.update_flow(flow_id, flow)
            if not flow.get("paste"):
                return await self._grant_step(request, flow_id, flow, cookie_key)
        return self._render(request, flow_id, flow)

    async def _grant_step(self, request: Request, flow_id: str, flow: dict[str, Any], cookie_key: str) -> Response:
        """The sign-in in the app itself: start its login flow once, then look for the grant on each refresh."""
        host = flow["server_host"]
        login = flow.get("login")
        now = time.time()
        if not login:
            starts = int(flow.get("login_starts", 0))
            if starts >= MAX_LOGIN_STARTS:
                # No more login flows for this sign-in: the paste fallback stays open, with the reason.
                flow["paste"] = True
                self.store.update_flow(flow_id, flow)
                answer = self._render(request, flow_id, flow, error="login_limit", status=429)
                answer.headers["Retry-After"] = "600"
                return answer
            try:
                started = await self.app.start_login(flow["server_url"], denied_hosts=self._denied, exact_hosts=self._exact)
            except (net.AddressError, self.app.CheckError) as exc:
                flow["error_detail"] = getattr(exc, "detail", "") or ""
                self.store.update_flow(flow_id, flow)
                return self._failed(request, flow_id, flow, exc.code)
            current = self.store.get_flow(flow_id)
            if current is None:
                return self._error_page(request, "expired", 400)
            if (current.get("step") != "key" or current.get("server_url") != flow.get("server_url")
                    or current.get("paste") or current.get("login")):
                return self._render(request, flow_id, current)
            flow = current
            starts = int(flow.get("login_starts", 0))
            flow["login"] = {"flow_token": started.flow_token, "started": now, "polled": now, "server": flow["server_url"],
                             "poll": self.store.seal_flow_value(flow_id, cookie_key, {"poll_token": started.poll_token})}
            flow["login_starts"] = starts + 1
            self.store.update_flow(flow_id, flow)
            # The app's login flow lasts as long as a sign-in: keep this sign-in (and its cookie) open with it.
            keep = int(getattr(self.app, "LOGIN_FLOW_SECONDS", 20 * 60)) + 120
            self.store.extend_flow(flow_id, keep)
            response = self._render(request, flow_id, flow)
            response.set_cookie(self._cookie_name(flow_id), cookie_key, max_age=keep, path="/", secure=True,
                                httponly=True, samesite="lax")
            return response
        if flow_id in self._polls_in_flight:
            return self._render(request, flow_id, flow)
        if now - float(login.get("started", 0)) > float(getattr(self.app, "LOGIN_FLOW_SECONDS", 20 * 60)):
            flow["login"] = None                     # Try again starts a new login flow
            self._stop_waiting(host, flow_id)
            self.store.update_flow(flow_id, flow)
            return self._failed(request, flow_id, flow, "login_expired")
        if now - float(login.get("polled", 0)) < self._poll_interval(host, flow_id, now):
            return self._render(request, flow_id, flow)
        login["polled"] = now
        self.store.update_flow(flow_id, flow)
        self._polls_in_flight.add(flow_id)

        def current_waiting_flow() -> dict[str, Any] | None:
            current = self.store.get_flow(flow_id)
            current_login = current.get("login") if current else None
            if (not current or current.get("step") != "key" or not current_login
                    or current.get("server_url") != flow.get("server_url")
                    or current_login.get("poll") != login.get("poll")):
                return None
            return current

        def current_page() -> Response:
            current = self.store.get_flow(flow_id)
            return (self._render(request, flow_id, current) if current
                    else self._error_page(request, "expired", 400))

        try:
            poll_token = self.store.open_flow_value(flow_id, cookie_key, login.get("poll", ""))["poll_token"]
            granted = await self.app.poll_login(flow["server_url"], poll_token, denied_hosts=self._denied, exact_hosts=self._exact)
        except (StoreError, KeyError, net.AddressError, self.app.CheckError) as exc:
            current = current_waiting_flow()
            if current is None:
                return current_page()
            flow = current
            if getattr(exc, "code", "") in ("timeout", "login_wait"):
                return self._render(request, flow_id, flow)
            flow["login"] = None
            self._stop_waiting(host, flow_id)
            flow["error_detail"] = getattr(exc, "detail", "") or ""
            self.store.update_flow(flow_id, flow)
            return self._failed(request, flow_id, flow, getattr(exc, "code", "login_failed"))
        finally:
            self._polls_in_flight.discard(flow_id)
        current = current_waiting_flow()
        if current is None:
            if granted:
                login_name, key = granted
                await self._disconnect(flow["server_url"], self.app.secret(key, _Granted(login_name)))
            return current_page()
        flow = current
        login = flow["login"]
        if granted is None:
            return self._render(request, flow_id, flow)  # still waiting
        login_name, key = granted
        try:
            identity = await self.app.identify(flow["server_url"], key, login_name, denied_hosts=self._denied, exact_hosts=self._exact)
        except Exception as exc:
            current = current_waiting_flow()
            # Granted but unusable: do not leave the new secret alive in the app.
            await self._disconnect(flow["server_url"], self.app.secret(key, _Granted(login_name)))
            if not isinstance(exc, (net.AddressError, self.app.CheckError)):
                raise
            if current is None:
                return current_page()
            current = current_waiting_flow()
            if current is None:
                return current_page()
            flow = current
            flow["login"] = None
            self._stop_waiting(host, flow_id)
            flow["error_detail"] = getattr(exc, "detail", "") or ""
            self.store.update_flow(flow_id, flow)
            return self._failed(request, flow_id, flow, exc.code)
        current = current_waiting_flow()
        if current is None:
            await self._disconnect(flow["server_url"], self.app.secret(key, _Granted(login_name)))
            return current_page()
        flow = current
        flow["login"] = None                         # the app hands its answer out once
        self._stop_waiting(host, flow_id)
        # The app made this secret for us: delete it on cancel, on the server that made it (never another).
        flow.update(granted=True, granted_server=flow["server_url"])
        return self._identified(request, flow_id, flow, cookie_key, key, identity)

    def _poll_interval(self, host: str, flow_id: str, now: float) -> float:
        """Seconds between two asks for this sign-in: its fair share of the server's budget."""
        for name, waiting in list(self._waiting.items()):      # forget sign-ins whose page went away
            for other, last in list(waiting.items()):
                if now - last > WAITING_SECONDS:
                    del waiting[other]
            if not waiting:
                del self._waiting[name]
        seen = self._waiting.setdefault(host, {})
        seen[flow_id] = now
        return max(POLL_SECONDS, 60.0 * len(seen) / POLL_PER_HOST)

    def _stop_waiting(self, host: str, flow_id: str) -> None:
        seen = self._waiting.get(host)
        if seen is not None:
            seen.pop(flow_id, None)
            if not seen:
                self._waiting.pop(host, None)

    async def _drop_pending_login(self, flow_id: str, flow: dict[str, Any], cookie_key: str) -> None:
        """Leaving the app's login flow while it is open (Change, Not now, or a pasted app password instead).

        The app may already have made the secret (the person clicked Grant access a moment ago, before the
        next refresh asked): ask once more, and delete whatever comes back. Never fails the caller.
        """
        login = flow.get("login")
        flow["login"] = None
        if not login or not self._login_flow():
            return
        server_url = login.get("server") or flow.get("server_url", "")
        self._stop_waiting(flow.get("server_host", ""), flow_id)
        try:
            poll_token = self.store.open_flow_value(flow_id, cookie_key, login.get("poll", ""))["poll_token"]
            granted = await self.app.poll_login(server_url, poll_token, denied_hosts=self._denied, exact_hosts=self._exact)
        except Exception as exc:              # leaving goes ahead whatever the app answers
            LOG.info("pending login not collected app=%s error=%s", self.app.NAME, type(exc).__name__)
            return
        if granted:
            login_name, key = granted
            await self._disconnect(server_url, self.app.secret(key, _Granted(login_name)))

    async def _drop_granted(self, flow_id: str, flow: dict[str, Any], cookie_key: str) -> None:
        """Delete a secret the app granted for this sign-in, on the server that granted it, and forget it."""
        granted = None
        if flow.get("granted") and flow.get("granted_server"):
            try:
                granted = self.store.flow_secret(flow_id, cookie_key)
            except StoreError:
                granted = None
        server_url = flow.get("granted_server")
        flow.update(granted=False, granted_server=None)
        if granted and server_url:
            await self._disconnect(server_url, granted)

    async def post_server(self, request: Request) -> Response:
        checked = await self._checked_post(request)
        if isinstance(checked, Response):
            return checked
        flow_id, flow, _, form = checked
        if flow["step"] != "server" or self._no_address():
            return RedirectResponse(f"/connect/{flow_id}", status_code=303)
        flow["address_attempts"] = int(flow.get("address_attempts", 0)) + 1
        self.store.update_flow(flow_id, flow)
        if flow["address_attempts"] > 30:
            answer = self._render(request, flow_id, flow, error="too_many", status=429)
            answer.headers["Retry-After"] = "600"
            return answer
        return await self._check_server(request, flow_id, flow, str(form.get("address", ""))[:300])

    async def _check_server(self, request: Request, flow_id: str, flow: dict[str, Any], typed: str) -> Response:
        try:
            # The operator's list is checked BEFORE any network contact with the typed host.
            checked = net.normalize_address(typed, strip_suffixes=getattr(self.app, "STRIP_SUFFIXES", ()),
                                            root_only=bool(getattr(self.app, "ROOT_ONLY", False)))
            if not self.s.server_allowed(checked.host, return_uri=flow["redirect_uri"]):
                flow["error_detail"] = ""
                return self._render(request, flow_id, flow, error="not_listed", value=typed, status=403)
        except net.AddressError as exc:
            return self._render(request, flow_id, flow, error=exc.code, value=typed, status=400)
        try:
            server = await self.app.check_address(typed, denied_hosts=self._denied, exact_hosts=self._exact)
        except (net.AddressError, self.app.CheckError) as exc:
            flow["error_detail"] = getattr(exc, "detail", "") or ""
            return self._render(request, flow_id, flow, error=exc.code, value=typed, status=400)
        except (httpx.InvalidURL, httpx.DecodingError, UnicodeError, ValueError, TypeError, RecursionError):
            flow["error_detail"] = ""
            return self._render(request, flow_id, flow, error="invalid", value=typed, status=400)
        fixed = flow.get("fixed_host")
        if fixed and server.origin.host != fixed:
            flow["error_detail"] = fixed
            return self._render(request, flow_id, flow, error="wrong_server", value=typed, status=400)
        flow.update(step="key", server_url=server.url, server_host=server.origin.host,
                    online_hint=server.online_hint, server_version=server.version, error_detail="")
        self.store.update_flow(flow_id, flow)
        return RedirectResponse(f"/connect/{flow_id}", status_code=303)

    async def post_key(self, request: Request) -> Response:
        checked = await self._checked_post(request)
        if isinstance(checked, Response):
            return checked
        flow_id, flow, cookie_key, form = checked
        if flow["step"] != "key":
            return RedirectResponse(f"/connect/{flow_id}", status_code=303)
        flow["attempts"] = int(flow.get("attempts", 0)) + 1
        if flow["attempts"] > MAX_KEY_ATTEMPTS:
            self.store.update_flow(flow_id, flow)
            answer = self._failed(request, flow_id, flow, "too_many", status=429)
            answer.headers["Retry-After"] = "600"
            return answer
        key = str(form.get("key", ""))
        extra_field = getattr(self.app, "EXTRA_FIELD", "database")
        database = str(form.get(extra_field, ""))[:255 if extra_field == "user" else 120]
        refused_limit = int(getattr(self.app, "REFUSED_SECRET_LIMIT", 0))
        refused_window = float(getattr(self.app, "REFUSED_SECRET_WINDOW", 600.0))
        refused_bucket = "refused_secret"
        refused_key = str(flow.get("server_host", ""))
        refused_reservation = None
        retain_refusal = False
        if refused_limit:
            refused_reservation = self.limits.reserve(
                refused_bucket, refused_key, refused_limit, refused_window
            )
            if refused_reservation is None:
                self.store.update_flow(flow_id, flow)
                answer = self._failed(request, flow_id, flow, "too_many", status=429)
                answer.headers["Retry-After"] = str(max(1, int(refused_window)))
                return answer
        try:
            identity = await self.app.identify(flow["server_url"], key, database, denied_hosts=self._denied, exact_hosts=self._exact)
        except self.app.CheckError as exc:
            if extra_field == "user":
                flow["user"] = database
            else:
                flow["database"] = database
            flow["error_detail"] = getattr(exc, "detail", "") or ""
            if exc.code == "needs_database":
                flow["ask_database"] = True          # not a failure: one more field on the same step
                self.store.update_flow(flow_id, flow)
                return self._render(request, flow_id, flow, error=exc.code, status=400)
            retain_refusal = exc.code == "password_refused"
            self.store.update_flow(flow_id, flow)
            return self._failed(request, flow_id, flow, exc.code)
        except net.AddressError as exc:
            self.store.update_flow(flow_id, flow)
            return self._failed(request, flow_id, flow, exc.code)
        finally:
            if refused_reservation is not None and not retain_refusal:
                self.limits.release(refused_bucket, refused_key, refused_reservation)
        # Pasted while the app's login flow was still open: a Grant access clicked meanwhile is not needed.
        await self._drop_pending_login(flow_id, flow, cookie_key)
        flow.update(granted=False, granted_server=None)   # a pasted secret is the person's own: never deleted on cancel
        return self._identified(request, flow_id, flow, cookie_key, key, identity)

    def _identified(self, request: Request, flow_id: str, flow: dict[str, Any], cookie_key: str, key: str,
                    identity: Any) -> Response:
        """The person is known: hold the secret for this browser, then "Allow?" (unknown assistant) or connect."""
        self.store.put_flow_secret(flow_id, cookie_key, self.app.secret(key, identity))
        shown = self.app.display(identity)
        flow.update(identity=shown, remote_user=self.app.remote_user(identity), error_detail="")
        if not flow.get("verified_name"):
            flow["step"] = "allow"            # an assistant we do not know: one explicit yes
        else:
            self.store.update_flow(flow_id, flow)
            return self._finish(flow_id, flow, cookie_key, request)   # pressing Connect was the consent
        self.store.update_flow(flow_id, flow)
        return RedirectResponse(f"/connect/{flow_id}", status_code=303)

    async def post_change(self, request: Request) -> Response:
        checked = await self._checked_post(request)
        if isinstance(checked, Response):
            return checked
        flow_id, flow, cookie_key, _ = checked
        # Change is offered on the address and key steps only; a stale page of a later step changes nothing.
        if not flow.get("fixed_host") and flow["step"] in ("server", "key") and not self._no_address():
            await self._drop_pending_login(flow_id, flow, cookie_key)
            await self._drop_granted(flow_id, flow, cookie_key)
            self.store.clear_flow_secret(flow_id)    # nothing found on one server is kept for another
            flow.update(step="server", error_detail="", ask_database=False, login=None, paste=False)
            self.store.update_flow(flow_id, flow)
        return RedirectResponse(f"/connect/{flow_id}", status_code=303)

    async def post_allow(self, request: Request) -> Response:
        checked = await self._checked_post(request)
        if isinstance(checked, Response):
            return checked
        flow_id, flow, cookie_key, _ = checked
        if flow["step"] != "allow":
            return RedirectResponse(f"/connect/{flow_id}", status_code=303)
        return self._finish(flow_id, flow, cookie_key, request)

    def _finish(self, flow_id: str, flow: dict[str, Any], cookie_key: str, request: Request | None = None) -> Response:
        try:
            secret = None if flow_id in self._cancelling else self.store.flow_secret(flow_id, cookie_key)
        except StoreError:
            secret = None
        if not secret:
            return HTMLResponse(pages.error_page(lang="en", app=self.app.NAME, message=pages.error_text("expired", "en", self.app.NAME),
                                                 source_url=self.s.source_url), status_code=400, headers=SECURITY_HEADERS)
        code = self.store.connect(app=self.app.NAME, server=flow["server_url"], remote_user=flow["remote_user"],
                                  client_id=flow["client_id"], resource=flow["resource"], display=flow["identity"],
                                  secret=secret, redirect_uri=flow["redirect_uri"],
                                  code_challenge=flow["code_challenge"], scope=flow.get("scope", ""))
        self.store.end_flow(flow_id)
        back = _with_params(flow["redirect_uri"], {"code": code, "state": flow.get("state", ""), "iss": self.s.issuer})
        lang = self._lang(request, flow) if request is not None else "en"
        who = flow["identity"].get("label") or flow["identity"].get("name") or ""
        body = pages.connected_page(lang=lang, app=self.app.NAME, asking=self._asking(flow), source_url=self.s.source_url,
                                    who=who, back_url=back)
        # Step 3 · Connected: shown for a moment, then back to the assistant with the code.
        response = HTMLResponse(body, headers={**SECURITY_HEADERS, "Content-Security-Policy": self._csp(_origin(flow["redirect_uri"]))})
        response.delete_cookie(self._cookie_name(flow_id), path="/", secure=True, httponly=True, samesite="lax")
        LOG.info("connection created app=%s", self.app.NAME)
        return response

    def _cancel_receipt(self, flow_id: str) -> dict[str, Any] | None:
        now = time.monotonic()
        while self._cancelled:
            oldest = next(iter(self._cancelled))
            if self._cancelled[oldest][0] > now:
                break
            self._cancelled.pop(oldest)
        receipt = self._cancelled.get(flow_id)
        return receipt[1] if receipt else None

    async def _cancel_flow(self, flow_id: str, flow: dict[str, Any], cookie_key: str) -> dict[str, Any]:
        try:
            await self._drop_pending_login(flow_id, flow, cookie_key)
            await self._drop_granted(flow_id, flow, cookie_key)
            self.store.end_flow(flow_id)
            # Retain only the authenticated decline for a retry of this POST.
            self._cancel_receipt(flow_id)
            if len(self._cancelled) >= max(1, self.s.max_open_flows):
                self._cancelled.pop(next(iter(self._cancelled)))
            receipt = {key: flow[key] for key in ("cookie_check", "csrf", "redirect_uri", "state")}
            self._cancelled[flow_id] = (time.monotonic() + self.CANCEL_RETRY_SECONDS, receipt)
            return receipt
        finally:
            self._cancelling.pop(flow_id, None)

    async def post_cancel(self, request: Request) -> Response:
        checked = await self._checked_post(request, allow_cancelled=True)
        if isinstance(checked, Response):
            return checked
        flow_id, _, cookie_key, _ = checked
        receipt = self._cancel_receipt(flow_id)
        if receipt is None:
            pending = self._cancelling.get(flow_id)
            if pending is None:
                flow = self.store.get_flow(flow_id)
                if flow is None:
                    return self._error_page(request, "expired", 400)
                pending = asyncio.create_task(self._cancel_flow(flow_id, flow, cookie_key))
                self._cancelling[flow_id] = pending
            receipt = await asyncio.shield(pending)
        response = self._client_redirect(receipt["redirect_uri"], {"error": "access_denied", "state": receipt["state"]})
        response.set_cookie(self._cookie_name(flow_id), cookie_key, max_age=self.CANCEL_RETRY_SECONDS,
                            path="/", secure=True, httponly=True, samesite="lax")
        return response

    # ------------------------------------------------------------------ the operator's look
    BRAND_TYPES = {".css": "text/css", ".svg": "image/svg+xml", ".png": "image/png", ".woff2": "font/woff2",
                   ".woff": "font/woff", ".txt": "text/plain"}

    async def brand_file(self, request: Request) -> Response:
        """Serve one file of the operator's brand folder (stylesheets, logo, fonts); nothing else."""
        root = self.s.brand_dir
        name = request.path_params.get("name", "")
        if not root or not name or ".." in name.split("/") or name.startswith("/"):
            return Response(status_code=404)
        if any(not character.isprintable() for character in name):
            return Response(status_code=400)
        path = (root / name).resolve()
        kind = self.BRAND_TYPES.get(path.suffix.lower())
        if not kind or not path.is_file() or root.resolve() not in path.parents:
            return Response(status_code=404)
        return Response(path.read_bytes(), media_type=kind,
                        headers={"Cache-Control": "public, max-age=3600", "X-Content-Type-Options": "nosniff"})

    # ------------------------------------------------------------------ token endpoint
    async def _client_auth(self, request: Request, form: Any) -> client_registry.ClientInfo | Response:
        client_id, secret = str(form.get("client_id", "")), str(form.get("client_secret", ""))
        header = request.headers.get("authorization", "")
        if header.lower().startswith("basic "):
            try:
                raw = base64.b64decode(header[6:].strip()).decode("utf-8")
                from urllib.parse import unquote
                cid, _, sec = raw.partition(":")
                client_id, secret = unquote(cid), unquote(sec)
            except (ValueError, UnicodeDecodeError):
                return self._token_error("invalid_client", 401)
        try:
            client = await client_registry.load_client(client_id, self.store, self.s, fetch_missing=False)
        except client_registry.ClientError:
            return self._token_error("invalid_client", 401)
        if client.auth_method != "none":
            if not secret or not client.secret_hash or not hmac.compare_digest(client.secret_hash, digest(secret)):
                return self._token_error("invalid_client", 401)
        return client

    @staticmethod
    def _token_error(code: str, status: int = 400, description: str = "", retry_after: int | None = None) -> Response:
        body = {"error": code}
        if description:
            body["error_description"] = description
        headers = {"Cache-Control": "no-store", "Pragma": "no-cache"}
        if retry_after is not None:
            headers["Retry-After"] = str(retry_after)
        return JSONResponse(body, status_code=status, headers=headers)

    def _token_response(self, access: str, refresh: str, ttl: int, scope: str) -> Response:
        return JSONResponse({"access_token": access, "token_type": "Bearer", "expires_in": ttl,
                             "refresh_token": refresh, "scope": scope},
                            headers={"Cache-Control": "no-store", "Pragma": "no-cache"})

    async def token(self, request: Request) -> Response:
        ip = client_ip(request)
        reservation = self.limits.reserve("token", ip, 120, 60)
        if reservation is None:
            return self._token_error("slow_down", 429, retry_after=60)
        try:
            form = await _form_body(request)
        except RequestBodyRefused as exc:
            return self._token_error("invalid_request", exc.status_code)
        client = await self._client_auth(request, form)
        if isinstance(client, Response):
            return client
        if not self.s.other_assistants and not client_registry.connection_is_listed(
                self.s, client, self._presented_return(form, client)):
            return self._token_error("invalid_client", 401)
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            verifier = str(form.get("code_verifier", ""))
            if not _pkce_piece(verifier):
                return self._token_error("invalid_grant", description="PKCE verification failed")
            # The code is deleted in the same commit as the new pair. A stop between them puts the code back.
            reason = "missing"
            issued = None
            with self.store._tx():
                grant = self.store.take_code(str(form.get("code", "")))
                if grant is None:
                    reason = "missing"
                elif grant.expired:
                    reason = "expired"
                elif grant.client_id != client.client_id or str(form.get("redirect_uri", grant.redirect_uri)) != grant.redirect_uri:
                    reason = "mismatch"
                elif not _text_equal(_b64url_sha256(verifier), grant.code_challenge):
                    reason = "pkce"
                elif (resource := form.get("resource")) and resource != grant.resource:
                    reason = "resource"
                else:
                    reason = ""
                    issued = self.store.issue_tokens(grant)
            if reason == "missing":
                return self._token_error("invalid_grant")
            if reason == "resource":
                await self._drop_connection(grant)
                return self._token_error("invalid_target")
            if reason:
                # The code is used up: its connection can never be opened again. Drop it, with the app's
                # disconnect (the app password granted moments ago must not stay alive).
                await self._drop_connection(grant)
                if reason == "pkce":
                    return self._token_error("invalid_grant", description="PKCE verification failed")
                return self._token_error("invalid_grant")
            access, refresh, ttl = issued
            self.limits.release("token", ip, reservation)
            return self._token_response(access, refresh, ttl, grant.scope)
        if grant_type == "refresh_token":
            resource = form.get("resource") or None
            issued = None
            with self.store._tx():
                grant = self.store.rotate_refresh(str(form.get("refresh_token", "")), client.client_id, resource)
                if grant is not None and not grant.reused and not grant.mismatched:
                    issued = self.store.issue_tokens(grant)
            if grant is None:
                return self._token_error("invalid_grant")
            if grant.reused:
                await self._drop_connection(grant)
                return self._token_error("invalid_grant")
            if grant.mismatched:
                return self._token_error("invalid_target")
            access, refresh, ttl = issued
            self.limits.release("token", ip, reservation)
            return self._token_response(access, refresh, ttl, grant.scope)
        return self._token_error("unsupported_grant_type")

    def _presented_return(self, form: dict[str, str], client: Any) -> str:
        """The return address of this token request, without using the code or the refresh."""
        if client.kind == "cimd":
            return ""
        kind = form.get("grant_type")
        if kind == "authorization_code":
            found = self.store.code_redirect(str(form.get("code", "")))
        elif kind == "refresh_token":
            found = self.store.refresh_return(str(form.get("refresh_token", "")))
        else:
            found = None
        return found or ""

    async def revoke(self, request: Request) -> Response:
        ip = client_ip(request)
        reservation = self.limits.reserve("revoke", ip, 120, 60)
        if reservation is None:
            return self._token_error("slow_down", 429, retry_after=60)
        try:
            form = await _form_body(request)
        except RequestBodyRefused as exc:
            return self._token_error("invalid_request", exc.status_code)
        client = await self._client_auth(request, form)
        if isinstance(client, Response):
            return client
        token = str(form.get("token", ""))
        connection = self.store.connection_for_token(token)
        self.store.revoke(token)
        if connection is not None:
            await self._disconnect(connection.server, connection.secret)
        self.limits.release("revoke", ip, reservation)
        return Response(status_code=200, headers={"Cache-Control": "no-store"})

    async def _drop_connection(self, grant: Any) -> None:
        try:
            connection = self.store.get_connection(grant)
        except StoreError:
            connection = None
        self.store.delete_connection(grant.conn_id)
        if connection is not None:
            await self._disconnect(connection.server, connection.secret)

    async def _disconnect(self, server_url: str, secret: dict[str, Any]) -> None:
        """The app's optional disconnect hook (e.g. delete the app password). Never fails the caller."""
        hook = getattr(self.app, "on_disconnect", None)
        if hook is None:
            return
        try:
            done = await hook(server_url, secret, denied_hosts=self._denied, exact_hosts=self._exact)
        except Exception as exc:              # a disconnect goes ahead whatever the app answers
            LOG.warning("disconnect hook failed app=%s error=%s", self.app.NAME, type(exc).__name__)
            return
        LOG.info("disconnect hook app=%s removed=%s", self.app.NAME, "yes" if done else "no")

    # ------------------------------------------------------------------ routes
    def _guarded(self, endpoint: Callable[[Request], Awaitable[Response]], kind: str) -> Callable[[Request], Awaitable[Response]]:
        """Last public-input boundary: one short log line, never a traceback response."""
        @wraps(endpoint)
        async def guarded(request: Request) -> Response:
            try:
                return await endpoint(request)
            except Exception as exc:
                LOG.warning("malformed request refused app=%s path=%s error=%s", self.app.NAME,
                            request.scope.get("path", ""), type(exc).__name__)
                if kind == "register":
                    return self._reg_error("invalid_client_metadata", "request was refused")
                if kind == "token":
                    return self._token_error("invalid_request")
                return self._error_page(request, "bad_request")
        return guarded

    def routes(self) -> list[Route]:
        return [
            Route("/.well-known/oauth-authorization-server", self._guarded(self.as_metadata_route, "page"), methods=["GET"]),
            Route("/.well-known/oauth-protected-resource", self._guarded(self.prm_route, "page"), methods=["GET"]),
            Route("/.well-known/oauth-protected-resource/{rest:path}", self._guarded(self.prm_route, "page"), methods=["GET"]),
            Route("/register", self._guarded(self.register, "register"), methods=["POST"]),
            Route("/authorize", self._guarded(self.authorize, "page"), methods=["GET"]),
            Route("/token", self._guarded(self.token, "token"), methods=["POST"]),
            Route("/revoke", self._guarded(self.revoke, "token"), methods=["POST"]),
            Route("/brand/{name:path}", self._guarded(self.brand_file, "page"), methods=["GET"]),
            Route("/connect/{flow_id}", self._guarded(self.page, "page"), methods=["GET"]),
            Route("/connect/{flow_id}/server", self._guarded(self.post_server, "page"), methods=["POST"]),
            Route("/connect/{flow_id}/key", self._guarded(self.post_key, "page"), methods=["POST"]),
            Route("/connect/{flow_id}/allow", self._guarded(self.post_allow, "page"), methods=["POST"]),
            Route("/connect/{flow_id}/change", self._guarded(self.post_change, "page"), methods=["POST"]),
            Route("/connect/{flow_id}/cancel", self._guarded(self.post_cancel, "page"), methods=["POST"]),
        ]


class ResourceGate:
    """ASGI middleware in front of the MCP app: bearer token → connection, or 401.

    It accepts ``/mcp`` and ``/<server-host>/mcp``, checks the token was issued for
    exactly that address, opens the connection's secret with the token, puts the
    connection in :data:`CURRENT` for the tools, and hands the request on as ``/mcp``.
    """

    def __init__(self, inner: Callable[..., Awaitable[None]], auth: AuthServer, other: Callable[..., Awaitable[None]]):
        self.inner = inner
        self.auth = auth
        self.other = other

    async def __call__(self, scope: dict, receive: Callable, send: Callable) -> None:
        if scope["type"] != "http":
            await self.other(scope, receive, send)
            return
        path = scope.get("path", "")
        resource = self.auth.resource_for_path(path) if path.endswith("/mcp") else None
        if not resource:
            await self.other(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
        origin = headers.get("origin")
        if origin and not origin.startswith("https://"):
            await JSONResponse({"error": "forbidden_origin"}, status_code=403)(scope, receive, send)
            return
        prm = f"{self.auth.s.public_url}/.well-known/oauth-protected-resource{path}"
        authz = headers.get("authorization", "")
        token = authz[7:].strip() if authz.lower().startswith("bearer ") else ""
        grant = self.auth.store.check_access(token) if token else None
        connection = None
        if grant is not None and grant.resource == resource:
            try:
                connection = self.auth.store.get_connection(grant)
            except StoreError:
                connection = None
        if connection is not None and connection.server:
            # A server taken off the operator's list stops working at once.
            host = (urlsplit(connection.server).hostname or "").lower()
            if not self.auth.s.server_allowed(host, return_uri=connection.return_uri):
                connection = None
        if connection is not None and not self.auth.s.other_assistants:
            # An assistant taken off the list stops working at once, as a server does.
            try:
                client = await client_registry.load_client(connection.client_id, self.auth.store, self.auth.s,
                                                            fetch_missing=False)
            except client_registry.ClientError:
                client = None
            if client is None or not client_registry.connection_is_listed(
                    self.auth.s, client, connection.return_uri):
                connection = None
        allowed = getattr(self.auth.app, "connection_allowed", None)
        if connection is not None and allowed is not None and not allowed(connection):
            connection = None                    # e.g. the account was taken off the operator's list
        if connection is None:
            challenge = f'Bearer resource_metadata="{prm}"'
            if token:
                challenge += ', error="invalid_token"'
            await JSONResponse({"error": "invalid_token" if token else "unauthorized"}, status_code=401,
                               headers={"WWW-Authenticate": challenge})(scope, receive, send)
            return
        reset = CURRENT.set(connection)
        try:
            inner_scope = dict(scope)
            inner_scope["path"] = "/mcp"
            inner_scope["raw_path"] = b"/mcp"
            await self.inner(inner_scope, receive, send)
        finally:
            CURRENT.reset(reset)
