import contextlib
import io
import runpy
import socket
import tempfile
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "sms"))
sms = runpy.run_path(str(ROOT / "sms/x676b-sms-list"))
cli = runpy.run_path(str(ROOT / "x676b-modem"))


def event(ud, dcs=8, udl=None, header=False):
    pdu = (
        bytes([64 if header else 0])
        + bytes.fromhex("0491214300")
        + bytes([dcs])
        + bytes.fromhex("02102021436500")
        + bytes([len(ud) if udl is None else udl])
        + ud
    )
    return [f"[1] +CMT: ,{len(pdu)}", "[1] 00" + pdu.hex()]


class Inbox(unittest.TestCase):
    def test_text_pdu(self):
        lines = ['[1] +CMT: "+1234","","2026/12/27 12:34:56+16"', "[1] hello"]
        result, count, bad = sms["read"](lines + event("Привет".encode("utf-16-be")))
        self.assertEqual((count, bad), (2, 0))
        self.assertEqual([m.body for m in result], ["hello", "Привет"])
        self.assertEqual(result[1].sender, "+1234")
        self.assertEqual(result[1].date, "2020-01-02 12:34:56")

    def test_concat(self):
        a = event(bytes.fromhex("050003af02010041"), header=True)
        b = event(bytes.fromhex("050003af02020042"), header=True)
        messages, count, bad = sms["read"](b + a + a + b)
        self.assertEqual((count, bad), (4, 0))
        self.assertEqual([m.body for m in messages], ["AB"])
        self.assertTrue(sms["read"](a)[0][0].part)

    def test_gsm(self):
        messages, _, _ = sms["read"](event(bytes.fromhex("e8329bfd06"), 0, 5))
        self.assertEqual(messages[0].body, "hello")

    def test_malformed(self):
        self.assertEqual(
            sms["read"](["[1] +CMT: ,12", "[1] 0001", "[2] +CMT: ,4"]), ([], 2, 2)
        )


class CLI(unittest.TestCase):
    def test_ussd(self):
        payload = "Баланс".encode("utf-16-be").hex()
        fake = subprocess.CompletedProcess([], 0, f'OK\n+CUSD: 2,"{payload}",72\n')
        with patch("subprocess.run", return_value=fake) as run:
            for hide in (True, False):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli["show_ussd"](fake.stdout, hide), 0)
                self.assertEqual("Баланс" in out.getvalue(), not hide)
            run.assert_not_called()

    def test_invalid_ussd(self):
        with patch("subprocess.run") as run:
            with self.assertRaises(ValueError):
                cli["ussd"]('*100#"\nAT', False)
            run.assert_not_called()

    def test_zero_limit(self):
        with (
            patch.object(sys, "argv", ["x676b-modem", "sms", "list", "--limit", "0"]),
            patch("os.execvp") as execute,
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            cli["main"]()
        execute.assert_not_called()

    def test_commands(self):
        for args, target in [
            ("sms list --all", "x676b-sms-list"),
            ("call answer --cs", "x676b-incall"),
            ("call dial 123 --cs", "x676b-outcall"),
            ("data ping ya.ru", "ip"),
        ]:
            with (
                patch.object(sys, "argv", ["x676b-modem", *args.split()]),
                patch("os.execvp") as execute,
            ):
                cli["main"]()
                self.assertEqual(Path(execute.call_args.args[0]).name, target)
                if target == "ip":
                    self.assertEqual(
                        execute.call_args.args[1][1:5], ["netns", "exec", "lte", "ping"]
                    )


class IMSControl(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.status = root / "status"
        self.call = root / "call"
        self.enterContext(
            patch.dict(cli["main"].__globals__, IMS=self.status, CALL=self.call)
        )
        self.server = self.enterContext(
            socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        )
        self.server.bind(str(root / "control"))
        self.server.settimeout(0.5)
        self.status.write_text('{"state":"REGISTERED"}')
        self.call.write_text("call_state=RINGING\nbearer=ims\nlast_urc=private\n")

    def command(self, *args):
        with patch.object(sys, "argv", ["x676b-modem", "call", *args]):
            return cli["main"]()

    def test_status(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.command("status"), 0)
        self.assertEqual(
            out.getvalue(), '{"state":"REGISTERED"}\ncall_state=RINGING\nbearer=ims\n'
        )

    def test_commands(self):
        for verb in ("answer", "busy", "reject"):
            self.assertEqual(self.command(verb), 0)
            self.assertEqual(self.server.recv(64), verb.encode())
        self.status.write_text('{"state":"RE_REGISTERING"}')
        self.call.write_text("call_state=IDLE\n")
        self.command("dial", "+12025550123")
        self.assertEqual(self.server.recv(64), b"dial +12025550123")
        self.status.unlink()
        self.command("hangup")
        self.assertEqual(self.server.recv(64), b"hangup")

    def test_invalid_commands_send_nothing(self):
        def refused(*args):
            with (
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as exc,
            ):
                self.command(*args)
            self.assertEqual(exc.exception.code, 2)

        refused("dial", "+12025550123")
        refused("dial")
        refused("answer", "123")
        self.call.write_text("call_state=IDLE\n")
        refused("dial", "123456789")
        refused("dial", "+123")
        refused("answer")
        self.call.write_text("call_state=RINGING\nbearer=cs\n")
        refused("busy")
        self.status.write_text('{"state":"BACKOFF"}')
        self.call.write_text("call_state=IDLE\n")
        refused("dial", "+12025550123")
        self.server.setblocking(False)
        with self.assertRaises(BlockingIOError):
            self.server.recv(64)


class AsyncUSSD(unittest.IsolatedAsyncioTestCase):
    async def test_delayed_response(self):
        import asyncio
        import tempfile

        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "urc.log"
            path.write_text('[1] +CUSD: 0,"stale",15\n')

            def append():
                with path.open("a") as log:
                    log.write('[2] +EIF: 302, mtu, 1500\n[3] +CUSD: 2,"fresh",15\n')

            with patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess([], 0, "OK\n"),
            ) as run:
                asyncio.get_running_loop().call_later(0.05, append)
                reply = await asyncio.wait_for(cli["query_ussd"]("*100#", path), 2)
                self.assertEqual(reply, '+CUSD: 2,"fresh",15')
                self.assertEqual(run.call_args.args[0][-1], 'AT+CUSD=1,"*100#",15')
                run.assert_called_once()
