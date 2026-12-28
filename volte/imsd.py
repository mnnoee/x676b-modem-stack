import asyncio as aio
import base64
import json
import os
import re
import signal
import socket
import uuid
from pathlib import Path

import pdn
from calls import Calls
from volte_register import at, digest_aka_response, parse_sec_server, sim_aka_auth
from volte_rtp_call import parse_headers

ROOT = Path("/run/imsd")


def atomic(path, data):
    tmp = path.with_suffix(".new")
    tmp.write_text(data)
    tmp.replace(path)


def token():
    return uuid.uuid4().hex


def lifetime(h, contact, default):
    for line in h.get("contact", []):
        for part in line.split(","):
            if contact in part and (
                m := re.search(r";\s*expires=(\d+)", part, re.IGNORECASE)
            ):
                return int(m[1])
    return int(h.get("expires", [default])[0])


class IMS:
    def __init__(self):
        self.loop = aio.get_running_loop()
        self.stop = aio.Event()
        self.wake = aio.Event()
        self.events = None
        self.socks = {}
        self.entries = []
        self.cid = token()
        self.tag = token()[:12]
        self.seq = self.count = 0
        self.recovered = False
        self.expires = int(os.getenv("IMS_EXPIRES", "600000"))
        self.pending = None
        self.registered = False
        self.routes = self.paths = []
        self.calls = None
        self.tcp = None
        self.connections = set()

    def state(self, name, error=""):
        print(name, error)
        atomic(
            ROOT / "status",
            json.dumps(
                dict(
                    state=name,
                    error=error,
                    registrations=self.count,
                    expires=self.expires,
                    interface=getattr(self, "dev", ""),
                    routes=len(self.routes),
                    paths=len(self.paths),
                )
            )
            + "\n",
        )

    def receive(self, port):
        try:
            data, peer = self.socks[port].recvfrom(65535)
            if peer[:2] != (self.pc, self.peers[port]):
                print("unexpected SIP peer", port, peer[1], peer[0] == self.pc)
                return
            msg = data.decode("utf8", "replace")
            h = parse_headers(msg.partition("\r\n\r\n")[0])
            if msg.startswith("SIP/2.0 "):
                code = int(msg.split()[1])
                print("SIP response", port, code, h.get("cseq", [""])[0][:24])
                if (
                    self.pending
                    and not self.pending.done()
                    and code >= 200
                    and h["call-id"] == [self.cid]
                    and h["cseq"] == [f"{self.seq} REGISTER"]
                    and (
                        port == self.expected
                        or (self.expected == 5061 and port == 5062)
                    )
                ):
                    self.pending.set_result((code, h))
                elif port in (5061, 5062) and self.calls:
                    self.calls.response(msg, h, code)
            elif port == 5062 and self.calls:
                self.calls.request(msg, h)
        except Exception as e:
            print("SIP receive", type(e).__name__)

    def bind(self, port, peer):
        self.peers[port] = peer
        if port not in self.socks:
            s = self.socks[port] = pdn.udp(self.ue, port)
            self.loop.add_reader(s, self.receive, port)

    async def exchange(self, expires, protected):
        port = 5061 if protected else 5060
        self.expected = port
        self.seq += 1
        via = 5062 if protected else 5060
        uri = f"sip:{self.domain}"
        auth = f'Digest username="{self.impi}",realm="{self.domain}",nonce="",uri="{uri}",response=""'
        extra = []
        if protected:
            self.nc += 1
            nc = f"{self.nc:08x}"
            digest = digest_aka_response(
                self.impi,
                self.realm,
                self.nonce,
                uri,
                self.res,
                nc=nc,
                cnonce=self.cnonce,
            )
            auth = f'Digest username="{self.impi}",realm="{self.realm}",nonce="{self.nonce}",uri="{uri}",response="{digest}",algorithm=AKAv1-MD5,cnonce="{self.cnonce}",qop=auth,nc={nc}'
            extra = ["Security-Verify: " + self.verify]
        contact = f"sip:{self.imsi}@[{self.ue}]:{via}"
        packet = "\r\n".join(
            [
                f"REGISTER {uri} SIP/2.0",
                f"Via: SIP/2.0/UDP [{self.ue}]:{via};branch=z9hG4bK-{token()};rport",
                "Max-Forwards: 70",
                f"From: <sip:{self.impi}>;tag={self.tag}",
                f"To: <sip:{self.impi}>",
                "Call-ID: " + self.cid,
                f"CSeq: {self.seq} REGISTER",
                f'Contact: <{contact}>;audio;+g.3gpp.icsi-ref="urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel";+sip.instance="{self.imei}"',
                "Authorization: " + auth,
                "Supported: path, sec-agree",
                "Require: sec-agree",
                "Proxy-Require: sec-agree",
                "Security-Client: ipsec-3gpp;alg=hmac-md5-96;ealg=null;spi-c=10001;spi-s=10002;port-c=5061;port-s=5062",
                *extra,
                f"Expires: {expires}",
                "Content-Length: 0",
                "",
                "",
            ]
        ).encode()
        self.pending = self.loop.create_future()
        for delay in (0.5, 1, 2, 4) if expires else (0.8, 1):
            self.socks[port].sendto(packet, (self.pc, self.peers[port]))
            if (await aio.wait([self.pending], timeout=delay))[0]:
                code, h = self.pending.result()
                print("REGISTER", self.seq, code, "protected", protected)
                return code, h
        raise TimeoutError

    async def register(self):
        protected = bool(self.entries)
        for _ in range(4):
            code, h = await self.exchange(self.expires, protected)
            if code == 423:
                self.expires = int(h["min-expires"][0])
                continue
            if code == 200 and protected:
                self.expires = lifetime(h, self.contact, self.expires)
                if self.expires <= 0:
                    raise ValueError
                self.routes = h.get("service-route", [])
                self.paths = h.get("path", [])
                self.identity = h.get("p-associated-uri", [f"<sip:{self.impi}>"])[
                    0
                ].split(",")[0]
                self.count += 1
                self.recovered = False
                self.registered = True
                self.refresh = self.loop.time() + min(
                    self.expires * 0.5, float(os.getenv("IMS_REFRESH_MAX", "86400"))
                )
                self.state("REGISTERED")
                return
            if (
                code == 403
                and not self.recovered
                and not (self.calls and self.calls.dialog)
            ):
                self.recovered = True
                await aio.to_thread(pdn.invalidate, self.pc)
            if code != 401:
                raise RuntimeError("SIP")
            if protected:
                protected = False
                continue
            www = h["www-authenticate"][0]
            self.realm = re.search(r'realm="([^"]+)"', www)[1]
            self.nonce = re.search(r'nonce="([^"]+)"', www)[1]
            raw = base64.b64decode(self.nonce, validate=True)
            self.verify = h["security-server"][0]
            sec = parse_sec_server(self.verify)
            if (
                len(raw) < 32
                or sec["ealg"] != "null"
                or "alg=hmac-md5-96" not in self.verify
            ):
                raise ValueError
            status, keys = await aio.to_thread(sim_aka_auth, raw[:16], raw[16:32])
            if status != "ok":
                raise RuntimeError("AKA")
            self.res, _, ik = keys
            self.cnonce = token()
            self.nc = 0
            self.bind(5061, sec["port-s"])
            self.bind(5062, sec["port-c"])
            pdn.clean(self.entries)
            (ROOT / "selectors").unlink(missing_ok=True)
            self.entries = list(pdn.rules(self.ue, self.pc, sec))
            atomic(ROOT / "selectors", json.dumps(self.entries))
            pdn.install(self.entries, ik)
            if not self.tcp:
                listener = pdn.udp(self.ue, 5062, socket.SOCK_STREAM)
                self.tcp = await aio.start_server(
                    self.stream, sock=listener, limit=65535
                )
            protected = True
        raise RuntimeError("challenge")

    async def stream(self, reader, writer):
        peer = writer.get_extra_info("peername")
        try:
            if (
                peer[:2] != (self.pc, self.peers.get(5062))
                or len(self.connections) >= 4
            ):
                return
            print("SIP TCP connected", peer[1])
            self.connections.add(writer)
            while not writer.is_closing():
                head = await aio.wait_for(reader.readuntil(b"\r\n\r\n"), 180)
                if head == b"\r\n\r\n":
                    writer.write(b"\r\n")
                    await writer.drain()
                    continue
                start = head.lstrip(b"\r\n").decode("utf8", "replace")
                h = parse_headers(start)
                lengths = h.get("content-length", h.get("l", []))
                if len(lengths) != 1 or not 0 <= int(lengths[0]) <= 65535:
                    break
                body = await aio.wait_for(reader.readexactly(int(lengths[0])), 8)
                msg = start + body.decode("utf8", "replace")
                if not re.match(r"SIP/2.0/TCP ", h["via"][0], re.I):
                    break
                self.calls.request(msg, h, writer)
                await writer.drain()
        except (
            ConnectionError,
            TimeoutError,
            aio.IncompleteReadError,
            aio.LimitOverrunError,
            KeyError,
            ValueError,
            IndexError,
        ):
            pass
        finally:
            self.connections.discard(writer)
            writer.close()

    async def session(self):
        self.state("PDN_WAIT")
        saved = ROOT / "selectors"
        if saved.exists() and pdn.NS.exists():
            pdn.clean(json.loads(saved.read_text()))
            saved.unlink()
        self.imsi, self.imei, self.dev, self.pc = await aio.to_thread(pdn.prepare)
        self.domain = f"ims.mnc0{self.imsi[3:5]}.mcc{self.imsi[:3]}.3gppnetwork.org"
        self.impi = f"{self.imsi}@{self.domain}"
        async with aio.timeout(16):
            self.ue = pdn.address(self.dev)
            while not self.ue:
                await self.wait(1)
                if self.stop.is_set():
                    return
                self.ue = pdn.address(self.dev)
        if self.calls and self.calls.dialog and self.calls.address != self.ue:
            self.calls.finish()
        self.contact = f"sip:{self.imsi}@[{self.ue}]:5062"
        self.peers = {}
        self.bind(5060, 5060)
        if not self.calls:
            self.calls = Calls(self)
        try:
            self.events = pdn.bearer_events(self.loop, self.wake)
        except OSError:
            print("URC log unavailable")
        self.state("REGISTERING")
        await self.register()
        check = self.loop.time() + 30
        while not self.stop.is_set():
            now = self.loop.time()
            if now >= check or self.wake.is_set():
                self.wake.clear()
                if (
                    pdn.address(self.dev) != self.ue
                    or pdn.proxy(await aio.to_thread(at, "AT+CGCONTRDP=2")) != self.pc
                    or not pdn.healthy(self.entries)
                ):
                    raise ConnectionError
                check = self.loop.time() + 30
            if now >= self.refresh:
                self.state("RE_REGISTERING")
                try:
                    await self.register()
                except TimeoutError:
                    self.state("RE_REGISTERING", "timeout, retry with existing SA")
                    await self.wait(3)
                    if not self.stop.is_set():
                        await self.register()
            try:
                await aio.wait_for(
                    self.wake.wait(),
                    max(0.01, min(check, self.refresh) - self.loop.time()),
                )
            except TimeoutError:
                pass

    async def wait(self, delay):
        try:
            await aio.wait_for(self.stop.wait(), max(0.01, delay))
        except TimeoutError:
            pass

    def shutdown(self):
        self.stop.set()
        self.wake.set()

    async def run(self):
        for sig in (signal.SIGINT, signal.SIGTERM):
            self.loop.add_signal_handler(sig, self.shutdown)
        backoff = 2
        while not self.stop.is_set():
            try:
                await self.session()
                if self.calls:
                    self.calls.hangup()
                if self.registered and pdn.healthy(self.entries):
                    await self.exchange(0, True)
            except Exception as e:
                import traceback

                last = traceback.extract_tb(e.__traceback__)[-1]
                self.state("BACKOFF", f"{type(e).__name__} {last.name}:{last.lineno}")
            finally:
                if self.tcp:
                    self.tcp.close()
                    self.tcp = None
                for writer in self.connections:
                    writer.close()
                if self.events:
                    self.events.close()
                    self.events = None
                for s in self.socks.values():
                    self.loop.remove_reader(s)
                    s.close()
                self.socks.clear()
                pdn.clean(self.entries)
                (ROOT / "selectors").unlink(missing_ok=True)
                self.entries = []
                if self.registered:
                    backoff = 2
                self.registered = False
                if self.calls and self.calls.dialog and not self.stop.is_set():
                    print("recovering signaling during call")
            await self.wait(backoff)
            backoff = min(60, backoff * 2)
        if self.calls:
            if self.calls.dialog:
                self.calls.finish()
            if self.calls.task:
                await aio.gather(self.calls.task, return_exceptions=True)
        self.state("STOPPED")


async def main():
    await IMS().run()


if __name__ == "__main__":
    aio.run(main())
