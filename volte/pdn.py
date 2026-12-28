"""Manage CID 2 from the host. Only sockets enter the IMS namespace."""

import csv
import json
import os
import re
import socket
import subprocess
from ipaddress import IPv6Address
from pathlib import Path

from volte_register import at, dec_v6_dotted, dec_v6_hex_bytes, get_imei_urn

NS = Path("/run/netns/ims")


def run(*args, check=True):
    return subprocess.run(
        args, check=check, stdout=subprocess.PIPE, text=True, timeout=5
    ).stdout


def ip(*args, check=True):
    return run("ip", "-n", "ims", *args, check=check)


def udp(addr, port, kind=socket.SOCK_DGRAM):
    with open("/proc/thread-self/ns/net", "rb") as home, NS.open("rb") as ns:
        os.setns(ns.fileno())
        try:
            s = socket.socket(socket.AF_INET6, kind)
            s.setblocking(False)
            if kind == socket.SOCK_STREAM:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((addr, port))
            return s
        finally:
            os.setns(home.fileno())


def proxy(reply):
    for line in reply.splitlines():
        if not line.startswith("+CGCONTRDP:"):
            continue
        row = next(csv.reader([line.split(":", 1)[1].strip()]))
        if len(row) < 8 or row[0] != "2" or row[2].lower().split(".")[0] != "ims":
            continue
        for field in row[7:9]:
            try:
                addr = IPv6Address(
                    dec_v6_dotted(field) if field.count(".") == 15 else field
                )
                if addr.is_global:
                    return str(addr)
            except ValueError:
                pass


def address(dev):
    for link in json.loads(
        ip("-j", "-6", "addr", "show", "dev", dev, "scope", "global")
    ):
        for a in link["addr_info"]:
            if not any(a.get(k) for k in ("tentative", "deprecated", "dadfailed")):
                return a["local"]


def prepare():
    if "md1:4" not in Path("/sys/kernel/ccci/boot").read_text():
        raise RuntimeError("MD1")
    imsi = re.search(r"(?m)^([0-9]{14,15})\s*$", at("AT+CIMI", 5000))[1]
    if not NS.exists():
        run("ip", "netns", "add", "ims")
    devs = [
        l["ifname"]
        for l in json.loads(ip("-j", "link"))
        if re.fullmatch("ccmni[1-9][0-9]*", l["ifname"])
    ]
    pc = proxy(at("AT+CGCONTRDP=2"))
    if not pc or len(devs) != 1 or not address(devs[0]):
        contexts = at("AT+CGDCONT?")
        cid = re.search(r'\+CGDCONT: *2,"[^"]*","([^"]*)"', contexts)
        if "OK" not in contexts or (
            cid and cid[1].lower().split(".")[0] not in ("", "ims")
        ):
            raise RuntimeError("CID")
        at("AT+EIMS=1")
        at("AT+CGACT=0,2")
        at('AT+CGDCONT=2,"IPV4V6","ims","",0,0,0,0,1,0')
        log = Path("/var/log/md1/urc.log")
        offset = log.stat().st_size if log.exists() else None
        reply = at("AT+CGACT=1,2", 15000, 1500)
        if offset is not None and "+EIF:" not in reply:
            with log.open("rb") as f:
                f.seek(offset)
                reply += f.read().decode(errors="replace")
        eif, raw = re.search(r"\+EIF: *(\d+), *ifup, *\d+, *([^,\s]+)", reply).groups()
        dev = f"ccmni{int(eif) % 100}"
        if dev == "ccmni0":
            raise RuntimeError("default bearer")
        at(f'AT+EIF={eif},"ifst","up",3')
        for old in devs:
            if old != dev:
                ip("link", "set", old, "netns", "1")
        if dev not in devs:
            run("ip", "link", "set", dev, "netns", "ims")
        ip("link", "set", "lo", "up")
        run(
            "ip",
            "netns",
            "exec",
            "ims",
            "sysctl",
            "-qw",
            *[
                f"net.ipv6.conf.{dev}.{setting}"
                for setting in ("accept_ra=2", "autoconf=1", "disable_ipv6=0")
            ],
        )
        ip("link", "set", dev, "mtu", "1500", "up")
        if raw.count(":") == 15:
            ip("-6", "addr", "replace", dec_v6_hex_bytes(raw) + "/64", "dev", dev)
        pc = proxy(at("AT+CGCONTRDP=2"))
    else:
        dev = devs[0]
    if not pc:
        raise RuntimeError("proxy")
    ip("-6", "route", "replace", "default", "dev", dev)
    return imsi, get_imei_urn(), dev, pc


def rules(ue, pc, sec):
    for src, dst, sport, dport, spi, direction in (
        (ue, pc, 5061, sec["port-s"], sec["spi-s"], "out"),
        (ue, pc, 5062, sec["port-c"], sec["spi-c"], "out"),
        (pc, ue, sec["port-c"], 5062, 10002, "in"),
        (pc, ue, sec["port-s"], 5061, 10001, "in"),
    ):
        pair = f"src {src} dst {dst}"
        yield (
            f"{pair} proto esp spi {spi}",
            f"{pair} sport {sport} dport {dport}",
            direction,
        )


def install(entries, ik):
    for sa, sel, d in entries:
        ip(
            "xfrm",
            "state",
            "add",
            *sa.split(),
            "mode",
            "transport",
            "auth-trunc",
            "hmac(md5)",
            "0x" + ik.hex(),
            "96",
            "enc",
            "cipher_null",
            "",
            "sel",
            *sel.split(),
        )
        ip(
            "xfrm",
            "policy",
            "add",
            *sel.split(),
            "dir",
            d,
            "tmpl",
            *sa.split(),
            "mode",
            "transport",
        )


def clean(entries):
    for sa, sel, d in entries:
        ip("xfrm", "state", "delete", *sa.split(), check=False)
        ip("xfrm", "policy", "delete", *sel.split(), "dir", d, check=False)


def healthy(entries):
    for kind in ("state", "policy"):
        output = ip("xfrm", kind)
        if not all(
            f"spi 0x{int(sa.split()[-1]):08x}" in output for sa, _, _ in entries
        ):
            return False
    return True


def bearer_events(loop, notify):
    from urc import Journal

    def changed(line):
        if re.search(rb"\+(?:EIF|CGEV|CIREGU|EWIFIPDNACT):", line):
            notify.set()

    return Journal(loop, changed)


def invalidate(pc):
    # A stale security association on the proxy can survive loss of local SAs.
    if proxy(at("AT+CGCONTRDP=2")) == pc:
        at("AT+CGACT=0,2", 8000)
