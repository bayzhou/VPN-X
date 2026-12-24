import asyncio
from contextlib import suppress
import unittest
from unittest.mock import patch

import httpx

from vpnx.core.catalog import Vendor, VPNError, decrypt, encrypt, vendors
from vpnx.core.subscription_refresh import RateLimited, first_profile, race


async def respond(writer, status, body=b""):
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
    await writer.drain()


class SubscriptionRaceTests(unittest.IsolatedAsyncioTestCase):
    async def race(self, address, **timing):
        async with httpx.AsyncClient(trust_env=False, timeout=None) as client:
            return await race(address, client, client, lambda: None, **timing)

    async def serve(self, handle):
        async def connection(reader, writer):
            try:
                await reader.readuntil(b"\r\n\r\n")
                await handle(reader, writer)
            except (ConnectionError, asyncio.IncompleteReadError):
                pass
            finally:
                writer.close()
                with suppress(ConnectionError):
                    await writer.wait_closed()

        server = await asyncio.start_server(connection, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        return f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}/subscription"

    async def test_first_usable_document_cancels_pending_requests(self):
        received = 0
        slow_closed = asyncio.Event()

        async def handle(reader, writer):
            nonlocal received
            received += 1
            if received == 1:
                await reader.read()
                slow_closed.set()
            elif received == 2:
                await respond(writer, "200 OK", b"error: temporarily unavailable")
            else:
                await respond(writer, "200 OK", b"proxies: [{name: Demo, type: http, server: node.test}]")

        address = await self.serve(handle)
        document, _ = await self.race(address, interval=0.07, attempt_seconds=1, round_seconds=2)
        self.assertEqual(document["proxies"][0]["name"], "Demo")
        self.assertEqual(received, 3)
        await asyncio.wait_for(slow_closed.wait(), timeout=0.5)

    async def test_rate_limit_stops_new_attempts(self):
        received = 0

        async def handle(reader, writer):
            nonlocal received
            received += 1
            await respond(writer, "429 Too Many Requests")

        address = await self.serve(handle)
        with self.assertRaises(RateLimited):
            await self.race(address, interval=0.15, attempt_seconds=0.5, round_seconds=1)
        self.assertEqual(received, 1)

    async def test_stalled_body_respects_attempt_and_round_deadlines(self):
        received = 0
        closed = 0

        async def handle(reader, writer):
            nonlocal received, closed
            received += 1
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 50000\r\n\r\nproxies: []")
            await writer.drain()
            await reader.read()
            closed += 1

        address = await self.serve(handle)
        with self.assertRaisesRegex(VPNError, "订阅请求超时"):
            await asyncio.wait_for(self.race(address, interval=0.04, attempt_seconds=0.22, round_seconds=0.8),
                                   timeout=1.4)
        await asyncio.sleep(0.05)
        self.assertGreater(received, 5)
        self.assertLessEqual(received, 11)
        self.assertEqual(received, closed)

    async def test_first_link_with_usable_nodes_cancels_other_links(self):
        slow_started, invalid_sent, limited_sent, slow_closed = (asyncio.Event() for _ in range(4))

        async def slow(reader, _writer):
            slow_started.set()
            if not await reader.read():
                slow_closed.set()

        async def invalid(_reader, writer):
            await respond(writer, "200 OK", b"proxies: [{name: Unusable, type: [], server: node.test}]")
            invalid_sent.set()

        async def limited(_reader, writer):
            await respond(writer, "429 Too Many Requests")
            limited_sent.set()

        async def working(_reader, writer):
            await asyncio.gather(slow_started.wait(), invalid_sent.wait(), limited_sent.wait())
            await respond(writer, "200 OK", b"proxies: [{name: Working, type: http, server: node.test}]")

        addresses = [await self.serve(handle) for handle in (slow, invalid, limited, working)]
        vendor = Vendor("Demo", addresses[0], 2, tuple(addresses[1:]))
        profile, issues = await asyncio.wait_for(first_profile(vendor, None, lambda: None), timeout=2)
        self.assertEqual(profile.vendor, vendor)
        self.assertEqual(list(profile.nodes), ["Working"])
        self.assertEqual(issues, [])
        await asyncio.wait_for(slow_closed.wait(), timeout=0.5)

    async def test_winning_link_cancels_another_links_remote_provider(self):
        provider_started = asyncio.Event()
        provider_cancelled = asyncio.Event()

        async def respond_to(request):
            if request.url.path == "/provider":
                provider_started.set()
                try:
                    await asyncio.Future()
                finally:
                    provider_cancelled.set()
            if request.url.path == "/primary":
                return httpx.Response(200, content=b"proxy-providers: {Pool: {type: http, url: https://test.example/provider}}")
            await provider_started.wait()
            return httpx.Response(200, content=b"proxies: [{name: Backup, type: http, server: node.test}]")

        vendor = Vendor("Demo", "https://test.example/primary", backup_urls=("https://test.example/backup",))
        client = httpx.AsyncClient(transport=httpx.MockTransport(respond_to))
        with patch("vpnx.core.subscription_refresh.httpx.AsyncClient", return_value=client):
            profile, issues = await asyncio.wait_for(first_profile(vendor, None, lambda: None), timeout=2)
        self.assertEqual(list(profile.nodes), ["Backup"])
        self.assertEqual(issues, [])
        self.assertTrue(provider_cancelled.is_set())


class VendorLinksTests(unittest.TestCase):
    def test_legacy_and_multiple_links_round_trip(self):
        primary = "https://primary.example/sub"
        backup = "https://backup.example/sub"
        old = {"name": "Single", "url": primary}
        multi = {"name": "Multi", "urls": [primary, backup, primary], "priority": 7}
        key = "test-catalog-key"
        self.assertEqual(decrypt(encrypt([old, multi], key), key),
                         [Vendor("Single", primary), Vendor("Multi", primary, 7, (backup,))])

        for links in ([], primary, [primary, "http://backup.example/sub"], [None]):
            with self.subTest(links=links), self.assertRaises(VPNError):
                vendors([dict(multi, urls=links)])
