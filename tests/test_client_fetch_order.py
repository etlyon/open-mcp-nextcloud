"""Client metadata is fetched only after local checks. No network or account."""

import asyncio
import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import httpx

from starlette.requests import Request

from open_connectors.config import DEFAULT_ASSISTANTS, Settings
from open_connectors.oauth import clients
from open_connectors.oauth.server import AuthServer
from open_connectors.store import Store


APP_NAME = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["name"].removeprefix("open-mcp-")
LISTED = "https://claude.ai/client.json"
VALID_DOCUMENT = {
    "client_id": LISTED,
    "client_name": "Known assistant",
    "redirect_uris": ["http://127.0.0.1/callback"],
    "token_endpoint_auth_method": "none",
}


class App:
    NAME = APP_NAME
    LOGIN_FLOW = False


def server() -> AuthServer:
    box = tempfile.TemporaryDirectory()
    settings = Settings(
        public_url="https://connector.example.org",
        state_dir=Path(box.name),
        source_url="https://example.org/source",
        assistants=DEFAULT_ASSISTANTS,
        other_assistants=False,
    )
    auth = AuthServer(settings, Store(Path(box.name) / "connector.sqlite"), App())
    auth._no_address = lambda: False
    auth.box = box
    return auth


def get(params: dict[str, str]) -> Request:
    return Request({
        "type": "http", "method": "GET", "path": "/authorize", "headers": [],
        "client": ("203.0.113.7", 1), "query_string": urlencode(params).encode(),
    })


class _Body:
    def __init__(self, status: int, content: bytes):
        self._status = status
        self._content = content

    async def __aenter__(self):
        return httpx.Response(self._status, content=self._content, request=httpx.Request("GET", LISTED))

    async def __aexit__(self, *_exc):
        return False


class _Site:
    def __init__(self, status: int, content: bytes = b""):
        self._status = status
        self._content = content

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    def stream(self, *_args, **_kwargs):
        return _Body(self._status, self._content)


class _OutageThenDocument:
    def __init__(self):
        self.calls = 0

    def __call__(self, *_args, **_kwargs):
        self.calls += 1
        if self.calls == 1:
            raise httpx.ConnectError("stood-in outage")
        return _Site(200, json.dumps(VALID_DOCUMENT).encode())


def post(path: str, values: dict[str, str]) -> Request:
    body = urlencode(values).encode()

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({
        "type": "http", "method": "POST", "path": path,
        "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        "client": ("203.0.113.7", 1), "query_string": b"",
    }, receive)


class ClientFetchOrder(unittest.IsolatedAsyncioTestCase):
    def auth(self) -> AuthServer:
        auth = server()
        self.addCleanup(auth.store.close)
        self.addCleanup(auth.box.cleanup)
        return auth

    async def test_unlisted_document_host_is_refused_before_fetch(self):
        auth = self.auth()
        fetch = AsyncMock(return_value={
            **VALID_DOCUMENT,
            "client_id": "https://unlisted.example/client.json",
        })
        with patch.object(clients, "_fetch_cimd", fetch):
            response = await auth.authorize(get({
                "response_type": "code",
                "client_id": "https://unlisted.example/client.json",
                "redirect_uri": "http://127.0.0.1/callback",
                "code_challenge": "c" * 43,
                "code_challenge_method": "S256",
            }))
        self.assertEqual(response.status_code, 403)
        fetch.assert_not_awaited()

    async def test_token_uses_stored_metadata_and_never_fetches(self):
        auth = self.auth()
        auth.store.save_client(LISTED, "cimd", {**VALID_DOCUMENT, "_fetched": 0})
        fetch = AsyncMock(return_value=VALID_DOCUMENT)
        with patch.object(clients, "_fetch_cimd", fetch):
            stored = await auth.token(post("/token", {
                "client_id": LISTED, "grant_type": "refresh_token", "refresh_token": "missing",
            }))
            unknown = await auth.token(post("/token", {
                "client_id": "https://claude.ai/unknown.json",
                "grant_type": "refresh_token", "refresh_token": "missing",
            }))
        self.assertEqual((stored.status_code, unknown.status_code), (400, 401))
        fetch.assert_not_awaited()

    async def test_revoke_uses_stored_metadata_and_never_fetches(self):
        auth = self.auth()
        auth.store.save_client(LISTED, "cimd", {**VALID_DOCUMENT, "_fetched": 0})
        fetch = AsyncMock(return_value=VALID_DOCUMENT)
        with patch.object(clients, "_fetch_cimd", fetch):
            stored = await auth.revoke(post("/revoke", {"client_id": LISTED, "token": "missing"}))
            unknown = await auth.revoke(post("/revoke", {
                "client_id": "https://claude.ai/unknown.json", "token": "missing",
            }))
        self.assertEqual((stored.status_code, unknown.status_code), (200, 401))
        fetch.assert_not_awaited()

    async def test_refused_document_is_not_stored(self):
        auth = self.auth()
        invalid = {"client_id": LISTED, "client_name": "Missing redirects"}
        with patch.object(clients, "_fetch_cimd", AsyncMock(return_value=invalid)):
            response = await auth.authorize(get({
                "response_type": "code", "client_id": LISTED,
                "code_challenge": "c" * 43, "code_challenge_method": "S256",
            }))
        self.assertEqual(response.status_code, 400)
        self.assertIsNone(auth.store.get_client(LISTED))

    async def test_a_stored_document_still_starts_a_sign_in_when_the_site_is_down(self):
        auth = self.auth()
        auth.store.save_client(LISTED, "cimd", {**VALID_DOCUMENT, "_fetched": 0})
        site = _OutageThenDocument()
        with patch.object(clients.net, "client_for", side_effect=site):
            response = await auth.authorize(get({
                "response_type": "code",
                "client_id": LISTED,
                "redirect_uri": "http://127.0.0.1/callback",
                "code_challenge": "c" * 43,
                "code_challenge_method": "S256",
            }))
            self.assertEqual(response.status_code, 302, response.body)
            self.assertTrue(response.headers["location"].startswith("/connect/"))
            pending = [task for task in clients._REFRESHES if not task.done()]
            if pending:
                await asyncio.gather(*pending)
        self.assertGreaterEqual(site.calls, 2)
        self.assertGreater(float(auth.store.get_client(LISTED)[1]["_fetched"]), 0)

    async def test_a_removed_document_does_not_start_from_the_old_copy(self):
        auth = self.auth()
        auth.store.save_client(LISTED, "cimd", {**VALID_DOCUMENT, "_fetched": 0})
        with patch.object(clients.net, "client_for", return_value=_Site(404)):
            response = await auth.authorize(get({
                "response_type": "code",
                "client_id": LISTED,
                "redirect_uri": "http://127.0.0.1/callback",
                "code_challenge": "c" * 43,
                "code_challenge_method": "S256",
            }))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(clients._REFRESHES, set())
        self.assertEqual(auth.store.get_client(LISTED)[1]["_fetched"], 0)


if __name__ == "__main__":
    unittest.main()
