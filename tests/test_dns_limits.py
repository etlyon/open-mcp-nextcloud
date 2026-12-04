import asyncio
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from open_connectors import net
from open_connectors.config import Settings
from open_connectors.oauth.server import AuthServer
from open_connectors.store import Store


def _answers(*addresses: str):
    return [
        (
            socket.AF_INET6 if ":" in address else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (address, 443, 0, 0) if ":" in address else (address, 443),
        )
        for address in addresses
    ]


class ResolverLimits(unittest.IsolatedAsyncioTestCase):
    async def test_name_lookups_do_not_use_the_event_loops_shared_pool(self):
        loop = asyncio.get_running_loop()
        executors = []
        original = type(loop).run_in_executor

        def observed(current_loop, executor, function, *args):
            executors.append(executor)
            return original(current_loop, executor, function, *args)

        with (
            patch.object(type(loop), "run_in_executor", new=observed),
            patch.object(socket, "getaddrinfo", return_value=_answers("8.8.8.8")),
        ):
            self.assertEqual(await net.resolve_public("example.test"), ["8.8.8.8"])

        self.assertEqual(len(executors), 1)
        self.assertIsNotNone(executors[0])

    async def test_a_timed_out_lookup_keeps_its_slot_until_the_call_ends(self):
        limit = getattr(net, "MAX_DNS_LOOKUPS", 4)
        release = threading.Event()
        lock = threading.Lock()
        started = 0

        def blocked(*_args, **_kwargs):
            nonlocal started
            with lock:
                started += 1
            release.wait(2)
            return _answers("8.8.8.8")

        try:
            with (
                patch.object(net, "PROBE_TIMEOUT", 0.05),
                patch.object(socket, "getaddrinfo", side_effect=blocked),
            ):
                tasks = [
                    asyncio.create_task(net.resolve_public(f"slow-{index}.example"))
                    for index in range(limit)
                ]
                deadline = asyncio.get_running_loop().time() + 1
                while started < limit and asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.005)
                self.assertEqual(started, limit)
                results = await asyncio.gather(*tasks, return_exceptions=True)
                self.assertTrue(all(isinstance(result, net.AddressError) for result in results))

                with self.assertRaises(net.AddressError):
                    await net.resolve_public("one-more.example")
                self.assertEqual(started, limit)
        finally:
            release.set()
            await asyncio.sleep(0.05)

    async def test_all_answers_are_checked_but_only_three_are_tried(self):
        public = ["8.8.8.8", "8.8.4.4", "1.1.1.1", "1.0.0.1", "9.9.9.9"]
        with patch.object(socket, "getaddrinfo", return_value=_answers(*public)):
            self.assertEqual(await net.resolve_public("many.example"), public[:3])

        with patch.object(
            socket,
            "getaddrinfo",
            return_value=_answers(*public, "127.0.0.1"),
        ):
            with self.assertRaises(net.AddressError) as caught:
                await net.resolve_public("mixed.example")
        self.assertEqual(caught.exception.code, "not_public")

    async def test_a_private_ipv6_answer_is_not_public(self):
        """A site-local or reserved IPv6 answer is not a public address."""
        public = "2001:4860:4860::8888"
        with patch.object(socket, "getaddrinfo", return_value=_answers(public, "8.8.8.8")):
            self.assertEqual(await net.resolve_public("public.example"), [public, "8.8.8.8"])
        for hidden in ("fec0::1", "5f00::1", "4000::1"):
            with patch.object(socket, "getaddrinfo", return_value=_answers(hidden)):
                with self.assertRaises(net.AddressError) as caught:
                    await net.resolve_public("hidden.example")
            self.assertEqual(caught.exception.code, "not_public", hidden)
        with patch.object(socket, "getaddrinfo", return_value=_answers("8.8.8.8", "fec0::1")):
            with self.assertRaises(net.AddressError) as caught:
                await net.resolve_public("mixed.example")
        self.assertEqual(caught.exception.code, "not_public")

    async def test_an_international_name_stays_the_ascii_name(self):
        """A name that begins with xn-- is looked up, sent and denied in that ASCII form."""
        ascii_name = "xn--strae-oqa.example"
        child = "xn--bcher-kva.xn--strae-oqa.example"
        looked_up: list[str] = []

        def lookup(host, *_args, **_kwargs):
            looked_up.append(host)
            return _answers("8.8.8.8")

        seen: dict[str, str] = {}

        async def capture(_transport, request):
            seen["host"] = request.headers["host"]
            seen["sni"] = request.extensions.get("sni_hostname", "")
            return httpx.Response(200, content=b"ok")

        request = httpx.Request("GET", f"https://{ascii_name}/status.php")
        with (
            patch.object(socket, "getaddrinfo", side_effect=lookup),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", capture),
        ):
            transport = net.PinnedTransport()
            response = await transport.handle_async_request(request)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(looked_up, [ascii_name])
            self.assertEqual(seen["host"], ascii_name)
            self.assertEqual(seen["sni"], ascii_name)

            denied = net.PinnedTransport(denied_hosts=frozenset({ascii_name}))
            for target in (request, httpx.Request("GET", f"https://{child}/status.php")):
                with self.assertRaises(net.AddressError) as caught:
                    await denied.handle_async_request(target)
                self.assertEqual(caught.exception.code, "not_public")

    async def test_the_connectors_own_name_does_not_block_a_name_under_it(self):
        """A listed Nextcloud under the connector's domain is reachable. A denied host still covers names under it."""
        own = "example.com"
        settings = Settings(
            public_url=f"https://{own}", state_dir=Path("."), source_url="https://example.org/source",
            allowed_servers=frozenset({"cloud.example.com"}),
        )
        self.assertTrue(settings.server_allowed("cloud.example.com"))
        try:
            transport = net.PinnedTransport(exact_hosts=frozenset({settings.public_host}))
        except TypeError:
            transport = net.PinnedTransport(denied_hosts=frozenset({settings.public_host}))

        def lookup(host, *_args, **_kwargs):
            return _answers("8.8.8.8")

        async def capture(_transport, request):
            return httpx.Response(200, content=b"ok")

        with (
            patch.object(socket, "getaddrinfo", side_effect=lookup),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", capture),
        ):
            response = await transport.handle_async_request(httpx.Request("GET", "https://cloud.example.com/status.php"))
            self.assertEqual(response.status_code, 200)
            with self.assertRaises(net.AddressError) as caught:
                await transport.handle_async_request(httpx.Request("GET", "https://example.com/status.php"))
            self.assertEqual(caught.exception.code, "not_public")

            denied = net.PinnedTransport(denied_hosts=frozenset({"blocked.example"}))
            for target in ("https://blocked.example/status.php", "https://files.blocked.example/status.php"):
                with self.assertRaises(net.AddressError) as caught:
                    await denied.handle_async_request(httpx.Request("GET", target))
                self.assertEqual(caught.exception.code, "not_public")

    async def test_the_sign_in_passes_its_own_host_as_a_set(self):
        """The sign-in passes its own host the same way it passes the deny list, and the lookup still runs."""
        box = tempfile.TemporaryDirectory()
        settings = Settings(
            public_url="https://Example.COM.", state_dir=Path(box.name), source_url="https://example.org/source",
        )
        auth = AuthServer(settings, Store(Path(box.name) / "x.sqlite"), type("App", (), {"NAME": "nextcloud"})())
        looked_up: list[str] = []

        def lookup(host, *_args, **_kwargs):
            looked_up.append(host)
            return _answers("8.8.8.8")

        async def capture(_transport, _request):
            return httpx.Response(200, content=b"ok")

        with (
            patch.object(socket, "getaddrinfo", side_effect=lookup),
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", capture),
        ):
            transport = net.PinnedTransport(exact_hosts=auth._exact)
            response = await transport.handle_async_request(httpx.Request("GET", "https://cloud.example.com/status.php"))
            self.assertEqual(response.status_code, 200)
            self.assertEqual(looked_up, ["cloud.example.com"])
            with self.assertRaises(net.AddressError) as caught:
                await transport.handle_async_request(httpx.Request("GET", "https://example.com/status.php"))
            self.assertEqual(caught.exception.code, "not_public")
        self.assertEqual(looked_up, ["cloud.example.com"])
        self.assertEqual(auth._exact, frozenset({"example.com"}))


if __name__ == "__main__":
    unittest.main()
