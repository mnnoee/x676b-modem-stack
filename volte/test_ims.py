from unittest.mock import patch
from ipaddress import IPv6Address
import unittest
from imsd import lifetime
from pdn import proxy, rules


class Registration(unittest.TestCase):
    @patch.object(IPv6Address, "is_global", True)  # RFC 3849 fixture
    def test_proxy(self):
        row = '+CGCONTRDP: 2,6,"ims.mnc001.mcc001.gprs","","","32.1.13.184.0.1.0.0.0.0.0.0.0.0.0.1","","'
        self.assertIsNone(proxy(row + '",""'))
        self.assertEqual(
            proxy(row + '32.1.13.184.0.2.0.0.0.0.0.0.0.0.0.6",""'),
            "2001:db8:2::6",
        )

    def test_lifetime(self):
        h = {
            "contact": ["<sip:other>;expires=1, <sip:me>;expires=120"],
            "expires": ["30"],
        }
        self.assertEqual(lifetime(h, "sip:me", 600), 120)
        self.assertEqual(lifetime(h, "sip:third", 600), 30)

    def test_selectors(self):
        entries = list(
            rules(
                "::1", "::2", {"port-s": 5067, "port-c": 5068, "spi-s": 10, "spi-c": 11}
            )
        )
        self.assertEqual(len(entries), 4)
        self.assertIn("sport 5068 dport 5062", entries[2][1])


class Refresh(unittest.IsolatedAsyncioTestCase):
    async def test_refresh(self):
        import imsd
        from unittest.mock import AsyncMock, Mock

        ims = imsd.IMS()
        ims.entries = [1]
        ims.impi = "test"
        ims.contact = "sip:me"
        ims.state = Mock()
        ims.exchange = AsyncMock(
            side_effect=[
                (423, {"min-expires": ["300"]}),
                (200, {"expires": ["300"]}),
                (200, {"contact": ["<sip:me>;expires=120"]}),
            ]
        )
        await ims.register()
        await ims.register()
        self.assertEqual(ims.count, 2)
        self.assertAlmostEqual(ims.refresh - ims.loop.time(), 60, delta=0.1)
        self.assertEqual(ims.exchange.call_args.args, (300, True))

    async def test_tcp_framing(self):
        import asyncio
        import imsd
        from unittest.mock import Mock, AsyncMock

        ims = imsd.IMS()
        ims.pc = "::1"
        ims.peers = {5062: 40002}
        ims.calls = Mock()
        reader = asyncio.StreamReader()
        writer = Mock()
        writer.get_extra_info.return_value = ("::1", 40002, 0, 0)
        writer.is_closing.return_value = False
        writer.drain = AsyncMock()
        data = b"INVITE sip:me SIP/2.0\r\nVia: SIP/2.0/TCP [::1]:5067\r\nContent-Length: 3\r\n\r\nsdp"
        reader.feed_data(data + data)
        reader.feed_eof()
        await ims.stream(reader, writer)
        self.assertEqual(ims.calls.request.call_count, 2)
        self.assertEqual(ims.calls.request.call_args.args[0], data.decode())
        self.assertFalse(ims.connections)
