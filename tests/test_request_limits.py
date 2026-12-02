"""Small, bounded request bodies on every public form endpoint. No network."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import Response

from open_connectors.config import Settings
from open_connectors.oauth.server import AuthServer, digest
from open_connectors.store import Store


class App:
    def __init__(self, name: str):
        self.NAME = name


def post(path: str, body: bytes, content_type: str, *, flow_id: str | None = None,
         cookie: tuple[str, str] | None = None, content_length: int | None = None) -> Request:
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    headers = [(b"content-type", content_type.encode("ascii"))]
    if content_length is not None:
        headers.append((b"content-length", str(content_length).encode("ascii")))
    if cookie:
        headers.append((b"cookie", f"{cookie[0]}={cookie[1]}".encode("ascii")))
    scope = {
        "type": "http", "method": "POST", "path": path, "headers": headers,
        "client": ("203.0.113.7", 1), "query_string": b"",
    }
    if flow_id:
        scope["path_params"] = {"flow_id": flow_id}
    return Request(scope, receive)


class RequestLimits(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.box = tempfile.TemporaryDirectory()
        settings = Settings(
            public_url="https://connector.example.org",
            state_dir=Path(self.box.name),
            source_url="https://example.org/source",
        )
        self.store = Store(Path(self.box.name) / "connector.sqlite")
        self.auth = AuthServer(settings, self.store, App(settings.app))

    def tearDown(self):
        self.store.close()
        self.box.cleanup()

    async def test_registration_is_json_and_bounded_before_parsing(self):
        too_large = json.dumps({
            "redirect_uris": ["https://assistant.example/cb"],
            "padding": "x" * (64 * 1024),
        }).encode()
        cases = (
            (too_large, "application/json", None, 413),
            (b"{}", "application/json", 64 * 1024 + 1, 413),
            (b'{"redirect_uris":["https://assistant.example/cb"]}', "text/plain", None, 415),
        )
        for body, content_type, content_length, status in cases:
            with self.subTest(content_type=content_type, content_length=content_length):
                refused = await self.auth.register(post(
                    "/register", body, content_type, content_length=content_length,
                ))
                self.assertEqual(refused.status_code, status)

        accepted = await self.auth.register(post(
            "/register", b'{"redirect_uris":["https://assistant.example/cb"],'
            b'"token_endpoint_auth_method":"none"}', "application/json",
        ))
        self.assertEqual(accepted.status_code, 201)

    async def test_protocol_forms_are_urlencoded_utf8_and_bounded(self):
        oversized = urlencode({"token": "x" * (64 * 1024)}).encode()
        multipart = b"--x\r\nContent-Disposition: form-data; name=token\r\n\r\nx\r\n--x--\r\n"
        for endpoint in (self.auth.token, self.auth.revoke):
            with self.subTest(endpoint=endpoint.__name__, case="size"):
                answer = await endpoint(post(f"/{endpoint.__name__}", oversized,
                                             "application/x-www-form-urlencoded"))
                self.assertEqual(answer.status_code, 413)
            with self.subTest(endpoint=endpoint.__name__, case="multipart"):
                answer = await endpoint(post(f"/{endpoint.__name__}", multipart,
                                             "multipart/form-data; boundary=x"))
                self.assertEqual(answer.status_code, 415)
            with self.subTest(endpoint=endpoint.__name__, case="charset"):
                answer = await endpoint(post(f"/{endpoint.__name__}", b"token=x",
                                             "application/x-www-form-urlencoded; charset=punycode"))
                self.assertEqual(answer.status_code, 415)

    async def test_page_forms_are_bounded_before_parsing(self):
        cookie_value = "cookie-value"
        csrf = "csrf-value"
        flow_id = self.store.new_flow({"cookie_check": digest(cookie_value), "csrf": csrf})
        cookie = (self.auth._cookie_name(flow_id), cookie_value)
        cases = (
            (urlencode({"csrf": csrf, "padding": "x" * (64 * 1024)}).encode(),
             "application/x-www-form-urlencoded", 413),
            (b"--x\r\nContent-Disposition: form-data; name=csrf\r\n\r\ncsrf-value\r\n--x--\r\n",
             "multipart/form-data; boundary=x", 415),
            (urlencode({"csrf": csrf}).encode(),
             "application/x-www-form-urlencoded; charset=punycode", 415),
        )
        for body, content_type, status in cases:
            with self.subTest(content_type=content_type):
                answer = await self.auth._checked_post(post(
                    f"/connect/{flow_id}/server", body, content_type,
                    flow_id=flow_id, cookie=cookie,
                ))
                self.assertTrue(isinstance(answer, Response), type(answer).__name__)
                self.assertEqual(answer.status_code, status)

        accepted = await self.auth._checked_post(post(
            f"/connect/{flow_id}/server", urlencode({"csrf": csrf}).encode(),
            "application/x-www-form-urlencoded", flow_id=flow_id, cookie=cookie,
        ))
        self.assertIsInstance(accepted, tuple)

    def test_connector_container_has_a_memory_ceiling(self):
        compose = (Path(__file__).parents[1] / "compose.yaml").read_text(encoding="utf-8")
        self.assertIn("mem_limit: 512m", compose)


if __name__ == "__main__":
    unittest.main()
