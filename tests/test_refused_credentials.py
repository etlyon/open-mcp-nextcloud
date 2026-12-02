"""Refused Nextcloud credentials stop locally before they can affect colleagues."""
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import Response

from open_connectors.apps.nextcloud import adapter, tools
from open_connectors.config import Settings
from open_connectors.oauth.server import AuthServer, CURRENT
from open_connectors.store import Connection, Store, digest
from tests.fake_nextcloud import FakeNextcloud, HOST, LOGIN_NAME


def key_request(auth, flow_id, cookie, csrf):
    body = urlencode({"csrf": csrf, "key": "wrong-password", "user": "alice"}).encode()
    headers = [(b"content-type", b"application/x-www-form-urlencoded"),
               (b"content-length", str(len(body)).encode()),
               (b"sec-fetch-site", b"same-origin"),
               (b"cookie", f"{auth._cookie_name(flow_id)}={cookie}".encode())]
    sent = False

    async def receive():
        nonlocal sent
        chunk = b"" if sent else body
        sent = True
        return {"type": "http.request", "body": chunk, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": f"/connect/{flow_id}/key",
                    "path_params": {"flow_id": flow_id}, "headers": headers,
                    "client": ("203.0.113.7", 1), "query_string": b""}, receive)


class RefusedCredentials(unittest.IsolatedAsyncioTestCase):
    def auth(self):
        box = tempfile.TemporaryDirectory()
        self.addCleanup(box.cleanup)
        settings = Settings(public_url="https://connector.example.org", state_dir=Path(box.name),
                            source_url="https://example.org/source")
        auth = AuthServer(settings, Store(Path(box.name) / "state.sqlite"), adapter)
        auth._failed = lambda request, flow_id, flow, code, status=400: Response(status_code=status)
        return auth

    @staticmethod
    def flow(auth, server):
        cookie = "cookie-" + server
        csrf = "csrf-" + server
        flow_id = auth.store.new_flow({"step": "key", "csrf": csrf, "cookie_check": digest(cookie),
                                       "server_url": f"https://{server}", "server_host": server,
                                       "attempts": 0})
        return flow_id, cookie, csrf

    async def test_one_servers_refused_pastes_stop_before_another_request(self):
        auth = self.auth()
        refused = adapter.CheckError("password_refused")
        with patch.object(adapter, "identify", AsyncMock(side_effect=refused)) as identify:
            for number in range(3):
                answer = await auth.post_key(key_request(auth, *self.flow(auth, f"one.example")))
                self.assertEqual(answer.status_code, 400, number)
            answer = await auth.post_key(key_request(auth, *self.flow(auth, "one.example")))
            self.assertEqual(answer.status_code, 429)
            self.assertEqual(answer.headers["retry-after"], "600")
            other = await auth.post_key(key_request(auth, *self.flow(auth, "two.example")))
        self.assertEqual(other.status_code, 400)
        self.assertEqual(identify.await_count, 4)

    async def test_a_refused_connection_is_not_sent_again_but_another_connection_can_try(self):
        fake = FakeNextcloud()
        fake.reset()
        fake.passwords.clear()
        saved = tools.TRANSPORT
        tools.TRANSPORT = fake.transport
        tools.REFUSED_CREDENTIALS.clear()
        first = Connection(conn_id="c-one", app="nextcloud", server=f"https://{HOST}", remote_user="alice",
                           client_id="t", resource="r", display={},
                           secret={"login_name": LOGIN_NAME, "app_password": "refused"}, scope="read")
        second = Connection(conn_id="c-two", app="nextcloud", server=f"https://{HOST}", remote_user="alice",
                            client_id="t", resource="r", display={},
                            secret={"login_name": LOGIN_NAME, "app_password": "refused"}, scope="read")
        token = CURRENT.set(first)
        try:
            first_answer = await tools.nextcloud_list(tools.ListInput())
            sent = len(fake.requests)
            second_answer = await tools.nextcloud_list(tools.ListInput())
            self.assertEqual(len(fake.requests), sent)
            tools.REFUSED_CREDENTIALS["c-one"] = time.monotonic() - 1
            await tools.nextcloud_list(tools.ListInput())
            self.assertEqual(len(fake.requests), sent + 1)
            CURRENT.set(second)
            await tools.nextcloud_list(tools.ListInput())
            self.assertEqual(len(fake.requests), sent + 2)
        finally:
            CURRENT.reset(token)
            tools.TRANSPORT = saved
            tools.REFUSED_CREDENTIALS.clear()
        self.assertIn("connect Nextcloud again", first_answer)
        self.assertIn("connect Nextcloud again", second_answer)


if __name__ == "__main__":
    unittest.main()
