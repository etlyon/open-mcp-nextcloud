"""The Nextcloud tools on a fake WebDAV: list, search, read with extraction, writes with
idempotency; always the calling connection's own server and credentials, never a local file, and
nothing (write keys, confirmations, the search lock) shared between two people's connections."""

from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import tempfile
import unittest
from io import BytesIO

import httpx
from fastmcp import Client

from open_connectors import net
from open_connectors.apps.nextcloud import tools
from open_connectors.oauth.server import CURRENT
from open_connectors.store import Connection
from tests.fake_nextcloud import HOST, LOGIN_NAME, FakeNextcloud

FAKE = FakeNextcloud()
PASTED = "pasted-" + "p" * 40


def docx_bytes(text: str) -> bytes:
    from docx import Document
    document = Document()
    document.add_paragraph(text)
    out = BytesIO()
    document.save(out)
    return out.getvalue()


class NextcloudTools(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        os.environ["OPEN_CONNECTORS_JOURNAL"] = f"{cls.tmp.name}/journal.sqlite"

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        FAKE.reset()
        tools.REFUSED_CREDENTIALS.clear()
        FAKE.dirs |= {"Projects", "Projects/Alpha"}
        FAKE.files["Projects/Alpha/plan.docx"] = (docx_bytes("Launch on Monday"), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        FAKE.files["Projects/notes.txt"] = (b"hello  world\r\n\r\n\r\nbye", "text/plain")
        self.saved = tools.TRANSPORT
        tools.TRANSPORT = FAKE.transport
        conn = Connection(conn_id="c-nextcloud-1", app="nextcloud", server=f"https://{HOST}", remote_user="alice",
                          client_id="t", resource="r", display={}, secret={"login_name": LOGIN_NAME, "app_password": PASTED},
                          scope="read write send")
        self.token = CURRENT.set(conn)

    def tearDown(self):
        CURRENT.reset(self.token)
        tools.TRANSPORT = self.saved
        tools.REFUSED_CREDENTIALS.clear()

    async def test_list(self):
        items = json.loads(await tools.nextcloud_list(tools.ListInput(path="Projects")))
        self.assertEqual({(i["path"], i["type"]) for i in items},
                         {("Projects/Alpha", "directory"), ("Projects/notes.txt", "file")})
        root = json.loads(await tools.nextcloud_list(tools.ListInput()))
        self.assertEqual([i["path"] for i in root], ["Projects"])
        self.assertTrue(all(r.headers["authorization"].startswith("Basic ") for r in FAKE.requests))
        self.assertTrue(all(r.headers["ocs-apirequest"] == "true" for r in FAKE.requests))

    async def test_app_takes_its_arguments_with_or_without_the_box(self):
        """The five recorded calls, with a made-up directory, plus the old form."""
        async with Client(tools.mcp) as client:
            for arguments in (
                {"params": {"path": "Projects"}},
                {"path": "Projects"},  # Gemma
                {},                   # Qwen, first call
                {"path": "Projects"},  # Qwen, second call
            ):
                with self.subTest(arguments=arguments):
                    result = await client.call_tool("nextcloud_list", arguments, raise_on_error=False)
                    self.assertFalse(result.is_error, result.content)
                    files = json.loads(result.content[0].text)
                    self.assertEqual(len(files), 2 if arguments else 1)

            invalid_path = {"path": {"path": "Projects"}}
            for arguments, reason in (
                ({"directory": "Projects"}, "Send only the declared fields"),  # Qwen, third call
                (invalid_path, "path: Input should be a valid string"),        # Qwen, fourth call
                ({"params": invalid_path}, "path: Input should be a valid string"),
                ({"depth": 2}, "depth: Input should be 0 or 1"),
                ({"params": {"depth": 2}}, "depth: Input should be 0 or 1"),
                ({"params": {"directory": "Projects"}}, "Send only the declared fields"),
                ({"params": {"path": "Projects"}, "depth": 0}, "Send only the declared fields"),
            ):
                with self.subTest(arguments=arguments):
                    before = len(FAKE.requests)
                    result = await client.call_tool("nextcloud_list", arguments, raise_on_error=False)
                    self.assertTrue(result.is_error)
                    self.assertIn(reason, result.content[0].text)
                    self.assertNotIn("Projects", result.content[0].text)
                    self.assertEqual(len(FAKE.requests), before)

    async def test_search(self):
        found = json.loads(await tools.nextcloud_search(tools.SearchInput(query="PLAN")))
        self.assertEqual([m["path"] for m in found["matches"]], ["Projects/Alpha/plan.docx"])
        only_dirs = json.loads(await tools.nextcloud_search(tools.SearchInput(query="a", item_type="directory")))
        self.assertTrue(all(m["type"] == "directory" for m in only_dirs["matches"]))

    async def test_read_with_extraction(self):
        doc = json.loads(await tools.nextcloud_read(tools.ReadInput(path="/Projects/Alpha/plan.docx")))
        self.assertEqual((doc["format"], doc["text"]), ("docx", "Launch on Monday"))
        txt = json.loads(await tools.nextcloud_read(tools.ReadInput(path="Projects/notes.txt")))
        self.assertEqual(txt["text"], "hello world\n\nbye")
        self.assertFalse(txt["truncated"])

    async def test_document_download_refuses_encoded_replies_before_decoding(self):
        plain = b"x" * 2_000_000
        for encoding, body in (
            ("gzip", gzip.compress(plain)),
            ("gzip, gzip", gzip.compress(gzip.compress(b"stacked-ok"))),
        ):
            with self.subTest(encoding=encoding):
                async def answer(request: httpx.Request, *, encoded=encoding, content=body) -> httpx.Response:
                    return httpx.Response(
                        200,
                        headers={"Content-Encoding": encoded, "Content-Type": "text/plain"},
                        content=content,
                        request=request,
                    )

                tools.TRANSPORT = httpx.MockTransport(answer)
                with self.assertRaises(ValueError):
                    await tools._fetch_document("Projects/compressed.txt")

    async def test_write_with_idempotency(self):
        params = tools.WriteInput(path="Projects/out.txt", content="v1", idempotency_key="k-1")
        first = json.loads(await tools.nextcloud_write(params))
        again = json.loads(await tools.nextcloud_write(params))
        self.assertTrue(first["written"])
        self.assertEqual(first["sha256"], hashlib.sha256(b"v1").hexdigest())
        self.assertFalse(first["idempotent_replay"])
        self.assertTrue(again["idempotent_replay"])
        self.assertEqual(FAKE.puts, 1)                                     # written once
        other = await tools.nextcloud_write(tools.WriteInput(path="Projects/out.txt", content="v2", idempotency_key="k-1"))
        self.assertEqual(FAKE.puts, 1)                                     # same key, other arguments: refused
        self.assertIn("error", json.loads(other))
        binary = json.loads(await tools.nextcloud_write(tools.WriteInput(
            path="Projects/b.bin", content_base64=base64.b64encode(b"\x00\x01").decode())))
        self.assertEqual(binary["bytes"], 2)
        self.assertEqual(binary["sha256"], hashlib.sha256(b"\x00\x01").hexdigest())

    async def test_write_does_not_confirm_when_the_destination_read_back_differs(self):
        params = tools.WriteInput(path="Projects/readback.txt", content="wanted", idempotency_key="readback-1")
        original = tools._fetch_document

        async def changed(path):
            self.assertEqual(path, "Projects/readback.txt")
            return b"different", "text/plain"

        tools._fetch_document = changed
        try:
            answer = json.loads(await tools.nextcloud_write(params))
        finally:
            tools._fetch_document = original
        self.assertEqual(answer["status"], "uncertain")
        self.assertIsNone(answer["executed"])
        self.assertEqual(FAKE.puts, 1)

    async def test_mkdir_move_delete(self):
        made = json.loads(await tools.nextcloud_mkdir(tools.PathWriteInput(path="New", idempotency_key="m-1")))
        self.assertTrue(made["created"])
        exists = json.loads(await tools.nextcloud_mkdir(tools.PathWriteInput(path="New")))
        self.assertTrue(exists["already_exists"])
        moved = json.loads(await tools.nextcloud_move(tools.MoveInput(source="Projects/notes.txt", destination="New/notes.txt")))
        self.assertTrue(moved["moved"])
        self.assertIn("New/notes.txt", FAKE.files)
        gone = json.loads(await tools.nextcloud_delete(tools.PathWriteInput(path="New/notes.txt", idempotency_key="d-1")))
        self.assertTrue(gone["deleted_to_trash"])

    async def test_a_destructive_write_mark_asks_before_a_new_hub_file_is_saved(self):
        """A destructive write mark asked before a new Nextcloud file was saved.

        A new file is saved at once, the answer names the path, and the
        Nextcloud write is create-only. An existing file is left as it is, and
        replacing it still asks.
        """
        from open_connectors.policy import Policy, scope_allows, tool_scope

        path = "Projects/welcome.md"
        before = FAKE.files["Projects/notes.txt"]

        async with Client(tools.mcp, elicitation_handler=None) as client:
            created = await client.call_tool(
                "nextcloud_write",
                {"params": {"path": path, "content": "welcome"}},
                raise_on_error=False,
            )
        text = created.content[0].text
        try:
            saved = json.loads(text)
        except ValueError:
            self.fail(text)
        self.assertTrue(saved["written"], text)
        self.assertEqual(saved["path"], path)
        self.assertEqual(FAKE.files[path][0], b"welcome")
        created_put = [r for r in FAKE.requests if r.method == "PUT" and r.url.path.endswith("/welcome.md")]
        self.assertEqual(created_put[-1].headers.get("if-none-match"), "*")

        async with Client(tools.mcp, elicitation_handler=None) as client:
            refused = await client.call_tool(
                "nextcloud_write",
                {"params": {"path": "Projects/notes.txt", "content": "replaced"}},
                raise_on_error=False,
            )
        self.assertEqual(refused.content[0].text, "The file already exists and was not replaced.")
        self.assertEqual(FAKE.files["Projects/notes.txt"], before)

        registered = await tools.mcp.get_tool("nextcloud_write")
        self.assertIsNotNone(registered)
        self.assertFalse(registered.annotations.destructive_hint)
        self.assertEqual(
            Policy().decide("nextcloud_write", registered.annotations, tools.CONNECT_TOOL),
            "allowed",
        )
        self.assertEqual(tool_scope("nextcloud_write", registered.annotations, frozenset()), "write")
        self.assertTrue(scope_allows("read write send", "write"))
        self.assertFalse(scope_allows("read", "write"))

        replace = await tools.mcp.get_tool("nextcloud_replace")
        self.assertIsNotNone(replace)
        self.assertTrue(replace.annotations.destructive_hint)
        self.assertEqual(
            Policy().decide("nextcloud_replace", replace.annotations, tools.CONNECT_TOOL),
            "ask",
        )
        puts = FAKE.puts
        async with Client(tools.mcp, elicitation_handler=None) as client:
            asked = await client.call_tool(
                "nextcloud_replace",
                {"params": {"path": "Projects/notes.txt", "content": "replaced"}},
                raise_on_error=False,
            )
        self.assertEqual(asked.content[0].text, "The file already exists and was not replaced.")
        self.assertEqual(FAKE.files["Projects/notes.txt"], before)
        self.assertEqual(FAKE.puts, puts)

    def test_policy_marks_reads_and_changes(self):
        """Reads run; a new file and mkdir run; replace, move and delete ask the person first."""
        from open_connectors.policy import Policy
        marks = {"nextcloud_search": tools.READ_ONLY, "nextcloud_list": tools.READ_ONLY, "nextcloud_read": tools.READ_ONLY,
                 "nextcloud_info": tools.READ_ONLY, "nextcloud_connection_status": tools.READ_ONLY,
                 "nextcloud_write": tools.WRITE_ACTION, "nextcloud_replace": tools.OVERWRITE_ACTION,
                 "nextcloud_mkdir": tools.WRITE_ACTION,
                 "nextcloud_move": tools.DESTRUCTIVE_ACTION, "nextcloud_delete": tools.DESTRUCTIVE_ACTION}
        asks = {"nextcloud_replace", "nextcloud_move", "nextcloud_delete"}
        for name, annotations in marks.items():
            self.assertEqual(Policy().decide(name, annotations, tools.CONNECT_TOOL), "ask" if name in asks else "allowed", name)

    async def test_refusals_and_no_local_files(self):
        for path in ("../etc/passwd", "a/../../b", "./x"):
            with self.subTest(path=path):
                refused = await tools.nextcloud_read(tools.ReadInput(path=path))
                self.assertEqual(refused, "Error: ValueError: the call failed.")
                self.assertNotIn(path, refused)
        # An absolute-looking path is a path on the person's own Nextcloud, never on this machine.
        missing = await tools.nextcloud_read(tools.ReadInput(path="/etc/passwd"))
        self.assertTrue(missing.startswith("Error 404"))
        self.assertEqual(FAKE.requests[-1].url.path, "/remote.php/dav/files/alice/etc/passwd")
        from pydantic import ValidationError
        for extra in ({"file_path": "/etc/hosts"}, {"local": "/tmp/x"}):
            with self.subTest(extra=extra), self.assertRaises(ValidationError):
                tools.WriteInput(path="x.txt", content="a", **extra)
        FAKE.mode.add("xxe")
        xml_refused = await tools.nextcloud_search(tools.SearchInput(query="x"))
        self.assertEqual(xml_refused, "Error: _DocumentType: the call failed.")
        self.assertEqual(FAKE.other_hosts(), set())

    def test_document_type_refused_in_any_encoding(self):
        """The XML guard is the parser itself: a UTF-16 answer with entities is refused, never expanded."""
        doc = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE d [<!ENTITY x "EXPANDED">]>'
               '<d:multistatus xmlns:d="DAV:"><d:response><d:href>/remote.php/dav/files/alice/&x;</d:href>'
               '</d:response></d:multistatus>').encode("utf-16")
        self.assertNotIn(b"<!DOCTYPE", doc)
        with self.assertRaises(ValueError) as ctx:
            tools._parse_multistatus(doc)
        self.assertIn("document type", str(ctx.exception))
        plain = '<?xml version="1.0" encoding="UTF-16"?><d:multistatus xmlns:d="DAV:"/>'.encode("utf-16")
        self.assertEqual(tools._parse_multistatus(plain), [])

    def as_connection(self, conn_id: str) -> None:
        CURRENT.reset(self.token)
        self.token = CURRENT.set(Connection(conn_id=conn_id, app="nextcloud", server=f"https://{HOST}", remote_user="alice",
                                            client_id="t", resource="r", display={},
                                            secret={"login_name": LOGIN_NAME, "app_password": PASTED},
                                            scope="read write send"))

    async def test_idempotency_keys_are_per_connection(self):
        """Two people using the same idempotency key never replay each other's writes."""
        params = tools.WriteInput(path="Projects/shared.txt", content="v1", idempotency_key="same-key")
        params_b = tools.WriteInput(path="Projects/shared-b.txt", content="v1", idempotency_key="same-key")
        self.as_connection("c-person-a")
        first = json.loads(await tools.nextcloud_write(params))
        self.as_connection("c-person-b")
        second = json.loads(await tools.nextcloud_write(params_b))
        self.assertFalse(first["idempotent_replay"])
        self.assertFalse(second["idempotent_replay"])
        self.assertEqual(FAKE.puts, 2)
        replay = json.loads(await tools.nextcloud_write(params_b))          # the same person again: replayed
        self.assertTrue(replay["idempotent_replay"])
        self.assertEqual(FAKE.puts, 2)

    async def test_confirmations_are_per_connection(self):
        """A token the model can copy never deletes. The person's own form does, for that connection only."""
        args = {"params": {"path": "Projects/notes.txt"}}

        async def delete(conn_id, *, confirm=False, **extra):
            self.as_connection(conn_id)

            async def accept(message, response_type, params, ctx):
                return {"confirm": True}

            async with Client(tools.mcp, elicitation_handler=accept if confirm else None) as client:
                result = await client.call_tool("nextcloud_delete", {**args, **extra}, raise_on_error=False)
            text = result.content[0].text
            try:
                return json.loads(text)
            except ValueError:
                return text

        asked = await delete("c-person-a")
        asked_text = json.dumps(asked) if isinstance(asked, dict) else str(asked)
        self.assertNotIn("confirm_token", asked_text)
        self.assertIn("nothing ran", asked_text)
        other = await delete("c-person-b", confirm_token="1." + "ab" * 32)
        self.assertIn("confirm_token", json.dumps(other) if isinstance(other, dict) else str(other))
        self.assertIn("Projects/notes.txt", FAKE.files)
        done = await delete("c-person-a", confirm=True)
        self.assertTrue(done["deleted_to_trash"])
        self.assertNotIn("Projects/notes.txt", FAKE.files)

    async def test_one_persons_search_never_blocks_another(self):
        """One search at a time and the pause after a timeout are per person, not per server."""
        import asyncio
        import httpx
        release = asyncio.Event()
        state = {"slow": True, "timeout": False}

        async def answer(request):
            if request.method == "SEARCH" and state["timeout"]:
                raise httpx.ReadTimeout("slow index", request=request)
            if request.method == "SEARCH" and state["slow"]:
                state["slow"] = False
                await release.wait()                                       # A's search is still running …
            return FAKE.handle(request)

        tools.TRANSPORT = httpx.MockTransport(answer)
        try:
            self.as_connection("c-person-a")
            running = asyncio.ensure_future(tools.nextcloud_search(tools.SearchInput(query="plan")))
            await asyncio.sleep(0.05)
            self.assertIn("already running", await tools.nextcloud_search(tools.SearchInput(query="plan")))
            self.as_connection("c-person-b")                               # … B's search runs anyway
            found = await tools.nextcloud_search(tools.SearchInput(query="plan"))
            self.assertNotIn("Not searched", found)
            self.assertEqual([m["path"] for m in json.loads(found)["matches"]], ["Projects/Alpha/plan.docx"])
            release.set()
            self.assertIn("plan.docx", await running)
            state["timeout"] = True                                        # A's next search times out …
            self.as_connection("c-person-a")
            self.assertIn("timed out", await tools.nextcloud_search(tools.SearchInput(query="plan")))
            state["timeout"] = False
            self.assertIn("paused", await tools.nextcloud_search(tools.SearchInput(query="plan")))
            self.as_connection("c-person-b")                               # … and B is not paused
            found = await tools.nextcloud_search(tools.SearchInput(query="plan"))
            self.assertNotIn("Not searched", found)
            self.assertEqual([m["path"] for m in json.loads(found)["matches"]], ["Projects/Alpha/plan.docx"])
        finally:
            release.set()
            tools._search_locks.clear()
            tools._search_quiet_until.clear()

    async def test_refused_password_says_connect_again(self):
        FAKE.passwords.clear()
        result = await tools.nextcloud_list(tools.ListInput())
        self.assertTrue(result.startswith("Error 401"))
        self.assertIn("connect Nextcloud again", result)
        status = json.loads(await tools.nextcloud_connection_status())
        self.assertFalse(status["connected"])

    async def test_no_connection_no_call(self):
        CURRENT.reset(self.token)
        self.token = CURRENT.set(None)
        self.assertIn("NextcloudCredentialError", await tools.nextcloud_list(tools.ListInput()))
        self.assertEqual(FAKE.requests, [])


if __name__ == "__main__":
    unittest.main()
