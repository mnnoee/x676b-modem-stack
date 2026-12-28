import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
import calls
import media

SDP = media.answer("2001:db8:1::5", 40000, 104, True, True)


class Codec(unittest.TestCase):
    def test_wire(self):
        for ft, bits in enumerate(media.BITS):
            n = (bits + 7) // 8
            frame = bytes([ft * 8 + 4]) + ((2**bits - 1) << (-bits % 8)).to_bytes(
                n, "big"
            )
            for oa in (True, False):
                packet = media.pack(frame, oa)
                self.assertEqual(media.unpack(packet, oa), frame)
                self.assertIsNone(media.unpack(packet[:-1], oa))
                if ft == 8:
                    self.assertEqual(len(packet), 62 if oa else 61)

    def test_rtcp_mux(self):
        sr = media.sender_report(1, 320, 1, 62)
        self.assertEqual(len(sr), 48)
        self.assertFalse(media.payload(sr, 104))
        self.assertEqual(
            media.payload(bytes([144, 232]) + bytes(14) + b"voice", 104), b"voice"
        )

    # RFC 3849 addresses are non-global outside the test.
    @patch.object(media.IPv6Address, "is_global", True)
    def test_offer(self):
        self.assertEqual(media.offer(SDP)[1:], (104, True, True))
        self.assertFalse(media.offer(SDP.replace("align=1", "align=0"))[2])
        for bad in ("AMR/8000", "PCMU/8000"):
            with self.assertRaises(ValueError):
                media.offer(SDP.replace("AMR-WB/16000", bad))


class Dialog(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch.object(media.IPv6Address, "is_global", True))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "call"
        path.write_text("call_state=IDLE\n")
        self.enterContext(patch.object(calls, "CALL", path))
        self.enterContext(patch.object(calls, "CTL", path.with_name("ctl")))
        self.enterContext(patch.object(calls.socket, "socket"))
        self.enterContext(patch.object(calls.pdn, "udp"))
        self.enterContext(patch.object(calls.media, "bridge", side_effect=self.bridge))
        loop = asyncio.get_running_loop()
        ims = Mock(
            loop=Mock(wraps=loop),
            socks={5061: Mock(), 5062: Mock()},
            peers={5061: 5067, 5062: 5068},
            ue="2001:db8::1",
        )
        ims.loop.add_reader = Mock()
        self.c = calls.Calls(ims)
        self.addCleanup(calls.os.close, self.c.fd)
        self.c.send = Mock()
        self.req("INVITE")

    async def bridge(self, *args):
        await asyncio.Event().wait()

    def req(self, method, local="", seq=1):
        h = {
            "from": ["<tel:+12345678>;tag=ab"],
            "to": ["<sip:ue>" + local],
            "contact": ["<sip:remote>"],
            "call-id": ["cid"],
            "via": ["udp;branch=1"],
            "cseq": [f"{seq} {method}"],
        }
        self.c.request(f"{method} sip:ue SIP/2.0\r\n\r\n" + SDP, h)

    def test_cancel(self):
        self.assertEqual(self.c.state, "RINGING")
        self.req("INVITE")
        self.req("CANCEL")
        self.assertEqual(
            [x.args[0].split()[1] for x in self.c.send.call_args_list],
            [b"100", b"180", b"180", b"200", b"487"],
        )
        self.assertEqual(self.c.state, "IDLE")

    async def test_dialog(self):
        c = self.c
        c.control.recv.return_value = b"answer"
        c.command()
        self.req("ACK", ";tag=wrong")
        self.assertIsNone(c.task)
        self.req("ACK", ";tag=" + c.local)
        self.assertEqual(c.state, "ACTIVE")
        await asyncio.sleep(0)
        self.req("BYE", ";tag=wrong", 2)
        self.assertEqual(c.state, "ACTIVE")
        self.req("BYE", ";tag=" + c.local, 2)
        self.assertEqual(c.state, "IDLE")
        await asyncio.gather(c.task, return_exceptions=True)

    def test_decline(self):
        self.c.control.recv.return_value = b"reject"
        self.c.command()
        self.assertTrue(self.c.send.call_args.args[0].startswith(b"SIP/2.0 603"))

    def test_via(self):
        c = self.c
        c.send = calls.Calls.send.__get__(c)
        via = "SIP/2.0/UDP [2001:db8::1]:5067;branch=z9hG4bK-1"
        c.dialog["via"] = [via]
        c.reply(c.dialog, 180)
        c.ims.socks[5061].sendto.assert_called_once()
        c.dialog["via"] = [via + ";rport"]
        c.reply(c.dialog, 180)
        pkt, dest = c.ims.socks[5062].sendto.call_args.args
        self.assertIn(b";rport=5068;received=", pkt)
        self.assertEqual(dest[1], 5068)
        c.finish()
