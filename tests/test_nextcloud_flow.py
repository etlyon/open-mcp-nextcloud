"""Nextcloud end to end in one process: address → Grant access (Login Flow v2) or a pasted
app password → connected → tools → revoke deletes the app password.

The person's Nextcloud is the in-process fake in tests/fake_nextcloud.py (no network).
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
import hashlib
import html as htmllib
import json
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from open_connectors.store import Grant, StoreError, _unwrap, digest
from tests.fake_nextcloud import FLOW_TOKEN, HOST, LOGIN_NAME, OTHER_HOST, POLL_TOKEN, FakeNextcloud

PUBLIC = "https://nextcloud.connector.test"
CLAUDE_CB = "https://claude.ai/api/mcp/auth_callback"
PASTED = "pasted-" + "p" * 40
FAKE = FakeNextcloud()


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def csrf_of(page: str) -> str:
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


def back_link(page: str) -> str:
    return htmllib.unescape(re.search(r'<a class="primary" href="([^"]+)"', page).group(1))


def visible(page: str) -> str:
    page = re.sub(r'<p class="foot">.*?</p>', " ", page, flags=re.S)
    return " ".join(re.sub(r"<style>.*?</style>|<[^>]+>", " ", page, flags=re.S).split())


class NextcloudFlow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        conf = Path(cls.tmp.name) / "config.toml"
        conf.write_text(f'public_url = "{PUBLIC}"\napp = "nextcloud"\nstate_dir = "{cls.tmp.name}/state"\n'
                        f'source_url = "https://code.example.org/open-connectors"\n')
        os.environ["OPEN_CONNECTORS_JOURNAL"] = f"{cls.tmp.name}/journal.sqlite"
        from open_connectors import config, server
        from open_connectors.apps.nextcloud import adapter, tools
        from open_connectors.oauth import server as oauth_server
        cls.oauth = oauth_server
        cls.saved = (adapter.TRANSPORT, tools.TRANSPORT, oauth_server.POLL_SECONDS, oauth_server.POLL_PER_HOST)
        adapter.TRANSPORT = FAKE.transport
        tools.TRANSPORT = FAKE.transport
        oauth_server.POLL_SECONDS = 0.0
        oauth_server.POLL_PER_HOST = 10 ** 9
        cls.application = server.Application(config.load(conf))
        cls.client = TestClient(cls.application, base_url=PUBLIC, follow_redirects=False)
        cls.client.__enter__()

    @classmethod
    def tearDownClass(cls):
        from open_connectors.apps.nextcloud import adapter, tools
        adapter.TRANSPORT, tools.TRANSPORT, cls.oauth.POLL_SECONDS, cls.oauth.POLL_PER_HOST = cls.saved
        cls.client.__exit__(None, None, None)
        cls.tmp.cleanup()

    def setUp(self):
        FAKE.reset()
        self.application.auth.limits = self.oauth.RateLimiter()
        self.application.auth._waiting.clear()

    # ------------------------------------------------------------------ helpers
    def register(self, redirect=CLAUDE_CB, name="Claude"):
        r = self.client.post("/register", json={"redirect_uris": [redirect], "client_name": name,
                                                "token_endpoint_auth_method": "none",
                                                "grant_types": ["authorization_code", "refresh_token"]})
        self.assertEqual(r.status_code, 201, r.text)
        return r.json()["client_id"]

    def start(self, client_id, redirect=CLAUDE_CB, resource=f"{PUBLIC}/mcp"):
        verifier, challenge = pkce()
        r = self.client.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": redirect,
                                                  "code_challenge": challenge, "code_challenge_method": "S256",
                                                  "state": "st-1", "resource": resource, "scope": "read write send"})
        self.assertEqual(r.status_code, 302, r.text)
        return verifier, r.headers["location"]

    def to_key_step(self, client_id, address=f"https://{HOST}/apps/files/files?dir=/&fileid=2", redirect=CLAUDE_CB):
        verifier, path = self.start(client_id, redirect=redirect)
        page = self.client.get(path)
        self.assertIn('placeholder="cloud.example.com"', page.text)
        self.assertIn("Nextcloud web address", page.text)
        r = self.client.post(path + "/server", data={"csrf": csrf_of(page.text), "address": address})
        self.assertEqual(r.status_code, 303, r.text)
        return verifier, path, csrf_of(page.text)

    def tokens(self, client_id, page, verifier, redirect=CLAUDE_CB):
        q = parse_qs(urlsplit(back_link(page)).query)
        self.assertEqual(q["iss"], [PUBLIC])
        r = self.client.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                             "redirect_uri": redirect, "code_verifier": verifier, "client_id": client_id})
        self.assertEqual(r.status_code, 200, r.text)
        return r.json()

    def mcp(self, token, method, params=None, rid=1):
        return self.client.post("/mcp", json={"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
                                headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream",
                                         "MCP-Protocol-Version": "2025-11-25"})

    # ------------------------------------------------------------------ Grant access (Login Flow v2)
    def test_global_server_list_applies_only_without_the_callback_opt_in(self):
        from open_connectors import config
        callback = "https://assistant.example.org/oauth/return"
        conf = Path(self.tmp.name) / "assistant-server-policy.toml"
        conf.write_text(f'public_url = "{PUBLIC}"\nsource_url = "https://code.example.org/connectors"\n'
                        'allowed_servers = ["listed.example.org"]\n'
                        f'[[assistant]]\nname = "Example assistant"\nredirect_uris = ["{callback}"]\n'
                        'allow_unlisted_targets = true\n')
        original = self.application.auth.s
        self.addCleanup(setattr, self.application.auth, "s", original)
        self.application.auth.s = config.load(conf)

        for redirect in (CLAUDE_CB, callback + "-other"):
            with self.subTest(unmarked_callback=redirect):
                _, path = self.start(self.register(redirect), redirect=redirect)
                csrf = csrf_of(self.client.get(path).text)
                refused = self.client.post(path + "/server", data={"csrf": csrf, "address": HOST})
                self.assertEqual(refused.status_code, 403)

        client_id = self.register(callback, "Example assistant")
        verifier, path, csrf = self.to_key_step(client_id, redirect=callback)
        connected = self.client.post(path + "/key", data={"csrf": csrf, "user": LOGIN_NAME, "key": PASTED})
        self.assertEqual(connected.status_code, 200, connected.text)
        access = self.tokens(client_id, connected.text, verifier, callback)["access_token"]
        self.assertEqual(self.mcp(access, "tools/list").status_code, 200)
        self.application.auth.s = replace(original, allowed_servers=frozenset({"listed.example.org"}))
        self.assertEqual(self.mcp(access, "tools/list").status_code, 401)

    def test_grant_access_end_to_end(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        waiting = self.client.get(path)
        self.assertEqual(waiting.status_code, 200, waiting.text)
        text = visible(waiting.text)
        self.assertIn("Connect Nextcloud to Claude", text)
        self.assertIn(f"Connecting to {HOST}", text)
        self.assertIn("Click Log in, then Grant access", text)
        self.assertIn("Come back here", text)
        self.assertIn("Paste an app password instead", text)
        self.assertNotRegex(text.lower(), r"\bmcp\b|plugin|connector|expir|month")
        # The login address is rebuilt from the checked server; the page refreshes itself, no script.
        self.assertIn(f'href="https://{HOST}/index.php/login/v2/flow/{FLOW_TOKEN}" target="_blank" rel="noopener noreferrer"',
                      waiting.text)
        self.assertIn(f'http-equiv="refresh" content="3;url=/connect/', waiting.text)
        self.assertNotIn("<script", waiting.text)
        # Nextcloud's own labels, in each language: "Log in" first, then "Grant access".
        for lang, words in (("fr", "Cliquez sur Se connecter, puis sur Autoriser l’accès"),
                            ("de", "Klicken Sie auf Anmelden, dann auf Zugriff gewähren"), ("en", "Click Log in, then Grant access")):
            self.assertIn(words, htmllib.unescape(visible(self.client.get(f"{path}?lang={lang}").text)))
        self.assertIn("default-src 'none'", waiting.headers["content-security-policy"])
        self.assertNotIn(POLL_TOKEN, waiting.text)                  # the poll token is a secret
        flow = self.application.store.get_flow(path.rsplit("/", 1)[-1])
        self.assertNotIn(POLL_TOKEN, json.dumps(flow))               # kept only sealed under the cookie key
        start = FAKE.json_requests("/index.php/login/v2")[0]
        self.assertEqual(start.headers["user-agent"], "Assistant connector")
        # Still waiting: Nextcloud answers 404, the page stays.
        again = self.client.get(path)
        self.assertEqual(again.status_code, 200)
        self.assertIn("Click Log in, then Grant access", again.text)
        # The person clicks Grant access in Nextcloud; the next refresh connects.
        FAKE.granted = True
        done = self.client.get(path)
        self.assertEqual(done.status_code, 200, done.text)
        self.assertIn('class="ok"', done.text)
        self.assertIn("Nextcloud is connected to Claude.", done.text)
        self.assertIn("Signed in as Alice Example (alice@example.org)", done.text)
        self.assertIn("Delete the app password in Nextcloud", done.text)
        self.assertEqual(FAKE.other_hosts(), set())                 # the answer's 'server' was ignored
        tok = self.tokens(client_id, done.text, verifier)
        # The tools work as that person, on that server.
        FAKE.files["Notes/todo.txt"] = (b"buy milk", "text/plain")
        FAKE.dirs.add("Notes")
        self.assertEqual(self.mcp(tok["access_token"], "initialize", {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}).status_code, 200)
        names = {t["name"] for t in self.mcp(tok["access_token"], "tools/list", rid=2).json()["result"]["tools"]}
        self.assertTrue({"nextcloud_list", "nextcloud_search", "nextcloud_read", "nextcloud_write",
                         "nextcloud_connection_status"} <= names, names)
        self.assertNotIn("nextcloud_connect", names)
        call = self.mcp(tok["access_token"], "tools/call", {"name": "nextcloud_read", "arguments": {"params": {"path": "Notes/todo.txt"}}}, rid=3).json()
        self.assertEqual(json.loads(call["result"]["content"][0]["text"])["text"], "buy milk")
        status = self.mcp(tok["access_token"], "tools/call", {"name": "nextcloud_connection_status", "arguments": {}}, rid=4).json()
        body = json.loads(status["result"]["content"][0]["text"])
        self.assertEqual(body["identity"]["user"], "alice")
        self.assertFalse(body["credential_material_exposed"])
        self.assertEqual(len(status["result"]["content"]), 1)          # no key-ending reminder for app passwords
        # Revoke = disconnect: the app password is deleted in Nextcloud too.
        granted = sorted(FAKE.passwords - {PASTED})
        self.assertEqual(len(granted), 1)
        r = self.client.post("/revoke", data={"token": tok["refresh_token"], "client_id": client_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(FAKE.deleted, granted)
        self.assertEqual(self.mcp(tok["access_token"], "tools/list", rid=5).status_code, 401)

    def test_one_sign_in_has_only_one_poll_in_flight(self):
        client_id = self.register()
        _, path, _ = self.to_key_step(client_id)
        self.client.get(path)                                  # starts the app's login flow
        started = threading.Event()
        release = threading.Event()
        calls = 0
        original = self.application.auth.app.poll_login

        async def slow_poll(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                started.set()
                await asyncio.to_thread(release.wait)
            return None

        self.application.auth.app.poll_login = slow_poll
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                first = pool.submit(self.client.get, path)
                try:
                    self.assertTrue(started.wait(2), "the first poll did not start")
                    second = self.client.get(path)
                    self.assertEqual(second.status_code, 200)
                    self.assertEqual(calls, 1)
                finally:
                    release.set()
                    self.assertEqual(first.result(timeout=2).status_code, 200)
        finally:
            release.set()
            self.application.auth.app.poll_login = original

    def test_two_first_loads_show_the_same_grant_page(self):
        client_id = self.register()
        _, path, _ = self.to_key_step(client_id)
        original = self.application.auth.app.start_login
        started = threading.Event()
        release = threading.Event()
        lock = threading.Lock()
        calls = 0

        async def two_starts(*args, **kwargs):
            nonlocal calls
            with lock:
                calls += 1
                number = calls
                if calls == 2:
                    started.set()
            await asyncio.to_thread(release.wait)
            return type("Started", (), {
                "flow_token": ("A" if number == 1 else "B") * 64,
                "poll_token": ("P" if number == 1 else "Q") * 64,
            })()

        self.application.auth.app.start_login = two_starts
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.client.get, path)
                second = pool.submit(self.client.get, path)
                self.assertTrue(started.wait(2), "both first loads did not start a login")
                release.set()
                pages = (first.result(timeout=2), second.result(timeout=2))
        finally:
            release.set()
            self.application.auth.app.start_login = original

        tokens = [re.search(r"/login/v2/flow/([A-Za-z0-9]+)", page.text).group(1) for page in pages]
        stored = self.application.store.get_flow(path.rsplit("/", 1)[-1])["login"]["flow_token"]
        self.assertEqual(calls, 2)
        self.assertEqual(tokens, [stored, stored])

    def test_a_temporary_poll_failure_keeps_the_same_login_open(self):
        original = self.application.auth.app.poll_login
        try:
            for code in ("timeout", "login_wait"):
                with self.subTest(code=code):
                    client_id = self.register()
                    _, path, _ = self.to_key_step(client_id)
                    self.client.get(path)  # starts one Nextcloud login flow
                    flow_id = path.rsplit("/", 1)[-1]
                    before = self.application.store.get_flow(flow_id)["login"]

                    async def temporary(*args, code=code, **kwargs):
                        raise self.application.auth.app.CheckError(code)

                    self.application.auth.app.poll_login = temporary
                    waiting = self.client.get(path)
                    after = self.application.store.get_flow(flow_id)["login"]

                    self.assertEqual(waiting.status_code, 200, waiting.text)
                    self.assertIn("Click Log in, then Grant access", waiting.text)
                    self.assertEqual(after["flow_token"], before["flow_token"])
                    self.assertEqual(after["poll"], before["poll"])
        finally:
            self.application.auth.app.poll_login = original

    def test_revoke_goes_ahead_when_nextcloud_fails(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        tok = self.tokens(client_id, self.client.get(path).text, verifier)
        saved = FAKE.handle
        FAKE.handle = lambda request: (_ for _ in ()).throw(RuntimeError("down"))
        try:
            from open_connectors.apps.nextcloud import adapter
            adapter.TRANSPORT = FAKE.transport
            r = self.client.post("/revoke", data={"token": tok["access_token"], "client_id": client_id})
        finally:
            FAKE.handle = saved
            adapter.TRANSPORT = FAKE.transport
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.mcp(tok["access_token"], "tools/list").status_code, 401)

    def test_login_flow_expiry_shows_try_again(self):
        client_id = self.register()
        _, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        flow_id = path.rsplit("/", 1)[-1]
        flow = self.application.store.get_flow(flow_id)
        flow["login"]["started"] = time.time() - 21 * 60          # Nextcloud forgot the login flow
        self.application.store.update_flow(flow_id, flow)
        failed = self.client.get(path)
        self.assertEqual(failed.status_code, 400)
        self.assertIn('class="fail"', failed.text)
        self.assert_not_now_form_policy(failed)
        self.assertIn("Nextcloud didn’t connect. Nothing was changed.".replace("’", "&#x27;"), failed.text.replace("’", "&#x27;"))
        self.assertIn("Access was not granted in time. Try again.", failed.text)
        self.assertIn(f'href="{path}"', failed.text)                 # Try again …
        self.client.get(path)                                        # … starts a new login flow
        self.assertEqual(len(FAKE.json_requests("/index.php/login/v2")), 2)

    def test_sign_in_stays_open_as_long_as_the_login_flow(self):
        client_id = self.register()
        _, path, _ = self.to_key_step(client_id)
        before = self.application.store._db.execute("SELECT expires FROM flows WHERE flow_id=?",
                                                    (path.rsplit("/", 1)[-1],)).fetchone()[0]
        r = self.client.get(path)
        after = self.application.store._db.execute("SELECT expires FROM flows WHERE flow_id=?",
                                                   (path.rsplit("/", 1)[-1],)).fetchone()[0]
        self.assertGreater(after, before)
        self.assertIn("__Host-oc-", r.headers.get("set-cookie", ""))

    def test_hostile_login_answers_refused(self):
        for mode in ("hostile_poll", "bad_token"):
            with self.subTest(mode=mode):
                FAKE.reset()
                FAKE.mode.add(mode)
                client_id = self.register()
                _, path, _ = self.to_key_step(client_id)
                r = self.client.get(path)
                self.assertEqual(r.status_code, 400)
                self.assertIn("Nextcloud did not start the sign-in.", r.text)
                self.assertNotIn("evil.example", r.text)
                self.assertEqual(FAKE.other_hosts(), set())

    def test_hostile_login_host_is_ignored(self):
        FAKE.mode.add("hostile_login")
        client_id = self.register()
        _, path, _ = self.to_key_step(client_id)
        r = self.client.get(path)
        self.assertEqual(r.status_code, 200)
        self.assertNotIn("evil.example", r.text)                     # rebuilt from the checked server
        self.assertIn(f"https://{HOST}/index.php/login/v2/flow/{FLOW_TOKEN}", r.text)

    def assert_not_now_form_policy(self, page, callback_origin="https://claude.ai"):
        directives = page.headers["content-security-policy"].split(";")
        form_actions = [d.split() for d in directives if d.strip().startswith("form-action ")]
        self.assertEqual(form_actions, [["form-action", "'self'", callback_origin]])

    def test_first_not_now_form_allows_only_the_selected_callback_origin(self):
        redirect = "https://assistant.example:8443/callback?kept=1"
        client = self.register(redirect, "Helper")
        _, path = self.start(client, redirect=redirect)
        page = self.client.get(path)
        self.assertEqual(page.status_code, 200)
        self.assertIn(f'action="{path}/cancel"', page.text)
        self.assert_not_now_form_policy(page, "https://assistant.example:8443")

        first = self.client.post(path + "/cancel", data={"csrf": csrf_of(page.text)})
        self.assertEqual(first.status_code, 303)
        returned = urlsplit(first.headers["location"])
        self.assertEqual((returned.scheme, returned.netloc, returned.path),
                         ("https", "assistant.example:8443", "/callback"))
        self.assertEqual(parse_qs(returned.query)["error"], ["access_denied"])
        replay = self.client.post(path + "/cancel", data={"csrf": csrf_of(page.text)})
        self.assertEqual(replay.status_code, 303)
        self.assertEqual(replay.headers["location"], first.headers["location"])

    def test_cancel_after_grant_deletes_the_app_password(self):
        # An assistant we do not know: Grant access, then "Allow?", then Not now.
        client_id = self.register(redirect="https://assistant.example/cb", name="Helper")
        verifier, challenge = pkce()
        r = self.client.get("/authorize", params={"response_type": "code", "client_id": client_id,
                                                  "redirect_uri": "https://assistant.example/cb", "code_challenge": challenge,
                                                  "code_challenge_method": "S256"})
        path = r.headers["location"]
        page = self.client.get(path).text
        self.client.post(path + "/server", data={"csrf": csrf_of(page), "address": HOST})
        self.client.get(path)
        FAKE.granted = True
        moved = self.client.get(path)
        self.assertEqual(moved.status_code, 303)
        page = self.client.get(path)
        self.assert_not_now_form_policy(page, "https://assistant.example")
        allow = page.text
        self.assertIn("Allow “Helper”?", allow)
        self.assertIn("as Alice Example (alice@example.org)", allow)
        granted = sorted(FAKE.passwords - {PASTED})
        r = self.client.post(path + "/cancel", data={"csrf": csrf_of(allow)})
        self.assertEqual(r.status_code, 303)
        self.assertIn("error=access_denied", r.headers["location"])
        self.assertEqual(FAKE.deleted, granted)

    def test_cancel_while_waiting_deletes_nothing(self):
        client_id = self.register()
        _, path, csrf = self.to_key_step(client_id)
        waiting = self.client.get(path)
        self.assert_not_now_form_policy(waiting)
        r = self.client.post(path + "/cancel", data={"csrf": csrf})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(FAKE.deleted, [])

    def test_repeat_cancel_returns_the_same_decline_without_reopening_the_flow(self):
        path, csrf = self.unknown_assistant_waiting()
        FAKE.granted = True
        self.assertEqual(self.client.get(path).status_code, 303)
        granted = FAKE.granted_password
        cancel = path + "/cancel"
        form = {"csrf": csrf}

        first = self.client.post(cancel, data=form)
        replay = self.client.post(cancel, data=form)
        self.assertEqual(first.status_code, 303)
        self.assertEqual(replay.status_code, 303)
        self.assertEqual(replay.headers["location"], first.headers["location"])
        self.assertEqual(parse_qs(urlsplit(replay.headers["location"]).query)["error"], ["access_denied"])
        self.assertEqual(FAKE.deleted, [granted])
        flow_id = path.rsplit("/", 1)[-1]
        self.assertIsNone(self.application.store.get_flow(flow_id))
        self.assertEqual(self.client.get(path).status_code, 400)
        self.assertEqual(self.client.post(path + "/allow", data=form).status_code, 400)
        self.assertEqual(self.client.post(cancel, data={"csrf": "different"}).status_code, 400)
        self.assertEqual(self.client.post(cancel, data=form, headers={"sec-fetch-site": "cross-site"}).status_code, 403)
        with TestClient(self.application, base_url=PUBLIC, follow_redirects=False) as other:
            self.assertEqual(other.post(cancel, data=form).status_code, 400)

    def test_overlapping_cancels_wait_for_one_cleanup(self):
        path, csrf = self.unknown_assistant_waiting()
        FAKE.granted = True
        self.assertEqual(self.client.get(path).status_code, 303)
        granted = FAKE.granted_password
        original = self.application.auth._drop_granted
        entered = threading.Event()
        release = threading.Event()
        calls = []

        async def hold_cleanup(*args):
            calls.append(args[0])
            entered.set()
            await asyncio.to_thread(release.wait, 4)
            await original(*args)

        cancel = path + "/cancel"
        form = {"csrf": csrf}
        with patch.object(self.application.auth, "_drop_granted", hold_cleanup):
            with ThreadPoolExecutor(max_workers=2) as pool:
                first = pool.submit(self.client.post, cancel, data=form)
                try:
                    self.assertTrue(entered.wait(4), "cancellation never entered cleanup")
                    second = pool.submit(self.client.post, cancel, data=form)
                    self.assertEqual(self.client.post(path + "/allow", data=form).status_code, 400)
                finally:
                    release.set()
                results = [first.result(5), second.result(5)]
        self.assertEqual([result.status_code for result in results], [303, 303])
        self.assertEqual(results[0].headers["location"], results[1].headers["location"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(FAKE.deleted, [granted])

    def unknown_assistant_waiting(self):
        """An assistant we do not know (it stops at "Allow?"), waiting for Grant access on HOST."""
        client_id = self.register(redirect="https://assistant.example/cb", name="Helper")
        verifier, challenge = pkce()
        r = self.client.get("/authorize", params={"response_type": "code", "client_id": client_id,
                                                  "redirect_uri": "https://assistant.example/cb", "code_challenge": challenge,
                                                  "code_challenge_method": "S256"})
        path = r.headers["location"]
        page = self.client.get(path).text
        self.client.post(path + "/server", data={"csrf": csrf_of(page), "address": HOST})
        self.client.get(path)
        return path, csrf_of(page)

    def test_change_after_grant_never_sends_the_password_elsewhere(self):
        # A stale page of the same sign-in posts Change after the grant, then another server, then Not now.
        path, csrf = self.unknown_assistant_waiting()
        FAKE.granted = True
        self.assertEqual(self.client.get(path).status_code, 303)        # granted → "Allow?"
        granted = FAKE.granted_password
        self.assertEqual(self.client.post(path + "/change", data={"csrf": csrf}).status_code, 303)
        self.assertIn("Allow “Helper”?", self.client.get(path).text)    # Change does nothing on "Allow?"
        self.client.post(path + "/server", data={"csrf": csrf, "address": OTHER_HOST})
        self.client.get(path + "?how=paste")
        self.client.post(path + "/key", data={"csrf": csrf, "user": LOGIN_NAME, "key": PASTED})
        r = self.client.post(path + "/cancel", data={"csrf": csrf})
        self.assertEqual(r.status_code, 303)
        self.assertEqual(FAKE.deleted, [granted])                       # deleted on the server that made it …
        self.assertEqual([q.url.path for q in FAKE.requests if q.url.host == OTHER_HOST], [])   # … never elsewhere
        self.assertIn(PASTED, FAKE.passwords)                           # a pasted password is never deleted

    def test_leaving_right_after_grant_access_deletes_the_app_password(self):
        # The person clicks Grant access, then Not now (or Change) before the next refresh asked.
        for action in ("cancel", "change"):
            with self.subTest(action=action):
                FAKE.reset()
                client_id = self.register()
                _, path, csrf = self.to_key_step(client_id)
                self.client.get(path)
                FAKE.granted = True
                granted = FAKE.granted_password
                r = self.client.post(path + "/" + action, data={"csrf": csrf})
                self.assertEqual(r.status_code, 303)
                self.assertEqual(FAKE.deleted, [granted])
                self.assertNotIn(granted, FAKE.passwords)
                if action == "change":
                    self.assertIn("Nextcloud web address", self.client.get(path).text)

    def test_leaving_during_the_identity_check_does_not_finish_the_sign_in(self):
        for action in ("cancel", "change"):
            with self.subTest(action=action):
                FAKE.reset()
                client_id = self.register()
                _, path, csrf = self.to_key_step(client_id)
                self.client.get(path)
                FAKE.granted = True
                granted = FAKE.granted_password
                started = threading.Event()
                release = threading.Event()
                original = self.application.auth.app.identify

                async def slow_identity(*args, **kwargs):
                    started.set()
                    await asyncio.to_thread(release.wait)
                    return await original(*args, **kwargs)

                before = self.application.store._db.execute("SELECT COUNT(*) FROM connections").fetchone()[0]
                self.application.auth.app.identify = slow_identity
                try:
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        refresh = pool.submit(self.client.get, path)
                        self.assertTrue(started.wait(2), "the identity check did not start")
                        leaving = self.client.post(path + "/" + action, data={"csrf": csrf})
                        self.assertEqual(leaving.status_code, 303, leaving.text)
                        release.set()
                        stale = refresh.result(timeout=2)
                finally:
                    release.set()
                    self.application.auth.app.identify = original

                after = self.application.store._db.execute("SELECT COUNT(*) FROM connections").fetchone()[0]
                self.assertEqual(after, before)
                self.assertNotIn(granted, FAKE.passwords)
                self.assertNotIn("is connected", stale.text)
                if action == "cancel":
                    self.assertIn("error=access_denied", leaving.headers["location"])
                else:
                    self.assertIn("Nextcloud web address", self.client.get(path).text)

    def test_change_during_failed_identity_cleanup_keeps_the_address_step(self):
        client_id = self.register()
        _, path, csrf = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        granted = FAKE.granted_password
        deleting = threading.Event()
        release = threading.Event()
        original_identify = self.application.auth.app.identify
        original_disconnect = self.application.auth.app.on_disconnect

        async def refused_identity(*args, **kwargs):
            raise self.application.auth.app.CheckError("password_refused")

        async def slow_disconnect(*args, **kwargs):
            deleting.set()
            await asyncio.to_thread(release.wait)
            return await original_disconnect(*args, **kwargs)

        self.application.auth.app.identify = refused_identity
        self.application.auth.app.on_disconnect = slow_disconnect
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                refresh = pool.submit(self.client.get, path)
                self.assertTrue(deleting.wait(2), "the granted password delete did not start")
                changed = self.client.post(path + "/change", data={"csrf": csrf})
                self.assertEqual(changed.status_code, 303, changed.text)
                release.set()
                stale = refresh.result(timeout=2)
        finally:
            release.set()
            self.application.auth.app.identify = original_identify
            self.application.auth.app.on_disconnect = original_disconnect

        flow = self.application.store.get_flow(path.rsplit("/", 1)[-1])
        self.assertEqual(flow["step"], "server")
        self.assertIsNone(flow.get("login"))
        self.assertNotIn(granted, FAKE.passwords)
        self.assertNotIn("didn’t connect", stale.text)
        self.assertIn("Nextcloud web address", self.client.get(path).text)

    def test_a_failed_granted_identity_check_removes_the_app_password(self):
        client_id = self.register()
        _, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        granted = FAKE.granted_password
        original_identify = self.application.auth.app.identify

        async def unreadable_identity(*args, **kwargs):
            raise RuntimeError("stood-in unreadable identity answer")

        self.application.auth.app.identify = unreadable_identity
        try:
            failed = self.client.get(path)
        finally:
            self.application.auth.app.identify = original_identify

        self.assertEqual(failed.status_code, 400)
        self.assertNotIn(granted, FAKE.passwords)
        self.assertEqual(FAKE.deleted, [granted])

    def test_paste_after_grant_access_deletes_only_the_granted_one(self):
        # Grant access was clicked in Nextcloud, but the person pasted an app password instead.
        path, csrf = self.unknown_assistant_waiting()
        FAKE.granted = True
        granted = FAKE.granted_password
        self.client.get(path + "?how=paste")
        ok = self.client.post(path + "/key", data={"csrf": csrf, "user": LOGIN_NAME, "key": PASTED})
        self.assertEqual(ok.status_code, 303)                            # → "Allow?"
        self.assertEqual(FAKE.deleted, [granted])                        # the unused grant does not stay behind
        self.client.post(path + "/cancel", data={"csrf": csrf})
        self.assertEqual(FAKE.deleted, [granted])                        # the pasted password is the person's own
        self.assertIn(PASTED, FAKE.passwords)

    def test_revoke_with_an_expired_access_token_deletes_the_app_password(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        granted = FAKE.granted_password
        tok = self.tokens(client_id, self.client.get(path).text, verifier)
        self.application.store._db.execute("UPDATE tokens SET expires=? WHERE kind='access'", (time.time() - 10,))
        r = self.client.post("/revoke", data={"token": tok["access_token"], "client_id": client_id})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(FAKE.deleted, [granted])

    def test_revoke_after_the_sweep_still_deletes_the_app_password(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        granted = FAKE.granted_password
        tok = self.tokens(client_id, self.client.get(path).text, verifier)
        self.application.store._db.execute("UPDATE tokens SET expires=? WHERE kind='access'", (time.time() - 10,))
        self.application.store.sweep()

        revoked = self.client.post("/revoke", data={"token": tok["access_token"], "client_id": client_id})
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(FAKE.deleted, [granted])
        refreshed = self.client.post("/token", data={"grant_type": "refresh_token",
                                                      "refresh_token": tok["refresh_token"],
                                                      "client_id": client_id})
        self.assertEqual(refreshed.status_code, 400)

    def test_refused_code_exchange_deletes_the_app_password(self):
        for case in ("pkce", "resource"):
            with self.subTest(case=case):
                FAKE.reset()
                client_id = self.register()
                verifier, path, _ = self.to_key_step(client_id)
                self.client.get(path)
                FAKE.granted = True
                done = self.client.get(path).text
                code = parse_qs(urlsplit(back_link(done)).query)["code"][0]
                data = {"grant_type": "authorization_code", "code": code, "redirect_uri": CLAUDE_CB,
                        "code_verifier": verifier, "client_id": client_id}
                if case == "pkce":
                    data["code_verifier"] = "x" * 50
                else:
                    data["resource"] = f"{PUBLIC}/other.example.com/mcp"
                r = self.client.post("/token", data=data)
                self.assertEqual(r.status_code, 400)
                self.assertEqual(FAKE.deleted, [FAKE.granted_password])

    def test_accented_code_challenge_is_refused_at_authorize(self):
        client_id = self.register()
        refused = self.client.get("/authorize", params={
            "response_type": "code", "client_id": client_id, "redirect_uri": CLAUDE_CB,
            "code_challenge": "é" + ("a" * 42), "code_challenge_method": "S256",
            "state": "st-1", "resource": f"{PUBLIC}/mcp", "scope": "read"})
        self.assertEqual(refused.status_code, 303, refused.text)
        self.assertIn("error=invalid_request", refused.headers["location"])
        self.assertTrue(refused.headers["location"].startswith(CLAUDE_CB))

    def test_accented_code_verifier_is_refused_before_the_code_is_used(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        page = self.client.get(path).text
        code = parse_qs(urlsplit(back_link(page)).query)["code"][0]
        bad = self.client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                                "redirect_uri": CLAUDE_CB, "code_verifier": "é" + ("a" * 42),
                                                "client_id": client_id})
        self.assertEqual(bad.status_code, 400, bad.text)
        self.assertEqual(FAKE.deleted, [])
        good = self.client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                                 "redirect_uri": CLAUDE_CB, "code_verifier": verifier,
                                                 "client_id": client_id})
        self.assertEqual(good.status_code, 200, good.text)

    def test_expired_code_exchange_deletes_the_app_password(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        done = self.client.get(path).text
        code = parse_qs(urlsplit(back_link(done)).query)["code"][0]
        self.application.store._db.execute("UPDATE codes SET expires=?", (time.time() - 10,))

        r = self.client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                              "redirect_uri": CLAUDE_CB, "code_verifier": verifier,
                                              "client_id": client_id})

        self.assertEqual(r.status_code, 400)
        self.assertEqual(FAKE.deleted, [FAKE.granted_password])

    def test_old_reused_refresh_token_deletes_the_app_password(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        tokens = self.tokens(client_id, self.client.get(path).text, verifier)
        granted = FAKE.granted_password
        refreshed = self.client.post("/token", data={"grant_type": "refresh_token",
                                                       "refresh_token": tokens["refresh_token"],
                                                       "client_id": client_id})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.application.store._db.execute(
            "UPDATE tokens SET used=? WHERE kind='refresh' AND used IS NOT NULL", (time.time() - 61,))

        repeated = self.client.post("/token", data={"grant_type": "refresh_token",
                                                     "refresh_token": tokens["refresh_token"],
                                                     "client_id": client_id})

        self.assertEqual(repeated.status_code, 400)
        self.assertEqual(FAKE.deleted, [granted])

    def test_recent_refresh_retry_keeps_the_connection_usable(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        tokens = self.tokens(client_id, self.client.get(path).text, verifier)

        first = self.client.post("/token", data={"grant_type": "refresh_token",
                                                  "refresh_token": tokens["refresh_token"],
                                                  "client_id": client_id})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.mcp(tokens["access_token"], "tools/list").status_code, 200)
        other_client = self.register()
        refused = self.client.post("/token", data={"grant_type": "refresh_token",
                                                    "refresh_token": tokens["refresh_token"],
                                                    "client_id": other_client})
        self.assertEqual(refused.status_code, 400)
        retried = self.client.post("/token", data={"grant_type": "refresh_token",
                                                    "refresh_token": tokens["refresh_token"],
                                                    "client_id": client_id})
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(self.mcp(first.json()["access_token"], "tools/list").status_code, 200)
        self.assertEqual(self.mcp(retried.json()["access_token"], "tools/list").status_code, 200)
        self.assertEqual(FAKE.deleted, [])

    def test_a_replaced_refresh_cannot_open_a_database_copy(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        granted = FAKE.granted_password
        tokens = self.tokens(client_id, self.client.get(path).text, verifier)
        refreshed = self.client.post("/token", data={"grant_type": "refresh_token",
                                                      "refresh_token": tokens["refresh_token"],
                                                      "client_id": client_id})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.application.store._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        copy = sqlite3.connect(f"file:{self.application.store._path}?mode=ro", uri=True)
        row = copy.execute("SELECT conn_id, client_id, resource, scope, wrapped, family FROM tokens "
                           "WHERE token_hash=? AND kind='refresh'", (digest(tokens["refresh_token"]),)).fetchone()
        copy.close()
        try:
            data_key = _unwrap(tokens["refresh_token"], bytes(row[4]))
        except StoreError:
            data_key = None
        if data_key is not None:
            opened = self.application.store.get_connection(Grant(
                conn_id=row[0], client_id=row[1], resource=row[2], scope=row[3], data_key=data_key, family=row[5]))
            self.assertNotEqual(opened.secret.get("app_password"), granted)
        self.assertIsNone(data_key)
        self.assertEqual(self.mcp(refreshed.json()["access_token"], "tools/list").status_code, 200)

    def test_refusing_an_unknown_assistant_stops_one_already_connected(self):
        redirect = "https://unknown.example/callback"
        client_id = self.register(redirect=redirect, name="Other")
        verifier, path, _ = self.to_key_step(client_id, redirect=redirect)
        self.client.get(path)
        FAKE.granted = True
        polled = self.client.get(path)
        if polled.status_code == 303:
            polled = self.client.get(polled.headers["location"])
        if "allow" in polled.text:
            allowed = self.client.post(path + "/allow", data={"csrf": csrf_of(polled.text)})
            self.assertIn(allowed.status_code, (200, 303), allowed.text)
            polled = allowed if allowed.status_code == 200 else self.client.get(allowed.headers["location"])
        tokens = self.tokens(client_id, polled.text, verifier, redirect=redirect)
        self.assertEqual(self.mcp(tokens["access_token"], "tools/list").status_code, 200)
        listed_id = self.register()
        listed_verifier, listed_path, _ = self.to_key_step(listed_id)
        self.client.get(listed_path)
        FAKE.handed_out = False
        listed_page = self.client.get(listed_path)
        listed = self.tokens(listed_id, listed_page.text, listed_verifier)
        saved = self.application.auth.s
        try:
            self.application.auth.s = replace(saved, other_assistants=False)
            stopped = self.mcp(tokens["access_token"], "tools/list")
            self.assertEqual(stopped.status_code, 401)
            refreshed = self.client.post("/token", data={"grant_type": "refresh_token",
                                                          "refresh_token": tokens["refresh_token"],
                                                          "client_id": client_id})
            self.assertEqual(refreshed.status_code, 401, refreshed.text)
            self.assertEqual(self.mcp(listed["access_token"], "tools/list").status_code, 200)
            kept = self.client.post("/token", data={"grant_type": "refresh_token",
                                                     "refresh_token": listed["refresh_token"],
                                                     "client_id": listed_id})
            self.assertEqual(kept.status_code, 200, kept.text)
        finally:
            self.application.auth.s = saved

    def test_an_unlisted_return_address_stops_when_other_assistants_are_turned_off(self):
        unlisted = "https://unknown.example/callback"
        registered = self.client.post("/register", json={"redirect_uris": [CLAUDE_CB, unlisted], "client_name": "Mixed",
                                                         "token_endpoint_auth_method": "none",
                                                         "grant_types": ["authorization_code", "refresh_token"]})
        self.assertEqual(registered.status_code, 201, registered.text)
        client_id = registered.json()["client_id"]
        verifier, path, _ = self.to_key_step(client_id, redirect=unlisted)
        self.client.get(path)
        FAKE.granted = True
        polled = self.client.get(path)
        if polled.status_code == 303:
            polled = self.client.get(polled.headers["location"])
        if "allow" in polled.text:
            allowed = self.client.post(path + "/allow", data={"csrf": csrf_of(polled.text)})
            self.assertIn(allowed.status_code, (200, 303), allowed.text)
            polled = allowed if allowed.status_code == 200 else self.client.get(allowed.headers["location"])
        tokens = self.tokens(client_id, polled.text, verifier, redirect=unlisted)
        self.assertEqual(self.mcp(tokens["access_token"], "tools/list").status_code, 200)
        listed_verifier, listed_path, _ = self.to_key_step(client_id)
        self.client.get(listed_path)
        FAKE.handed_out = False
        listed = self.tokens(client_id, self.client.get(listed_path).text, listed_verifier)
        saved = self.application.auth.s
        try:
            self.application.auth.s = replace(saved, other_assistants=False)
            stopped = self.mcp(tokens["access_token"], "tools/list")
            self.assertEqual(stopped.status_code, 401)
            refreshed = self.client.post("/token", data={"grant_type": "refresh_token",
                                                          "refresh_token": tokens["refresh_token"],
                                                          "client_id": client_id})
            self.assertEqual(refreshed.status_code, 401, refreshed.text)
            used = self.application.store._db.execute(
                "SELECT used FROM tokens WHERE token_hash=? AND kind='refresh'",
                (digest(tokens["refresh_token"]),)).fetchone()
            self.assertIsNotNone(used)
            self.assertIsNone(used[0])
            self.application.auth.s = saved
            again = self.client.post("/token", data={"grant_type": "refresh_token",
                                                      "refresh_token": tokens["refresh_token"],
                                                      "client_id": client_id})
            self.assertEqual(again.status_code, 200, again.text)
            self.application.auth.s = replace(saved, other_assistants=False)
            self.assertEqual(self.mcp(listed["access_token"], "tools/list").status_code, 200)
            kept = self.client.post("/token", data={"grant_type": "refresh_token",
                                                     "refresh_token": listed["refresh_token"],
                                                     "client_id": client_id})
            self.assertEqual(kept.status_code, 200, kept.text)
        finally:
            self.application.auth.s = saved

    def test_a_stopped_code_exchange_can_still_be_finished(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        page = self.client.get(path).text
        code = parse_qs(urlsplit(back_link(page)).query)["code"][0]
        original = self.application.store.issue_tokens

        def stop_once(grant):
            self.application.store.issue_tokens = original
            raise RuntimeError("stood-in stop before the new pair")

        self.application.store.issue_tokens = stop_once
        stopped = self.client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                                    "redirect_uri": CLAUDE_CB, "code_verifier": verifier,
                                                    "client_id": client_id})
        self.assertEqual(stopped.status_code, 400, stopped.text)
        self.assertEqual(FAKE.deleted, [])
        finished = self.client.post("/token", data={"grant_type": "authorization_code", "code": code,
                                                     "redirect_uri": CLAUDE_CB, "code_verifier": verifier,
                                                     "client_id": client_id})
        self.assertEqual(finished.status_code, 200, finished.text)
        self.assertEqual(self.mcp(finished.json()["access_token"], "tools/list").status_code, 200)

    def test_a_stopped_refresh_keeps_the_sign_in(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        granted = FAKE.granted_password
        tokens = self.tokens(client_id, self.client.get(path).text, verifier)
        original = self.application.store.issue_tokens

        def stop_once(grant):
            self.application.store.issue_tokens = original
            raise RuntimeError("stood-in stop before the new pair")

        self.application.store.issue_tokens = stop_once
        stopped = self.client.post("/token", data={"grant_type": "refresh_token",
                                                    "refresh_token": tokens["refresh_token"],
                                                    "client_id": client_id})
        self.assertEqual(stopped.status_code, 400, stopped.text)
        self.application.store._db.execute(
            "UPDATE tokens SET used=? WHERE kind='refresh' AND used IS NOT NULL", (time.time() - 61,))
        retried = self.client.post("/token", data={"grant_type": "refresh_token",
                                                    "refresh_token": tokens["refresh_token"],
                                                    "client_id": client_id})
        self.assertEqual(retried.status_code, 200, retried.text)
        self.assertEqual(FAKE.deleted, [])
        self.assertIn(granted, FAKE.passwords)
        self.assertEqual(self.mcp(tokens["access_token"], "tools/list").status_code, 200)
        self.assertEqual(self.mcp(retried.json()["access_token"], "tools/list").status_code, 200)

    def test_refused_refresh_resource_leaves_existing_tokens_usable(self):
        client_id = self.register()
        verifier, path, _ = self.to_key_step(client_id)
        self.client.get(path)
        FAKE.granted = True
        tokens = self.tokens(client_id, self.client.get(path).text, verifier)

        refused = self.client.post("/token", data={"grant_type": "refresh_token",
                                                    "refresh_token": tokens["refresh_token"],
                                                    "client_id": client_id,
                                                    "resource": f"{PUBLIC}/other.example.com/mcp"})

        self.assertEqual(refused.status_code, 400)
        self.assertEqual(refused.json()["error"], "invalid_target")
        self.assertEqual(self.mcp(tokens["access_token"], "tools/list").status_code, 200)
        refreshed = self.client.post("/token", data={"grant_type": "refresh_token",
                                                       "refresh_token": tokens["refresh_token"],
                                                       "client_id": client_id,
                                                       "resource": f"{PUBLIC}/mcp"})
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(FAKE.deleted, [])

    def test_waiting_sign_ins_share_the_server_fairly(self):
        # A server's poll budget is shared: sign-ins that used it up never starve another one.
        self.oauth.POLL_PER_HOST = 2
        try:
            a = self.to_key_step(self.register())[1]
            b = self.to_key_step(self.register())[1]
            self.client.get(a)
            self.client.get(b)
            store = self.application.store
            for _ in range(5):                                           # A refreshes again and again
                fa = store.get_flow(a.rsplit("/", 1)[-1])
                fa["login"]["polled"] = 0
                store.update_flow(a.rsplit("/", 1)[-1], fa)
                self.client.get(a)
            polls = len(FAKE.json_requests("/index.php/login/v2/poll"))
            fb = store.get_flow(b.rsplit("/", 1)[-1])
            fb["login"]["polled"] = time.time() - 61                     # B's fair share: one ask a minute
            store.update_flow(b.rsplit("/", 1)[-1], fb)
            FAKE.granted = True
            done = self.client.get(b)
            self.assertEqual(len(FAKE.json_requests("/index.php/login/v2/poll")), polls + 1)
            self.assertIn('class="ok"', done.text)
        finally:
            self.oauth.POLL_PER_HOST = 10 ** 9

    def test_other_sign_ins_never_use_up_a_servers_starts(self):
        # Many sign-ins, from many visitors, start and restart login flows on the same server …
        client_id = self.register()
        main = self.client
        try:
            for n in range(31):
                # Each visitor arrives from its own address, as the proxy-header handling presents it.
                self.client = TestClient(self.application, base_url=PUBLIC, follow_redirects=False,
                                         client=(f"198.51.100.{n + 1}", 50000))
                _, path, csrf = self.to_key_step(client_id)
                for _ in range(self.oauth.MAX_LOGIN_STARTS):
                    self.assertEqual(self.client.get(path).status_code, 200)
                    self.client.post(path + "/change", data={"csrf": csrf})
                    self.client.post(path + "/server", data={"csrf": csrf, "address": HOST})
        finally:
            self.client = main
        self.assertGreater(len(FAKE.json_requests("/index.php/login/v2")), 90)
        # … another person's start, and restart, still go through.
        _, path, csrf = self.to_key_step(client_id)
        for _ in range(2):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, r.text)
            self.assertIn("Click Log in, then Grant access", r.text)
            self.client.post(path + "/change", data={"csrf": csrf})
            self.client.post(path + "/server", data={"csrf": csrf, "address": HOST})

    def test_after_the_last_login_start_the_paste_fallback_stays_open(self):
        _, path, csrf = self.to_key_step(self.register())
        for _ in range(self.oauth.MAX_LOGIN_STARTS):
            self.client.get(path)                                        # a login flow starts
            self.client.post(path + "/change", data={"csrf": csrf})
            self.client.post(path + "/server", data={"csrf": csrf, "address": HOST})
        r = self.client.get(path)
        self.assertEqual(r.status_code, 429)
        text = visible(r.text)
        self.assertIn("Too many tries. Paste an app password instead.", text)
        self.assertNotIn("Try again", text)
        self.assertIn('placeholder="Paste your app password here"', r.text)
        self.assertEqual(len(FAKE.json_requests("/index.php/login/v2")), self.oauth.MAX_LOGIN_STARTS)
        ok = self.client.post(path + "/key", data={"csrf": csrf, "user": LOGIN_NAME, "key": PASTED})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("Signed in as Alice Example", ok.text)

    # ------------------------------------------------------------------ paste fallback
    def test_paste_fallback(self):
        client_id = self.register()
        verifier, path, csrf = self.to_key_step(client_id)
        self.client.get(path)
        page = self.client.get(path + "?how=paste")
        self.assert_not_now_form_policy(page)
        text = visible(page.text)
        self.assertIn("Your picture › Settings › Security › Create new app password", text)
        self.assertIn("User name", text)
        self.assertIn("App password", text)
        self.assertIn('placeholder="Paste your app password here"', page.text)
        self.assertIn('placeholder="alice"', page.text)                # an example inside every box
        self.assertIn("Paste both below", text)                         # Nextcloud shows name + password together
        self.assertIn(f'href="https://{HOST}/" target="_blank"', page.text)
        self.assertNotIn("http-equiv=\"refresh\"", page.text)
        fr = self.client.get(path + "?lang=fr").text                  # the language switch keeps the step
        self.assertIn("Nom d’utilisateur".replace("’", "&#x27;"), fr.replace("’", "&#x27;"))
        self.assertIn("Créer un nouveau mot de passe d’application".replace("’", "&#x27;"), fr.replace("’", "&#x27;"))
        self.assertIn("Collez-les ci-dessous", fr)
        self.assertIn("Beide unten einfügen", self.client.get(path + "?lang=de").text)
        self.client.get(path + "?lang=en")
        bad = self.client.post(path + "/key", data={"csrf": csrf, "user": LOGIN_NAME, "key": "wrong-" + "w" * 40})
        self.assertEqual(bad.status_code, 400)
        self.assertIn('class="fail"', bad.text)
        self.assertIn("Nextcloud refused this user name and app password.", bad.text)
        self.assertIn(f'href="{path}"', bad.text)
        again = self.client.get(path).text                            # Try again = the paste step, name kept
        self.assertIn(f'value="{LOGIN_NAME}"', again)
        ok = self.client.post(path + "/key", data={"csrf": csrf, "user": LOGIN_NAME, "key": PASTED})
        self.assertEqual(ok.status_code, 200, ok.text)
        self.assertIn("Signed in as Alice Example (alice@example.org)", ok.text)
        tok = self.tokens(client_id, ok.text, verifier)
        self.client.post("/revoke", data={"token": tok["access_token"], "client_id": client_id})
        self.assertEqual(FAKE.deleted, [PASTED])

    # ------------------------------------------------------------------ the address step
    def test_address_check_refusals(self):
        cases = [("maintenance", "This Nextcloud is being updated."), ("old", "This Nextcloud is version 27.1.0. It needs version 28 or newer."),
                 ("not_nextcloud", "This address is not a Nextcloud.")]
        for mode, words in cases:
            with self.subTest(mode=mode):
                FAKE.reset()
                if mode == "old":
                    FAKE.version = "27.1.0.4"
                else:
                    FAKE.mode.add(mode)
                client_id = self.register()
                _, path = self.start(client_id)
                page = self.client.get(path).text
                r = self.client.post(path + "/server", data={"csrf": csrf_of(page), "address": HOST})
                self.assertEqual(r.status_code, 400)
                self.assertIn(words, r.text)
                self.assertIn('aria-invalid="true"', r.text)

    def test_every_word_exists_in_three_languages(self):
        from open_connectors.pages import flow as pages
        for key in ("step.grant.nextcloud", "step.back", "paste.instead", "step.add.nextcloud", "step.paste.nextcloud",
                    "user.label", "password.label", "password.placeholder", "ok.wrong.nextcloud"):
            self.assertEqual(set(pages.T[key]), {"en", "fr", "de"}, key)
        for key in ("not_nextcloud", "nc_too_old", "maintenance", "login_failed", "login_limit", "login_expired",
                    "password_refused", "bad_password", "bad_user", "server_error"):
            self.assertEqual(set(pages.ERRORS[key]), {"en", "fr", "de"}, key)


if __name__ == "__main__":
    unittest.main()
