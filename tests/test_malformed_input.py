"""Malformed public input is refused without a server error. No network."""

import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

import httpx
from starlette.requests import Request
from starlette.responses import Response

from open_connectors import net
from open_connectors.config import DEFAULT_ASSISTANTS, Settings
from open_connectors.oauth import clients
from open_connectors.oauth.server import AuthServer
from open_connectors.store import Store, digest


APP_NAME = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["name"].removeprefix("open-mcp-")


class CheckError(Exception):
    code = "invalid"
    detail = ""


class App:
    NAME = APP_NAME
    LOGIN_FLOW = False
    CheckError = CheckError

    def __init__(self):
        self.check_address = AsyncMock()

    @staticmethod
    def open_url(_server):
        return "https://server.example/account"


def make_server(**changes):
    box = tempfile.TemporaryDirectory()
    brand = Path(box.name) / "brand"
    brand.mkdir()
    settings = Settings(
        public_url="https://connector.example.org",
        state_dir=Path(box.name),
        source_url="https://example.org/source",
        assistants=DEFAULT_ASSISTANTS,
        brand_dir=brand,
        **changes,
    )
    auth = AuthServer(settings, Store(Path(box.name) / "connector.sqlite"), App())
    auth._no_address = lambda: False
    auth.box = box
    return auth


def request(path="/authorize", *, method="GET", body=b"", content_type=None, path_params=None, cookie=""):
    headers = []
    if content_type:
        headers.append((b"content-type", content_type.encode()))
    if cookie:
        headers.append((b"cookie", cookie.encode()))

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http",
        "method": method,
        "path": path,
        "headers": headers,
        "client": ("203.0.113.7", 1),
        "query_string": b"",
        "path_params": path_params or {},
    }
    return Request(scope, receive)


class Reply:
    async def __aenter__(self):
        return httpx.Response(200, request=httpx.Request("GET", "https://assistant.example/client.json"))

    async def __aexit__(self, *_):
        return False


class Client:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    def stream(self, *_args, **_kwargs):
        return Reply()


class MalformedInput(unittest.IsolatedAsyncioTestCase):
    def server(self):
        auth = make_server()
        self.addCleanup(auth.box.cleanup)
        return auth

    async def test_bad_client_addresses_are_unknown(self):
        auth = self.server()
        self.assertFalse(clients.cimd_host_listed(auth.s, "https://["))
        bad = clients.ClientInfo("https://[", "cimd", ("https://assistant.example/cb",), "bad", "web", "none")
        self.assertIsNone(clients.known_assistant(auth.s, bad, bad.redirect_uris[0]))

    async def test_nul_and_surrogate_server_names_are_refused(self):
        for value in ("bad\x00.example", "\ud800.example"):
            with self.subTest(value=ascii(value)), self.assertRaises(net.AddressError):
                net.normalize_address(value)

    async def test_non_ascii_csrf_is_refused(self):
        auth = self.server()
        cookie = "cookie-value"
        flow_id = auth.store.new_flow({"csrf": "expected", "cookie_check": digest(cookie), "step": "server"})
        body = urlencode({"csrf": "é"}).encode("ascii")
        asked = request(
            f"/connect/{flow_id}/server",
            method="POST",
            body=body,
            content_type="application/x-www-form-urlencoded",
            path_params={"flow_id": flow_id},
            cookie=f"{auth._cookie_name(flow_id)}={cookie}",
        )
        answer = await auth._checked_post(asked)
        self.assertIsInstance(answer, Response)
        self.assertEqual(answer.status_code, 400)

    async def test_bad_metadata_fetches_are_client_errors(self):
        auth = self.server()
        client_id = "https://assistant.example/client.json"
        with patch.object(clients.net, "client_for", side_effect=httpx.InvalidURL("bad address")):
            with self.assertRaises(clients.ClientError):
                await clients._fetch_cimd(client_id, auth.s)
        with patch.object(clients.net, "client_for", return_value=Client()), \
             patch.object(clients.net, "read_capped", AsyncMock(return_value=b"{}")), \
             patch.object(clients.json, "loads", side_effect=RecursionError):
            with self.assertRaises(clients.ClientError):
                await clients._fetch_cimd(client_id, auth.s)

    async def test_typed_address_library_errors_are_refused(self):
        auth = self.server()
        failures = (
            httpx.InvalidURL("bad address"),
            httpx.DecodingError("bad encoding"),
            UnicodeError("bad name"),
            RecursionError("too deep"),
        )
        for failure in failures:
            with self.subTest(error=type(failure).__name__):
                auth.app.check_address = AsyncMock(side_effect=failure)
                flow = {"csrf": "csrf", "step": "key", "server_url": "https://server.example",
                        "server_host": "server.example", "paste": True,
                        "redirect_uri": "https://assistant.example.org/oauth/return"}
                answer = await auth._check_server(request(), "flow", flow, "server.example")
                self.assertEqual(answer.status_code, 400)

    async def test_bad_brand_name_is_refused(self):
        auth = self.server()
        answer = await auth.brand_file(request("/brand/%00", path_params={"name": "\x00"}))
        self.assertEqual(answer.status_code, 400)

    async def test_last_boundary_returns_one_line_400(self):
        auth = self.server()

        async def missed(_request):
            raise RuntimeError("stood-in missed parser error")

        auth.as_metadata_route = missed
        endpoint = auth.routes()[0].endpoint
        with self.assertLogs("open_connectors.oauth", level="WARNING") as seen:
            answer = await endpoint(request("/.well-known/oauth-authorization-server"))
        self.assertEqual(answer.status_code, 400)
        self.assertEqual(len(seen.output), 1)
        self.assertNotIn("stood-in missed parser error", seen.output[0])


if __name__ == "__main__":
    unittest.main()
