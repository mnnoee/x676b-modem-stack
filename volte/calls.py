"""Single incoming SIP dialog. CS always has priority."""

import ctypes
import os
import re
import socket
import time
import uuid
from pathlib import Path

import media
import pdn

CALL = Path("/run/md1d/call")
CTL = Path("/run/imsd/control")
REASONS = {
    100: "Trying",
    180: "Ringing",
    200: "OK",
    400: "Bad Request",
    480: "Temporarily Unavailable",
    481: "Call Does Not Exist",
    486: "Busy Here",
    487: "Request Terminated",
    488: "Not Acceptable Here",
    501: "Not Implemented",
    603: "Decline",
}


def tag(value):
    m = re.search(r";\s*tag=([^;\s]+)", value)
    return m[1] if m else ""


class Calls:
    def __init__(self, ims):
        self.ims = ims
        self.loop = ims.loop
        self.dialog = None
        self.task = None
        self.cache = {}
        self.streams = {}
        self.control = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        CTL.unlink(missing_ok=True)
        self.control.bind(str(CTL))
        self.loop.add_reader(self.control, self.command)
        libc = ctypes.CDLL(None)
        self.fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if libc.inotify_add_watch(self.fd, bytes(CALL.parent), 128) < 0:
            raise OSError("md1d")
        self.loop.add_reader(self.fd, self.changed)
        self.publish("IDLE")

    def changed(self):
        os.read(self.fd, 65536)
        if self.dialog and not self.publish(self.state):
            self.hangup()

    def publish(self, state):
        cur = CALL.read_text()
        if "bearer=ims\n" not in cur:
            if state == "IDLE":
                return True
            if not cur.startswith("call_state=IDLE\n"):
                return False
        elif cur.startswith(f"call_state={state}\n"):
            return True
        self.state = state
        idle = state == "IDLE"
        tmp = CALL.with_suffix(".ims")
        tmp.write_text(
            f"call_state={state}\ncall_id={-1 if idle else 1}\nspeech={int(state == 'ACTIVE')}\ncaller={'' if idle else self.caller}\nlast_urc=\nupdated={int(time.time())}\nbearer={'none' if idle else 'ims'}\n"
        )
        tmp.replace(CALL)
        print("CALL", state)
        return True

    def send(self, data, key):
        if key in self.streams:
            writer = self.streams[key]
            if not writer.is_closing():
                writer.write(data)
            return
        # Only send to negotiated P-CSCF endpoints. Via sent-by may advertise
        # its server port even when the request came from its client port.
        via = data.split(b"\r\n", 2)[1]
        m = re.search(rb":(\d+)(?:;|,|$)", via)
        port = 5062
        if m and int(m[1]) == self.ims.peers[5061] and b";rport" not in via.lower():
            port = 5061
        self.ims.socks[port].sendto(data, (self.ims.pc, self.ims.peers[port]))

    def reply(self, h, code, body=""):
        to = h["to"][0]
        if code != 100 and not tag(to):
            to += ";tag=" + self.local
        via = h["via"].copy()
        via[0] = re.sub(
            r";rport(?=;|,|$)",
            f";rport={self.ims.peers[5062]};received={self.ims.pc}",
            via[0],
            count=1,
            flags=re.I,
        )
        lines = [
            f"SIP/2.0 {code} {REASONS[code]}",
            *["Via: " + v for v in via],
            "From: " + h["from"][0],
            "To: " + to,
            "Call-ID: " + h["call-id"][0],
            "CSeq: " + h["cseq"][0],
        ]
        if h["cseq"][0].endswith((" INVITE", " OPTIONS")) and code in (180, 200):
            lines.extend("Record-Route: " + v for v in h.get("record-route", []))
            lines.append(
                f'Contact: <{self.ims.contact}>;audio;+g.3gpp.icsi-ref="urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel"'
            )
            lines.append("Accept: application/sdp")
            lines.append("Allow: INVITE, ACK, CANCEL, BYE, OPTIONS")
        if body:
            lines.append("Content-Type: application/sdp")
        data = "\r\n".join(
            [*lines, f"Content-Length: {len(body.encode())}", "", body]
        ).encode()
        self.send(data, self.key(h))
        print("SIP sent", code, h["cseq"][0].split()[-1])
        if code >= 180:
            key = self.key(h)
            if len(self.cache) >= 64:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = data
            self.loop.call_later(64, self.cache.pop, key, None)
        return data

    def key(self, h):
        return (h["call-id"][0], h["cseq"][0], h["via"][0], h["from"][0], h["to"][0])

    def request(self, msg, h, writer=None):
        method, uri, version = msg.split("\r\n")[0].split()
        seq, verb = h["cseq"][0].split()
        if version != "SIP/2.0" or method != verb or not seq.isdigit():
            return
        key = self.key(h)
        if writer is not None:
            if len(self.streams) >= 128:
                self.streams.pop(next(iter(self.streams)))
            self.streams[key] = writer
            self.loop.call_later(96, self.streams.pop, key, None)
        if key in self.cache:
            return self.send(self.cache[key], key)
        print("SIP", method)
        if not self.dialog:
            self.local = uuid.uuid4().hex[:12]
        if method == "OPTIONS":
            sent_by = re.search(r":(\d+)(?:;|,|$)", h["via"][0])
            print(
                "OPTIONS Via port",
                sent_by[1] if sent_by else "default",
                "rport",
                ";rport" in h["via"][0],
            )
            return self.reply(h, 200, media.answer(self.ims.ue, 0, 104, True, False))
        if method == "INVITE":
            if self.dialog or self.task or not self.ims.registered:
                return self.reply(h, 486)
            if tag(h["to"][0]):
                return self.reply(h, 481)
            contact = re.search(r"<?(sip:[^>\s]+)", h.get("contact", [""])[0])
            if not contact or not tag(h["from"][0]):
                return self.reply(h, 400)
            self.reply(h, 100)
            try:
                self.params = media.offer(msg.split("\r\n\r\n", 1)[1])
            except (ValueError, IndexError):
                print(
                    "unsupported SDP",
                    [
                        line[:100]
                        for line in msg.splitlines()
                        if line.startswith(("m=", "a=rtpmap:", "a=fmtp:"))
                    ][:12],
                )
                return self.reply(h, 488)
            caller = re.search(
                r"(?:tel|sip):(\+?\d{1,20})", h.get("p-asserted-identity", h["from"])[0]
            )
            self.caller = (
                caller[1] if caller and "id" not in h.get("privacy", [""])[0] else ""
            )
            if not self.publish("RINGING"):
                return self.reply(h, 486)
            self.dialog = h
            self.address = self.ims.ue
            self.target = contact[1]
            self.timer = self.loop.call_later(60, self.hangup)
            return self.reply(h, 180)
        inv = self.dialog
        if (
            not inv
            or h["call-id"] != inv["call-id"]
            or tag(h["from"][0]) != tag(inv["from"][0])
        ):
            if method != "ACK":
                self.reply(h, 481)
            return
        same = seq == inv["cseq"][0].split()[0]
        if method == "CANCEL" and same and h["via"][0] == inv["via"][0]:
            self.reply(h, 200)
            if self.state == "RINGING":
                self.reply(inv, 487)
                self.finish()
            return
        if tag(h["to"][0]) != self.local:
            if method != "ACK":
                self.reply(h, 481)
            return
        if method == "ACK":
            if same and self.state == "ANSWERING":
                self.timer.cancel()
                if not self.publish("ACTIVE"):
                    return self.hangup()
                self.task = self.loop.create_task(media.bridge(self.rtp, *self.params))
                self.task.add_done_callback(self.ended)
        elif method == "BYE" and int(seq) > int(inv["cseq"][0].split()[0]):
            self.reply(h, 200)
            self.finish()
        else:
            self.reply(h, 501)

    def ended(self, task):
        self.task = None
        if not task.cancelled() and task.exception():
            print("media", type(task.exception()).__name__)
        if self.dialog:
            self.hangup()
        self.rtp.close()

    def retry(self, packet, delay):
        if self.loop.time() >= self.deadline:
            return self.hangup()
        if 5062 not in self.ims.socks:
            self.timer = self.loop.call_later(1, self.retry, packet, delay)
            return
        self.send(packet, self.key(self.dialog))
        self.timer = self.loop.call_later(delay, self.retry, packet, min(4, delay * 2))

    def command(self):
        cmd = self.control.recv(64).strip()
        if (
            re.fullmatch(rb"dial \+[0-9]{7,15}", cmd)
            and not self.dialog
            and not self.task
            and self.ims.registered
        ):
            return self.dial(cmd.decode().split()[1])
        if not self.dialog:
            return
        if cmd == b"answer" and self.state == "RINGING":
            if not self.ims.registered:
                return
            if not self.publish("ANSWERING"):
                return self.hangup()
            self.rtp = pdn.udp(self.ims.ue, 0)
            body = media.answer(
                self.ims.ue, self.rtp.getsockname()[1], *self.params[1:]
            )
            packet = self.reply(self.dialog, 200, body)
            self.timer.cancel()
            self.deadline = self.loop.time() + 32
            self.timer = self.loop.call_later(0.5, self.retry, packet, 1)
        elif cmd in (b"reject", b"busy", b"hangup"):
            self.hangup(486 if cmd == b"busy" else 603)

    def hangup(self, code=480):
        h = self.dialog
        if not h:
            return
        if 5061 not in self.ims.socks:
            return self.finish()
        if self.state == "DIALING":
            self.client("CANCEL", self.target, self.branch)
            return self.finish()
        if self.state == "RINGING":
            self.reply(h, code)
        else:
            lines = [
                f"BYE {self.target} SIP/2.0",
                f"Via: SIP/2.0/UDP [{self.ims.ue}]:5062;branch=z9hG4bK-{uuid.uuid4().hex};rport",
                "Max-Forwards: 70",
                "From: " + h["to"][0] + ";tag=" + self.local,
                "To: " + h["from"][0],
                "Call-ID: " + h["call-id"][0],
                "CSeq: 2 BYE",
                *["Route: " + v for v in h.get("record-route", [])],
                "Security-Verify: " + self.ims.verify,
                "Content-Length: 0",
                "",
                "",
            ]
            self.ims.socks[5061].sendto(
                "\r\n".join(lines).encode(), (self.ims.pc, self.ims.peers[5061])
            )
        self.finish()

    def finish(self):
        self.timer.cancel()
        if self.task:
            self.task.cancel()
        elif self.state in ("ANSWERING", "DIALING") and hasattr(self, "rtp"):
            self.rtp.close()
        self.dialog = None
        self.publish("IDLE")

    def client(self, method, uri, branch, body=""):
        h = self.dialog
        lines = [
            f"{method} {uri} SIP/2.0",
            f"Via: SIP/2.0/UDP [{self.ims.ue}]:5062;branch=z9hG4bK-{branch};rport",
            "Max-Forwards: 70",
            "From: " + h["to"][0] + ";tag=" + self.local,
            "To: " + h["from"][0],
            "Call-ID: " + h["call-id"][0],
            f"CSeq: 1 {method}",
            *["Route: " + v for v in h["record-route"]],
            "Security-Verify: " + self.ims.verify,
        ]
        if body:
            lines.extend(
                [
                    f'Contact: <{self.ims.contact}>;+g.3gpp.icsi-ref="urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel"',
                    "P-Preferred-Identity: " + self.ims.identity,
                    "P-Preferred-Service: urn:urn-7:3gpp-service.ims.icsi.mmtel",
                    "P-Access-Network-Info: 3GPP-E-UTRAN-FDD",
                    "Require: sec-agree",
                    "Proxy-Require: sec-agree",
                    "Content-Type: application/sdp",
                ]
            )
        packet = "\r\n".join(
            [*lines, f"Content-Length: {len(body)}", "", body]
        ).encode()
        self.ims.socks[5061].sendto(packet, (self.ims.pc, self.ims.peers[5061]))

    def dial(self, number):
        self.caller = number
        self.address = self.ims.ue
        self.rtp = pdn.udp(self.address, 0)
        if not self.publish("DIALING"):
            self.rtp.close()
            return
        self.target = "tel:" + number
        self.local = uuid.uuid4().hex[:12]
        self.branch = uuid.uuid4().hex
        self.dialog = {
            "to": [self.ims.identity],
            "from": ["<" + self.target + ">"],
            "call-id": [uuid.uuid4().hex],
            "cseq": ["0 INVITE"],
            "record-route": self.ims.routes,
        }
        self.timer = self.loop.call_later(40, self.hangup)
        self.client(
            "INVITE",
            self.target,
            self.branch,
            media.answer(self.address, self.rtp.getsockname()[1], 104, True, False),
        )

    def response(self, msg, h, code):
        if not self.dialog or self.dialog["call-id"] != h["call-id"]:
            return
        if h["cseq"] != ["1 INVITE"] or self.dialog["cseq"] != ["0 INVITE"]:
            return
        print("INVITE", code)
        if code < 200:
            return
        self.dialog["from"] = h["to"]
        if code >= 300:
            self.client("ACK", self.target, self.branch)
            return self.finish()
        self.dialog["record-route"] = h.get("record-route", [])[::-1]
        contact = re.search(r"(sip:[^>\s]+)", h.get("contact", [""])[0])
        if contact:
            self.target = contact[1]
        self.client("ACK", self.target, uuid.uuid4().hex)
        if self.state != "DIALING":
            return
        self.timer.cancel()
        self.state = "ANSWERING"
        try:
            self.params = media.offer(msg.split("\r\n\r\n", 1)[1])
        except (ValueError, IndexError):
            return self.hangup()
        if self.params[1:3] != (104, True) or not self.publish("ACTIVE"):
            return self.hangup()
        self.task = self.loop.create_task(media.bridge(self.rtp, *self.params))
        self.task.add_done_callback(self.ended)
