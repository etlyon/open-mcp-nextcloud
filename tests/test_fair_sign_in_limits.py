"""Sign-in limits stay bounded without making colleagues block one another."""
import json
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import Response

from open_connectors.config import Settings
from open_connectors.oauth.server import AuthServer, RateLimiter, client_ip
from open_connectors.store import Store, StoreError, digest


ROOT = Path(__file__).parents[1]
APP_NAME = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["name"].removeprefix("open-mcp-")


class App:
    NAME = APP_NAME
    LOGIN_FLOW = False


def request(method="GET", path="/", *, client="203.0.113.7", query=None, body=b""):
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    headers = []
    if method == "POST":
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    return Request({"type": "http", "method": method, "path": path, "headers": headers,
                    "client": (client, 1), "query_string": urlencode(query or {}).encode()}, receive)


def form_request(auth, flow_id, cookie_key, csrf, *, client="203.0.113.7"):
    body = urlencode({"csrf": csrf, "address": "server.example"}).encode()
    headers = [(b"content-type", b"application/x-www-form-urlencoded"),
               (b"content-length", str(len(body)).encode()),
               (b"sec-fetch-site", b"same-origin"),
               (b"cookie", f"{auth._cookie_name(flow_id)}={cookie_key}".encode())]
    sent = False

    async def receive():
        nonlocal sent
        chunk = b"" if sent else body
        sent = True
        return {"type": "http.request", "body": chunk, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": f"/connect/{flow_id}/server",
                    "path_params": {"flow_id": flow_id}, "headers": headers,
                    "client": (client, 1), "query_string": b""}, receive)


class FairLimits(unittest.IsolatedAsyncioTestCase):
    def auth(self, *, max_open_flows=500):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        settings = Settings(public_url="https://connector.example.org", state_dir=Path(box.name),
                            source_url="https://example.org/source", max_open_flows=max_open_flows)
        auth = AuthServer(settings, Store(Path(box.name) / "state.sqlite"), App())
        auth._no_address = lambda: False
        auth.box = box
        return auth

    @staticmethod
    def authorize_request(client="203.0.113.7"):
        return request(path="/authorize", client=client, query={
            "client_id": "dcr-office", "redirect_uri": "https://assistant.example/callback",
            "response_type": "code", "code_challenge": "c" * 43,
            "code_challenge_method": "S256", "scope": "read",
        })

    @staticmethod
    def save_client(auth):
        auth.store.save_client("dcr-office", "dcr", {
            "redirect_uris": ["https://assistant.example/callback"], "client_name": "Office assistant",
            "application_type": "web", "token_endpoint_auth_method": "none",
        })

    def test_ipv6_limits_are_shared_by_network(self):
        one = request(client="2001:db8:abcd:12::1")
        two = request(client="2001:db8:abcd:12:ffff::2")
        other = request(client="2001:db8:abcd:13::1")
        self.assertEqual(client_ip(one), "2001:db8:abcd:12::/64")
        self.assertEqual(client_ip(two), client_ip(one))
        self.assertNotEqual(client_ip(other), client_ip(one))
        self.assertEqual(client_ip(request(client="203.0.113.7")), "203.0.113.7")

    def test_idle_limit_keys_are_swept_and_the_table_is_bounded(self):
        limiter = RateLimiter(max_keys=300)
        with patch("open_connectors.oauth.server.time.monotonic", return_value=1.0):
            self.assertTrue(limiter.allow("old", "address", 1, 1))
        with patch("open_connectors.oauth.server.time.monotonic", return_value=3.0):
            for number in range(255):
                limiter.allow("new", str(number), 1, 60)
        self.assertNotIn(("old", "address"), limiter._hits)
        bounded = RateLimiter(max_keys=32)
        for number in range(40):
            bounded.allow("new", str(number), 1, 60)
        self.assertLessEqual(len(bounded._hits), 32)

    def test_a_new_sign_in_replaces_only_the_oldest_untouched_one(self):
        auth = self.auth(max_open_flows=2)
        first = auth.store.new_flow({"name": "first"}, max_open_flows=2)
        kept = auth.store.new_flow({"name": "kept"}, max_open_flows=2)
        auth.store.touch_flow(kept)
        newest = auth.store.new_flow({"name": "newest"}, max_open_flows=2)
        self.assertIsNone(auth.store.get_flow(first))
        self.assertEqual(auth.store.get_flow(kept)["name"], "kept")
        self.assertEqual(auth.store.get_flow(newest)["name"], "newest")
        auth.store.touch_flow(newest)
        with self.assertRaises(StoreError):
            auth.store.new_flow({"name": "refused"}, max_open_flows=2)

    async def test_successful_office_requests_do_not_spend_the_failure_budget(self):
        auth = self.auth(max_open_flows=100)
        self.save_client(auth)
        for _ in range(65):
            answer = await auth.authorize(self.authorize_request())
            self.assertEqual(answer.status_code, 302)
        body = json.dumps({"redirect_uris": ["https://assistant.example/callback"],
                           "token_endpoint_auth_method": "none"}).encode()
        for _ in range(25):
            answer = await auth.register(request("POST", "/register", body=body))
            self.assertEqual(answer.status_code, 201)

    async def test_one_sign_in_does_not_spend_anothers_step_budget(self):
        auth = self.auth()
        flows = []
        for number in range(2):
            cookie = f"cookie-{number}"
            csrf = f"csrf-{number}"
            flow_id = auth.store.new_flow({"step": "server", "csrf": csrf, "cookie_check": digest(cookie)})
            flows.append((flow_id, cookie, csrf))
        with patch.object(auth, "_check_server", AsyncMock(return_value=Response(status_code=303))):
            first = flows[0]
            for _ in range(30):
                answer = await auth.post_server(form_request(auth, *first))
                self.assertEqual(answer.status_code, 303)
            answer = await auth.post_server(form_request(auth, *flows[1]))
        self.assertEqual(answer.status_code, 303)

    async def test_a_limit_answer_says_when_to_try_again(self):
        auth = self.auth()
        for _ in range(21):
            answer = await auth.register(request("POST", "/register", body=b"not-json"))
        self.assertEqual(answer.status_code, 429)
        self.assertEqual(answer.headers.get("retry-after"), "3600")

    def test_the_bundled_proxy_has_its_own_ipv6_path(self):
        compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("enable_ipv6: true", compose)
        self.assertGreaterEqual(compose.count("ipv6_address:"), 2)
        self.assertIn("${SUBNET6", compose)
        command = next(line for line in compose.splitlines() if "--forwarded-allow-ips" in line)
        self.assertNotIn("}.1,", command)


if __name__ == "__main__":
    unittest.main()
