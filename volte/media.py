"""One 20 ms AMR-WB frame per packet, RFC 4867."""

import asyncio as aio
from collections import deque
import ctypes as c
import re
import secrets
import struct
import subprocess
from ipaddress import IPv6Address

from volte_rtp_call import setup_alsa_for_volte

BITS = (132, 177, 253, 285, 317, 365, 397, 461, 477, 40)


def pack(frame, oa):
    if oa:
        return b"\x80" + frame
    bits = BITS[frame[0] >> 3]
    payload = int.from_bytes(frame[1:], "big") >> (8 * (len(frame) - 1) - bits)
    word = ((512 | (frame[0] >> 2)) << bits) | payload
    return (word << (-(10 + bits) % 8)).to_bytes((17 + bits) // 8, "big")


def unpack(data, oa):
    if len(data) < 2:
        return
    toc = data[1] if oa else ((int.from_bytes(data[:2], "big") >> 6) & 63) << 2
    ft = toc >> 3
    if ft >= len(BITS) or not toc & 4:
        return
    bits = BITS[ft]
    size = (bits + 7) // 8
    if oa:
        return data[1:] if len(data) == size + 2 else None
    if len(data) != (bits + 17) // 8:
        return
    word = (int.from_bytes(data, "big") >> (-(10 + bits) % 8)) & ((1 << bits) - 1)
    return bytes([toc]) + (word << (-bits % 8)).to_bytes(size, "big")


def offer(body):
    session, audio = body.replace("\r", "").split("\nm=")
    kind, port, proto, *formats = audio.splitlines()[0].split()
    if kind != "audio" or proto != "RTP/AVP" or not 0 < int(port) < 65536:
        raise ValueError
    host = IPv6Address(re.findall(r"^c=IN IP6 (\S+)", session + "\n" + audio, re.M)[-1])
    if not host.is_global or host.is_multicast:
        raise ValueError
    for fmt in formats:
        if not 96 <= int(fmt) <= 127:
            continue
        if not re.search(
            rf"^a=rtpmap:{fmt} +AMR-WB/16000(?:/1)? *$", audio, re.M | re.I
        ):
            continue
        match = re.search(rf"^a=fmtp:{fmt} +(.+)", audio, re.M)
        params = (
            dict(
                p.strip().lower().split("=", 1) for p in match[1].split(";") if "=" in p
            )
            if match
            else {}
        )
        if "8" not in params.get("mode-set", "8").split(",") or any(
            params.get(k, "0") != "0" for k in ("crc", "interleaving", "robust-sorting")
        ):
            continue
        return (
            (str(host), int(port)),
            int(fmt),
            params.get("octet-align") == "1",
            "a=rtcp-mux" in audio.splitlines(),
        )
    raise ValueError


def answer(ip, port, pt, oa, mux):
    return "\r\n".join(
        [
            "v=0",
            f"o=- {secrets.randbits(32)} 1 IN IP6 {ip}",
            "s=-",
            f"c=IN IP6 {ip}",
            "t=0 0",
            f"m=audio {port} RTP/AVP {pt}",
            f"a=rtpmap:{pt} AMR-WB/16000",
            f"a=fmtp:{pt} octet-align={int(oa)};mode-set=8",
            "a=ptime:20",
            "a=sendrecv",
            *(["a=rtcp-mux"] if mux else []),
            "",
        ]
    )


async def bridge(sock, dest, pt, oa, mux):
    enc = c.CDLL("/usr/local/lib/libvo-amrwbenc.so.0")
    dec = c.CDLL("libopencore-amrwb.so.0")
    enc.E_IF_init.restype = dec.D_IF_init.restype = c.c_void_p
    e, d = c.c_void_p(enc.E_IF_init()), c.c_void_p(dec.D_IF_init())
    if not e or not d:
        raise RuntimeError("codec")
    loop = aio.get_running_loop()
    tx = rx = octets = 0
    children = []
    locked = False
    # Pace playback by capture periods. DTX and late packets must not starve
    # the PCM device. Bound the queue to 120 ms including initial prefill.
    audio = deque(maxlen=6)
    silence = bytes(640)

    def receive():
        nonlocal dest, rx, locked
        pkt, src = sock.recvfrom(2048)
        if (
            src[0] != dest[0]
            or locked
            and src[:2] != dest
            or len(pkt) < 14
            or pkt[1] & 127 != pt
        ):
            return
        frame = unpack(payload(pkt, pt), oa)
        if not frame:
            return
        dest = src[:2]
        locked = True
        buf = c.create_string_buffer(640)
        dec.D_IF_decode(d, frame, buf, 0)
        audio.append(buf.raw)
        rx += 1

    try:
        setup_alsa_for_volte(True)
        subprocess.run(
            [
                "alsaucm",
                "-c",
                "mt6789mt6366",
                "set",
                "_verb",
                "VoiceCall",
                "set",
                "_enadev",
                "Earpiece",
            ],
            check=True,
            timeout=4,
        )
        args = [
            "-q",
            "-t",
            "raw",
            "-f",
            "S16_LE",
            "-r",
            "16000",
            "-c",
            "1",
            "--buffer-time=80000",
        ]
        play = await aio.create_subprocess_exec(
            "aplay", "-D", "hw:0,0", *args, stdin=aio.subprocess.PIPE
        )
        children.append(play)
        play.stdin.write(silence * 6)
        rec = await aio.create_subprocess_exec(
            "arecord", "-D", "hw:0,9", *args, stdout=aio.subprocess.PIPE
        )
        children.append(rec)
        loop.add_reader(sock, receive)
        buf = c.create_string_buffer(128)
        seq, ts, ssrc = [secrets.randbits(32) for _ in range(3)]
        gain_set = False
        while play.returncode is None:
            raw = await aio.wait_for(rec.stdout.readexactly(640), 3)
            if not gain_set:
                subprocess.run(
                    ["amixer", "-q", "-c0", "cset", "name=ADDA_DL_GAIN", "32768"],
                    check=True,
                    timeout=2,
                )
                gain_set = True
            if play.stdin.transport.get_write_buffer_size() < 3200:
                play.stdin.write(audio.popleft() if audio else silence)
            n = enc.E_IF_encode(e, 8, raw, buf, 0)
            if n != 61:
                raise ValueError("AMR-WB")
            header = struct.pack(
                "!BBHII",
                128,
                pt,
                (seq + tx) & 65535,
                (ts + 320 * tx) & 0xFFFFFFFF,
                ssrc,
            )
            speech = pack(buf.raw[:n], oa)
            sock.sendto(header + speech, dest)
            octets += len(speech)
            tx += 1
            if mux and tx % 250 == 0:
                sock.sendto(sender_report(ssrc, ts + 320 * tx, tx, octets), dest)
    finally:
        loop.remove_reader(sock)
        for child in children:
            if child.stdin:
                child.stdin.close()
            if child.returncode is None:
                child.terminate()
        for child in children:
            try:
                await aio.wait_for(child.communicate(), 1)
            except TimeoutError:
                if child.returncode is None:
                    child.kill()
                await child.wait()
        enc.E_IF_exit(e)
        dec.D_IF_exit(d)
        subprocess.run(
            [
                "alsaucm",
                "-c",
                "mt6789mt6366",
                "set",
                "_verb",
                "VoiceCall",
                "set",
                "_verb",
                "Inactive",
            ],
            timeout=4,
        )
        setup_alsa_for_volte(False)
        print(f"RTP_STATS AMR-WB 23850 oa={oa} rx={rx} tx={tx}")


def sender_report(ssrc, stamp, count, octets):
    import time

    seconds, ns = divmod(time.time_ns(), 10**9)
    sr = struct.pack(
        "!BBH6I",
        128,
        200,
        6,
        ssrc,
        (seconds + 2208988800) & 0xFFFFFFFF,
        (ns << 32) // 10**9,
        stamp & 0xFFFFFFFF,
        count,
        octets,
    )
    name = f"{ssrc:08x}".encode()
    return sr + struct.pack("!BBHIBB8sxx", 129, 202, 4, ssrc, 1, len(name), name)


def payload(pkt, pt):
    # Dynamic PT 96..127 cannot collide with muxed RTCP 192..223.
    if len(pkt) < 12 or pkt[0] >> 6 != 2 or pkt[1] & 127 != pt:
        return b""
    offset = 12 + 4 * (pkt[0] & 15)
    if pkt[0] & 16:
        if len(pkt) < offset + 4:
            return b""
        offset += 4 + 4 * int.from_bytes(pkt[offset + 2 : offset + 4], "big")
    if pkt[0] & 32:
        if not 0 < pkt[-1] <= len(pkt) - offset:
            return b""
        return pkt[offset : -pkt[-1]]
    return pkt[offset:]
