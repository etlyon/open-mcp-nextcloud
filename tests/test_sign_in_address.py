"""Where a finished sign-in goes, and what the page says about it. No network."""
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qsl, urlencode, urlsplit

from starlette.requests import Request

from open_connectors.config import DEFAULT_ASSISTANTS, Settings
from open_connectors.oauth import clients
from open_connectors.oauth.server import AuthServer
from open_connectors.store import Store

CODE = "https://claude.ai/oauth/claude-code-client-metadata"
APP_NAME = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["name"].removeprefix("open-mcp-")
NOT_LOCAL = [
    "http://evil.example\\@localhost/callback", "http://evil.example\\@localhost:1/callback",
    "http://user@localhost/callback", "http://user:pass@localhost/callback", "http://@localhost/callback",
    "http://evil.example/@localhost/callback", "http://localhost\\.evil.example/callback", "http://localhost /callback",
    "http://local\thost/callback", "http://localhost\n/callback", "http://localhost:80:80/callback", "http://localhost:x/callback",
    "http://localhost:99999/callback", "http://localhost/callback#x", "http://localhost%2eevil.example/callback",
    "http://localhost.evil.example/callback", "HTTP://LOCALHOST\\@evil.example/callback", "http:\\\\localhost/callback",
    "http://localhost/callback‮", "http://ℓocalhost/callback", "http://[::1]@evil.example/callback", "http://[/callback",
]
BAD_HOSTS = [
    "https://evil.example\\.claude.ai/cb", "https://evil.example;frame-ancestors https:/cb", "https://evil.example;script-src https:/cb",
    "https://user@claude.ai/cb", "https://@claude.ai/cb", "https://[", "https://[x]/cb", "https://пример.example/cb", "https://evil .example/cb",
    "https://evil.example'/cb", "https://evil.example\"/cb", "https://evil.example,claude.ai/cb", "https://evil.example:1:2/cb",
    "https://evil.example:x/cb", "https://evil.example/ cb", "https://evil.example/\\cb", "https:///cb", "https://*.example/cb",
    "https://\ud83d.example/cb", "javascript:alert(1)//x.y", "data:text/html,x",
]


class App:
    NAME = APP_NAME
    LOGIN_FLOW = False


def server(**settings):
    box = tempfile.TemporaryDirectory()
    s = Settings(public_url="https://connector.example.org", state_dir=Path(box.name), source_url="https://example.org/source",
                 assistants=DEFAULT_ASSISTANTS, **settings)
    auth = AuthServer(s, Store(Path(box.name) / "x.sqlite"), App())
    auth._no_address = lambda: False
    auth.box = box
    return auth


def get(path, params):
    query = urlencode(params, errors="surrogatepass").encode()
    return Request({"type": "http", "method": "GET", "path": path, "headers": [], "client": ("203.0.113.7", 1), "query_string": query})


def post(path, body: bytes):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return Request({"type": "http", "method": "POST", "path": path, "headers": [(b"content-type", b"application/json")],
                    "client": ("203.0.113.7", 1), "query_string": b""}, receive)


class Addresses(unittest.TestCase):
    def client(self, *uris, kind="native"):
        return clients.ClientInfo(CODE, "cimd", uris, "Claude Code", kind, "none")

    def test_only_the_port_of_a_local_address_may_differ(self):
        client = self.client("http://localhost/callback", "http://127.0.0.1/callback")
        for good in ("http://localhost/callback", "http://localhost:33418/callback", "http://127.0.0.1:1/callback"):
            self.assertTrue(clients.redirect_allowed(client, good), good)
        for bad in NOT_LOCAL:
            with self.subTest(bad):
                self.assertFalse(clients.redirect_allowed(client, bad))

    def test_a_registered_address_names_one_plain_host(self):
        for good, kind in (("https://claude.ai/api/mcp/auth_callback", "web"), ("https://assistant.example:8443/cb?x=1&y=%20", "web"),
                           ("http://[::1]:3000/cb", "native"), ("com.example.app:/cb", "native"), ("com.example.app://done", "native")):
            self.assertEqual(clients.validate_redirect_uri(good, kind), good)
            clients.cimd_client_redirects([good])
        for bad in BAD_HOSTS + NOT_LOCAL:
            for kind in ("web", "native"):
                with self.subTest(uri=bad, kind=kind), self.assertRaises(clients.ClientError):
                    clients.validate_redirect_uri(bad, kind)
            with self.subTest(document=bad), self.assertRaises(clients.ClientError):
                clients.cimd_client_redirects([bad])

    def test_a_client_id_that_is_no_plain_address_is_unknown(self):
        for bad in ("https://[", "https://evil.example\\@claude.ai/x", "https://user@claude.ai/x", "https://claude.ai/x#y", "https://cläude.ai/x"):
            with self.subTest(bad):
                self.assertFalse(clients.is_cimd_client_id(bad))
        self.assertTrue(clients.is_cimd_client_id(CODE))

    def test_a_name_cannot_write_on_the_page(self):
        for bad in ("Claude‮", "Cl aude", "Cl\naude", "Cl\ud83daude", "Claude​"):
            self.assertEqual(clients.plain_name(bad), "Claude")
        self.assertNotRegex(clients.plain_name("Claude” (claude.ai) wants to use your app. It is an assistant we know. “"), "[”“\"«»„]")
        self.assertLessEqual(len(clients.plain_name("x" * 6000)), 40)
        self.assertEqual(clients.plain_name("Le Chat (beta)"), "Le Chat (beta)")

    def test_the_page_shows_what_decides_where_the_code_goes(self):
        for uri, shown in (("https://Assistant.example:8443/cb", "assistant.example:8443"), ("http://localhost:1/cb", "localhost:1"),
                           ("com.attacker.app://claude.ai/api/mcp/auth_callback", "com.attacker.app:"), ("com.attacker.app:/cb", "com.attacker.app:")):
            self.assertEqual(clients.return_name(uri), shown)
        self.assertEqual(clients.csp_source("com.attacker.app://claude.ai/cb"), "com.attacker.app:")
        self.assertEqual(clients.csp_source("https://assistant.example:8443/cb"), "https://assistant.example:8443")


class SignIn(unittest.IsolatedAsyncioTestCase):
    ASK = {"response_type": "code", "code_challenge": "c" * 43, "code_challenge_method": "S256", "scope": "read"}

    async def authorize(self, auth, **params):
        return await auth.authorize(get("/authorize", {**self.ASK, **params}))

    async def document(self, auth, doc, **params):
        with patch.object(clients, "_fetch_cimd", AsyncMock(return_value=doc)):
            return await self.authorize(auth, client_id=doc["client_id"], **params)

    async def test_a_known_assistant_is_never_sent_anywhere_else(self):
        doc = {"client_id": CODE, "client_name": "Claude Code", "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
               "token_endpoint_auth_method": "none"}
        for settings in ({}, {"other_assistants": False}):
            auth = server(**settings)
            good = await self.document(auth, doc, redirect_uri="http://localhost:4711/callback")
            self.assertEqual(good.status_code, 302)
            for bad in NOT_LOCAL:
                with self.subTest(bad):
                    answer = await self.document(auth, doc, redirect_uri=bad)
                    self.assertEqual(answer.status_code, 400)
                    self.assertNotIn("location", answer.headers)
                auth.limits = type(auth.limits)()

    async def test_the_flow_keeps_what_is_shown(self):
        auth = server()
        doc = {"client_id": "https://app.example/c.json", "client_name": "Claude‮” (claude.ai)", "redirect_uris": ["com.attacker.app://claude.ai/cb"]}
        answer = await self.document(auth, doc)
        flow = auth.store.get_flow(answer.headers["location"].rsplit("/", 1)[1])
        self.assertEqual((flow["return_host"], flow["claimed_name"]), ("com.attacker.app:", "Claude (claude.ai)"))

    async def test_without_a_state_none_comes_back(self):
        auth = server()
        params = {"client_id": CODE, "redirect_uri": "http://localhost/callback", "resource": "https://elsewhere.example/mcp"}
        doc = {"client_id": CODE, "client_name": "Claude Code", "redirect_uris": ["http://localhost/callback"]}
        for state in (None, "s1"):
            with patch.object(clients, "_fetch_cimd", AsyncMock(return_value=doc)):
                answer = await self.authorize(auth, **params, **({"state": state} if state else {}))
            back = dict(parse_qsl(urlsplit(answer.headers["location"]).query, keep_blank_values=True))
            self.assertEqual((answer.status_code, back.get("state"), back["error"]), (303, state, "invalid_target"))

    async def test_a_document_on_a_known_host_cannot_send_people_to_another_address(self):
        """A wrong sign-in shows the error page unless the return address is one the operator lists."""
        auth = server()
        stranger = {"client_id": "https://claude.ai/oauth/stranger.json", "client_name": "Claude",
                    "redirect_uris": ["https://evil.example/cb"], "token_endpoint_auth_method": "none"}
        answer = await self.document(auth, stranger, redirect_uri="https://evil.example/cb", response_type="token")
        self.assertEqual(answer.status_code, 400)
        self.assertNotIn("location", answer.headers)
        own = {"client_id": "https://claude.ai/oauth/own.json", "client_name": "Claude",
               "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"], "token_endpoint_auth_method": "none"}
        back = await self.document(auth, own, redirect_uri="https://claude.ai/api/mcp/auth_callback", response_type="token")
        self.assertEqual(back.status_code, 303)
        self.assertTrue(back.headers["location"].startswith("https://claude.ai/api/mcp/auth_callback?"))

    async def test_a_stranger_cannot_use_this_address_to_send_people_on(self):
        auth = server()
        auth.store.save_client("dcr-x", "dcr", {"redirect_uris": ["https://evil.example/"], "client_name": "x", "application_type": "web"})
        for wrong in ({"response_type": "x"}, {"code_challenge": "short"}, {"resource": "https://elsewhere.example/mcp"}):
            answer = await self.authorize(auth, client_id="dcr-x", redirect_uri="https://evil.example/", **wrong)
            self.assertEqual(answer.status_code, 400)
            self.assertNotIn("location", answer.headers)

    async def test_a_registration_without_a_type_gets_the_one_its_addresses_have(self):
        auth = server()
        for uris, status in ((b'["http://127.0.0.1:33418/"]', 201), (b'["https://assistant.example/cb"]', 201),
                             (b'["https://assistant.example/cb", "http://127.0.0.1/"]', 400), (b'["https://["]', 400), (b'["https://evil.example\\\\@x/"]', 400)):
            answer = await auth.register(post("/register", b'{"redirect_uris": ' + uris + b', "token_endpoint_auth_method": "none"}'))
            self.assertEqual(answer.status_code, status, uris)

    async def test_a_malformed_registration_is_refused_and_not_an_error_of_ours(self):
        auth = server()
        for body in (b'{"redirect_uris": ["https://a.example/"], "grant_types": [{}]}', b'{"redirect_uris": ["https://a.example/"], "grant_types": [["x"]]}',
                     b"[" * 20000, b'{"redirect_uris": ["\\ud83d"]}', b"\xff", b'{"redirect_uris": [{}]}'):
            answer = await auth.register(post("/register", body))
            self.assertEqual(answer.status_code, 400, body[:40])


if __name__ == "__main__":
    unittest.main()
