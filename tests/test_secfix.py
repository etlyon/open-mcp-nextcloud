"""Security rules of the sign-in, the policy and the network guard.

No network. No credential file.
"""

from __future__ import annotations

import asyncio
import gzip
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

import httpx
from fastmcp.exceptions import ToolError
from starlette.requests import Request

from open_connectors import identity, net, policy
from open_connectors.config import DEFAULT_ASSISTANTS, Settings
from open_connectors.oauth.clients import ClientError, ClientInfo, cimd_client_redirects, known_assistant
from open_connectors.oauth.server import CURRENT, AuthServer, narrow_scope
from open_connectors.pages.flow import error_text
from open_connectors.store import Connection
from open_connectors.throttle import Throttle


def _settings() -> Settings:
    return Settings(
        public_url="https://connector.example.org",
        state_dir=Path("/tmp"),
        source_url="https://example.org/source",
        assistants=DEFAULT_ASSISTANTS,
    )


def _cimd(host: str) -> ClientInfo:
    return ClientInfo(
        client_id=f"https://{host}/client.json",
        kind="cimd",
        redirect_uris=("https://assistant.example/cb",),
        client_name="Claude",
        application_type="web",
        auth_method="none",
    )


class Ctx:
    request_context = None

    def __init__(self) -> None:
        self.request_state = None
        self.input_responses = None
        self.session = type("S", (), {})()
        self.session.client_capabilities = type("C", (), {"elicitation": None})()


class Tool:
    name = "nextcloud_delete"


class _RawOnlyResponse:
    headers = httpx.Headers()

    async def aiter_bytes(self):
        yield b""

    async def aiter_raw(self):
        yield b"12345"


class _SlowHeadersTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, content=b"ok")


class _SlowBodyStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        for chunk in (b"a", b"b", b"c"):
            await asyncio.sleep(0.006)
            yield chunk


class _SlowBodyTransport(httpx.AsyncBaseTransport):
    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=_SlowBodyStream())


class SharedSecurity(unittest.IsolatedAsyncioTestCase):
    async def test_revoke_uses_the_token_endpoint_rate_limit(self):
        limiter = Mock()
        limiter.reserve.return_value = None
        server = object.__new__(AuthServer)
        server.limits = limiter
        request = Request({
            "type": "http", "method": "POST", "path": "/revoke", "headers": [],
            "client": ("203.0.113.7", 54321),
        })

        response = await AuthServer.revoke(server, request)

        self.assertEqual(response.status_code, 429)
        self.assertEqual(response.body, b'{"error":"slow_down"}')
        self.assertEqual(response.headers["retry-after"], "60")
        limiter.reserve.assert_called_once_with("revoke", "203.0.113.7", 120, 60)

    def test_cimd_host_matches_exactly(self):
        settings = _settings()
        self.assertIsNone(known_assistant(settings, _cimd("evil.claude.ai"), "https://assistant.example/cb"))
        self.assertIsNone(known_assistant(settings, _cimd("notclaude.ai"), "https://assistant.example/cb"))
        self.assertIsNone(known_assistant(settings, _cimd("claude.ai.evil.example"), "https://assistant.example/cb"))
        named = known_assistant(settings, _cimd("claude.ai"), "https://assistant.example/cb")
        self.assertIsNotNone(named)
        assert named is not None
        self.assertEqual(named.name, "Claude")

    def test_cimd_redirects_are_validated_and_native_only_when_every_uri_is(self):
        mixed, kind = cimd_client_redirects(["https://claude.ai/cb", "http://127.0.0.1:9/cb"])
        self.assertEqual(kind, "web")
        self.assertEqual(len(mixed), 2)
        native, kind = cimd_client_redirects(["http://127.0.0.1/cb", "com.example.app:/cb"])
        self.assertEqual(kind, "native")
        self.assertEqual(len(native), 2)
        with self.assertRaises(ClientError):
            cimd_client_redirects(["javascript:alert(1)"])
        with self.assertRaises(ClientError):
            cimd_client_redirects(["https://evil.example/cb#frag"])
        with self.assertRaises(ClientError):
            cimd_client_redirects(["http://evil.example/cb"])

    def test_scope_is_not_widened(self):
        self.assertEqual(narrow_scope(""), "")
        self.assertEqual(narrow_scope("offline_access"), "offline_access")
        self.assertEqual(narrow_scope("read write admin"), "read write")
        self.assertEqual(narrow_scope("send read"), "send read")
        self.assertTrue(policy.scope_allows("send", "read"))
        self.assertTrue(policy.scope_allows("write", "read"))
        self.assertFalse(policy.scope_allows("read", "write"))
        self.assertFalse(policy.scope_allows("write", "send"))
        self.assertFalse(policy.scope_allows("", "read"))
        self.assertFalse(policy.scope_allows("offline_access", "read"))

    def test_policy_file_is_loaded_and_fails_closed(self):
        saved = os.environ.get("OPEN_CONNECTORS_ACCOUNTS_DIR")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["OPEN_CONNECTORS_ACCOUNTS_DIR"] = tmp
                self.assertEqual(policy.policy_for_account("acct1").deny, frozenset())
                folder = Path(tmp) / "acct1"
                folder.mkdir()
                (folder / "policy.yaml").write_text("nope: true\n", encoding="utf-8")
                with self.assertRaises(policy.PolicyError):
                    policy.policy_for_account("acct1")
                (folder / "policy.yaml").write_text("deny:\n  - dangerous_tool\n", encoding="utf-8")
                self.assertEqual(policy.policy_for_account("acct1").deny, frozenset({"dangerous_tool"}))
                with self.assertRaises(policy.PolicyError):
                    policy.policy_for_account("../acct1")
        finally:
            if saved is None:
                os.environ.pop("OPEN_CONNECTORS_ACCOUNTS_DIR", None)
            else:
                os.environ["OPEN_CONNECTORS_ACCOUNTS_DIR"] = saved

    def test_a_policy_follows_the_nextcloud_server_and_user(self):
        """A file the operator can name stays in force after a new sign-in, and a missing folder refuses."""
        saved = os.environ.get("OPEN_CONNECTORS_ACCOUNTS_DIR")
        token = CURRENT.set(self._policy_connection("first-sign-in"))
        middleware = policy.AccountToolPolicy(app="nextcloud", connect_tool="nextcloud_connect")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["OPEN_CONNECTORS_ACCOUNTS_DIR"] = tmp
                folder = Path(tmp) / "cloud.example" / "alice"
                folder.mkdir(parents=True)
                (folder / "policy.yaml").write_text("deny:\n  - nextcloud_delete\n", encoding="utf-8")
                _, first = middleware._state(identity.current_account())
                self.assertEqual(first.deny, frozenset({"nextcloud_delete"}))
                CURRENT.set(self._policy_connection("second-sign-in"))
                _, again = middleware._state(identity.current_account())
                self.assertEqual(again.deny, frozenset({"nextcloud_delete"}))
                CURRENT.set(self._policy_connection("other-user", user="bob"))
                _, other_user = middleware._state(identity.current_account())
                self.assertEqual(other_user.deny, frozenset())
                CURRENT.set(self._policy_connection("other-server", server="https://other.example"))
                _, other_server = middleware._state(identity.current_account())
                self.assertEqual(other_server.deny, frozenset())
                os.environ["OPEN_CONNECTORS_ACCOUNTS_DIR"] = str(Path(tmp) / "missing")
                with self.assertRaises(policy.PolicyError):
                    middleware._state(identity.current_account())
        finally:
            CURRENT.reset(token)
            if saved is None:
                os.environ.pop("OPEN_CONNECTORS_ACCOUNTS_DIR", None)
            else:
                os.environ["OPEN_CONNECTORS_ACCOUNTS_DIR"] = saved

    @staticmethod
    def _policy_connection(conn_id: str, *, user: str = "alice", server: str = "https://cloud.example") -> Connection:
        return Connection(
            conn_id=conn_id, app="nextcloud", server=server, remote_user=user, client_id="client",
            resource="https://connector.example/mcp", display={}, secret={}, scope="read write send",
        )

    def test_pinned_transport_ignores_ssl_cert_file(self):
        saved = os.environ.get("SSL_CERT_FILE")
        os.environ["SSL_CERT_FILE"] = "/no/such/open-connectors-cert.pem"
        try:
            transport = net.PinnedTransport()
        finally:
            if saved is None:
                os.environ.pop("SSL_CERT_FILE", None)
            else:
                os.environ["SSL_CERT_FILE"] = saved
        inner = transport._inner
        self.assertIs(getattr(inner, "_trust_env", False), False)

    async def test_http_client_requests_unencoded_replies(self):
        seen: dict[str, str] = {}

        async def answer(request: httpx.Request) -> httpx.Response:
            seen["accept_encoding"] = request.headers.get("accept-encoding", "")
            return httpx.Response(200, content=b"ok")

        async with net.client_for(transport=httpx.MockTransport(answer)) as client:
            response = await client.get("https://public.example/test")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(seen["accept_encoding"], "identity")

    async def test_http_reader_refuses_encoded_replies(self):
        response = httpx.Response(
            200,
            headers={"Content-Encoding": "gzip"},
            content=gzip.compress(b"small answer"),
        )
        with self.assertRaises(net.AddressError):
            await net.read_capped(response, 1024)

    async def test_http_reader_counts_raw_wire_bytes(self):
        with self.assertRaises(net.AddressError):
            await net.read_capped(_RawOnlyResponse(), 4)  # type: ignore[arg-type]

    async def test_http_reader_keeps_unencoded_buffered_replies(self):
        response = httpx.Response(200, content=b"small answer")
        self.assertEqual(await net.read_capped(response, 1024), b"small answer")

    async def test_http_reader_caps_unencoded_buffered_replies(self):
        response = httpx.Response(200, content=b"too long")
        with self.assertRaises(net.AddressError):
            await net.read_capped(response, 4)

    async def test_http_deadline_includes_response_headers(self):
        with self.assertRaises(httpx.TimeoutException):
            async with net.client_for(timeout=0.01, transport=_SlowHeadersTransport()) as client:
                await client.get("https://public.example/test")

    async def test_http_deadline_covers_the_whole_body(self):
        with self.assertRaises(httpx.TimeoutException):
            async with net.client_for(timeout=0.01, transport=_SlowBodyTransport()) as client:
                async with client.stream("GET", "https://public.example/test") as response:
                    await net.read_capped(response, 1024)

    def test_throttle_is_per_key(self):
        clock = {"now": 1000.0}
        limiter = Throttle(limit=2, window=60, clock=lambda: clock["now"])
        self.assertEqual(limiter.take("one"), 0.0)
        self.assertEqual(limiter.take("one"), 0.0)
        self.assertGreater(limiter.take("one"), 0)
        self.assertEqual(limiter.take("two"), 0.0)

    def test_version_detail_is_a_short_number(self):
        text = error_text("nc_too_old", "en", "nextcloud", "27.1-20251222 <script>alert(1)</script>")
        self.assertIn("27.1", text)
        self.assertNotIn("script", text)
        self.assertNotIn("20251222", text)
        self.assertNotIn("not a version", error_text("nc_too_old", "en", "nextcloud", "not a version"))

    async def test_ask_does_not_issue_a_token(self):
        middleware = policy.AccountToolPolicy(app="nextcloud", connect_tool="nextcloud_connect")
        with self.assertRaises(ToolError) as missing:
            await middleware._ask(None, None, Ctx(), Tool(), "acct", "fp", None, {})
        self.assertIn("nothing ran", str(missing.exception))
        self.assertNotIn("confirm_token", str(missing.exception))
        with self.assertRaises(ToolError) as forged:
            await middleware._ask(None, None, Ctx(), Tool(), "acct", "fp", "1." + "ab" * 32, {})
        self.assertIn("confirm_token", str(forged.exception))
        self.assertIn("nothing ran", str(forged.exception))


if __name__ == "__main__":
    unittest.main()
