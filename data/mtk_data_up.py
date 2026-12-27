#!/usr/bin/env python3
"""MTK MT6789 data call: activate the default bearer and report id/ip.

Routes all AT commands through `md1d at` (never opens /dev/ttyC0 directly,
so it cannot race with md1d atd during voice calls or URC handling).
Catches the +EIF indication from the command reply or the md1d urc.log tail,
acknowledges it immediately and prints:

    EIFID=<id>
    EIFIP=<ipv4>

so a shell wrapper can configure ccmni<id % 100>.

Usage: mtk_data_up.py [apn]
"""
import os
import re
import subprocess
import sys
import time

MD1D = os.environ.get("MD1D_BIN", "/usr/local/bin/md1d")
URC_LOG = os.environ.get("MD1D_URC_LOG", "/var/log/md1/urc.log")
APN = sys.argv[1] if len(sys.argv) > 1 else "internet.mts.ru"
EIF_RE = re.compile(r"\+EIF:\s*(\d+),\s*ifup,\s*\d+,\s*([0-9.]+)")


def urc_size():
    try:
        return os.path.getsize(URC_LOG)
    except OSError:
        return 0


def urc_since(offset):
    try:
        with open(URC_LOG, "r", errors="replace") as f:
            f.seek(offset)
            return f.read()
    except OSError:
        return ""


def cmd(s, timeout_ms=8000, linger_ms=0):
    args = [MD1D, "at", "-t", str(timeout_ms)]
    if linger_ms > 0:
        args += ["-l", str(linger_ms)]
    args.append(s)
    try:
        p = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout_ms / 1000.0 + linger_ms / 1000.0 + 5.0,
        )
        out = p.stdout or ""
    except (subprocess.TimeoutExpired, OSError) as e:
        out = str(e) + "\n"
    if out:
        sys.stdout.write(out)
        sys.stdout.flush()
    return out


cmd("AT+CMEE=2")
# Start from a clean state: a still-active PDN makes the next EAPNACT fail
# with +CME ERROR: 5847.  Ignore the result (no PDN active -> error).
cmd("AT+EAPNACT=0,0", timeout_ms=20000)
cmd("AT+EGTYPE=4")
cmd("AT+EAPNLOCK=1")
cmd('AT+EAPNSET="",1,"",""')
cmd(
    'AT+EAPNSET="%s",2,"type=default,supl;protocol=IPV4V6;roaming_protocol=IPV4V6;'
    'authtype=0;carrier_enabled=1;max_conns=0;max_conns_time=0;wait_time=0;'
    'bearer_bitmask=0;inactive_timer=0"' % APN
)
cmd("AT+EAPNLOCK=0")
cmd("AT+ECNCFG=1,,,1,1,1")
cmd("AT+EDALLOW=1")

start_off = urc_size()
out = cmd('AT+EAPNACT=1,"%s","default",0' % APN, timeout_ms=45000, linger_ms=3000)

eif_id = None
eif_ip = None
m = EIF_RE.search(out)
if m:
    eif_id = int(m.group(1))
    eif_ip = m.group(2)

if eif_id is None:
    deadline = time.time() + 15.0
    while time.time() < deadline:
        tail = urc_since(start_off)
        m = EIF_RE.search(tail)
        if m:
            eif_id = int(m.group(1))
            eif_ip = m.group(2)
            sys.stdout.write(tail)
            sys.stdout.flush()
            break
        time.sleep(0.5)

if eif_id is None or not eif_ip:
    print("DATA_UP_FAILED")
    sys.exit(1)

cmd('AT+EIF=%d,"ifst","up",3' % eif_id, timeout_ms=5000)
print("EIFID=%d" % eif_id)
print("EIFIP=%s" % eif_ip)
