"""An address that does not exist is told apart from a name service that is silent for a moment. No network.

Cause (26 Dec 2026): every failure of the name service gave ``not_found``, "No server answers at this address." Whoever
reads it could not know whether the address has to be changed or trying again helps. A plain system error gave no page.
"""
import base64
import errno
import hashlib
import os
import re
import socket
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from starlette.testclient import TestClient

from open_connectors import net

APP_NAME = tomllib.loads((Path(__file__).parents[1] / "pyproject.toml").read_text())["project"]["name"].removeprefix("open-mcp-")
PUBLIC = "https://connector.example.test"
CALLBACK = "https://claude.ai/api/mcp/auth_callback"
TYPED = "odoo.typo.example.test"
NO_SUCH_NAME = "No server answers at this address."
TRY_AGAIN = "The server at this address did not answer."
TOO_SLOW = "The server took too long to answer. Try again."


def fails(error):
    def answer(*_args, **_kwargs):
        raise error
    return answer


def slow(*_args, **_kwargs):
    time.sleep(0.3)
    return []


WRONG_ADDRESS = {name: fails(socket.gaierror(getattr(socket, name), "made up"))
                 for name in ("EAI_NONAME", "EAI_NODATA") if hasattr(socket, name)}
# EAI_SYSTEM never comes as a gaierror: Python turns it into the system's own OSError.
NO_ANSWER = {name: fails(socket.gaierror(getattr(socket, name), "made up")) for name in ("EAI_AGAIN", "EAI_FAIL", "EAI_MEMORY")}
NO_ANSWER["system error"] = fails(OSError(errno.EMFILE, "made up"))
NO_ANSWER["connection refused"] = fails(ConnectionRefusedError(errno.ECONNREFUSED, "made up"))
NO_ANSWER["too slow"] = slow


class Reason(unittest.IsolatedAsyncioTestCase):
    async def reason(self, answer):
        with patch.object(net, "PROBE_TIMEOUT", 0.05), patch.object(socket, "getaddrinfo", side_effect=answer):
            with self.assertRaises(net.AddressError) as refused:
                await net.resolve_public(TYPED)
        return refused.exception.code

    async def test_only_the_name_services_own_word_blames_the_address(self):
        for name, answer in WRONG_ADDRESS.items():
            with self.subTest(name):
                self.assertEqual(await self.reason(answer), "not_found")

    async def test_a_silent_slow_or_broken_name_service_does_not_blame_the_address(self):
        for name, answer in NO_ANSWER.items():
            with self.subTest(name):
                self.assertEqual(await self.reason(answer), "unreachable")

    async def test_a_name_no_name_service_can_be_asked_for_is_a_wrong_address(self):
        self.assertEqual(await self.reason(fails(UnicodeError("label too long"))), "not_found")

    async def test_a_full_waiting_line_does_not_blame_the_address(self):
        import asyncio
        full = asyncio.Semaphore(1)
        await full.acquire()
        with patch.dict(net._DNS_LIMITERS, {asyncio.get_running_loop(): full}):
            self.assertEqual(await self.reason(fails(AssertionError("must not be asked"))), "unreachable")


class Page(unittest.TestCase):
    """Continue on the real first page, with the real app part; only the name service is made up."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.tmp.cleanup)
        conf = Path(cls.tmp.name) / "config.toml"
        conf.write_text(f'public_url = "{PUBLIC}"\napp = "{APP_NAME}"\nstate_dir = "{cls.tmp.name}/state"\n'
                        'source_url = "https://code.example.org/open-connectors"\n')
        from open_connectors import config, server
        with patch.dict(os.environ, {"OPEN_CONNECTORS_JOURNAL": f"{cls.tmp.name}/journal.sqlite"}):
            cls.application = server.Application(config.load(conf))
            cls.client = cls.enterClassContext(TestClient(cls.application, base_url=PUBLIC, follow_redirects=False,
                                                          raise_server_exceptions=False))
        made = cls.client.post("/register", json={"redirect_uris": [CALLBACK], "client_name": "Claude",
                                                  "token_endpoint_auth_method": "none",
                                                  "grant_types": ["authorization_code", "refresh_token"]})
        cls.client_id = made.json()["client_id"]

    def page(self, answer, limit=net.PROBE_TIMEOUT):
        challenge = base64.urlsafe_b64encode(hashlib.sha256(b"v" * 64).digest()).rstrip(b"=").decode()
        start = self.client.get("/authorize", params={
            "response_type": "code", "client_id": self.client_id, "redirect_uri": CALLBACK, "code_challenge": challenge,
            "code_challenge_method": "S256", "state": "s", "resource": f"{PUBLIC}/mcp"})
        self.assertEqual(start.status_code, 302, start.text)
        path = start.headers["location"]
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.client.get(path).text).group(1)
        with patch.object(net, "PROBE_TIMEOUT", limit), patch.object(socket, "getaddrinfo", side_effect=answer):
            said = self.client.post(path + "/server", data={"csrf": csrf, "address": TYPED}, headers={"sec-fetch-site": "same-origin"})
        words = re.search(r'id="address-err"[^>]*>([^<]+)<', said.text)
        return said.status_code, words and words.group(1)

    def test_the_page_says_which_of_the_two_it_is(self):
        for answers, words in ((WRONG_ADDRESS, NO_SUCH_NAME), (NO_ANSWER, TRY_AGAIN)):
            for name, answer in answers.items():
                if answer is not slow:
                    with self.subTest(name):
                        self.assertEqual(self.page(answer), (400, words))

    def test_the_page_says_try_again_when_the_name_service_is_too_slow(self):
        # The limit of the lookup and the limit of the whole visit are the same: either may end first.
        self.assertIn(self.page(slow, limit=0.05), [(400, TRY_AGAIN), (400, TOO_SLOW)])


if __name__ == "__main__":
    unittest.main()
