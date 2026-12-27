#!/usr/bin/env python3
"""Native VoLTE/IMS test call: REGISTER (AKA + IPsec xfrm -> 200 OK), then
send a protected SIP INVITE with AMR-WB/AMR/PCMA/PCMU SDP and print all replies
(100 Trying, 180 Ringing, 183 Session Progress, 200 OK, remote SDP), then
CANCEL/BYE cleanly.

Usage: volte_call.py <number_e164> [ring_or_hold_sec]
"""
import base64
import hashlib
import re
import select
import socket
import subprocess
import sys
import time
import uuid

from volte_register import (
    UE_PORT_C, UE_PORT_S, UE_SPI_C, UE_SPI_S,
    at, dec_v6_dotted, dec_v6_hex_bytes, digest_aka_response,
    get_imei_urn, parse_sec_server, setup_xfrm, sh, sim_aka_auth,
)


def parse_headers(msg):
    unfolded = re.sub(r"\r?\n[ \t]+", " ", msg)
    hdrs = {}
    for ln in unfolded.splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            k = k.strip().lower()
            hdrs.setdefault(k, []).append(v.strip())
    return hdrs


def build_sdp(ue_ip, rtp_port=40000):
    lines = [
        "v=0",
        f"o=- {int(time.time())} {int(time.time())} IN IP6 {ue_ip}",
        "s=x676b-volte",
        f"c=IN IP6 {ue_ip}",
        "t=0 0",
        f"m=audio {rtp_port} RTP/AVP 104 102 8 0",
        "b=AS:41",
        "b=RS:600",
        "b=RR:2000",
        "a=rtpmap:104 AMR-WB/16000",
        "a=fmtp:104 mode-change-capability=2;max-red=0",
        "a=rtpmap:102 AMR/8000",
        "a=fmtp:102 mode-change-capability=2;max-red=0",
        "a=rtpmap:8 PCMA/8000",
        "a=rtpmap:0 PCMU/8000",
        "a=ptime:20",
        "a=maxptime:240",
        "a=sendrecv",
    ]
    return "\r\n".join(lines) + "\r\n"


def run_in_ims(py_code):
    path = "/var/tmp/volte_ims_worker.py"
    with open(path, "w") as f:
        f.write(py_code)
    return sh(f"ip netns exec ims python3 {path}")


def main():
    if len(sys.argv) < 2:
        print(f"usage: {sys.argv[0]} <number_e164> [hold_sec]", file=sys.stderr)
        return 2
    callee = sys.argv[1]
    hold_sec = int(sys.argv[2]) if len(sys.argv) > 2 else 18

    imsi = re.search(r"(\d{14,15})", at("AT+CIMI", 5000)).group(1)
    imei_urn = get_imei_urn()
    domain = f"ims.mnc0{imsi[3:5]}.mcc{imsi[:3]}.3gppnetwork.org"
    impi = f"{imsi}@{domain}"
    impu = f"sip:{impi}"

    # 1. LTE + IMS PDN
    at("AT+EIMS=1", 5000)
    at("AT+ERAT=3", 10000)
    for _ in range(15):
        if ",7" in at("AT+COPS?", 5000) and "CGATT: 1" in at("AT+CGATT?", 5000):
            break
        time.sleep(1)
    at("AT+ECNCFG=1,,,1,1,1", 5000)
    at("AT+EDALLOW=1", 5000)
    at("AT+CGACT=0,2", 8000)
    at('AT+CGDCONT=2,"IPV4V6","ims","",0,0,0,0,1,0', 5000)
    em = None
    for _ in range(4):
        time.sleep(2)
        act = at("AT+CGACT=1,2", 15000, 1500)
        em = re.search(r"\+EIF:\s*(\d+),\s*ifup,\s*\d+,\s*([^,\r\n]+)", act)
        if em:
            break
    if not em:
        print("FATAL: no +EIF ifup")
        at("AT+ERAT=6", 10000)
        return 1

    eif_id = int(em.group(1))
    ifname = f"ccmni{eif_id % 100}"
    raw_eif = em.group(2).strip()
    at(f'AT+EIF={eif_id},"ifst","up",3', 5000)
    rdp = at("AT+CGCONTRDP=2", 5000)
    pcscf = dec_v6_dotted(re.findall(r'"(\d+(?:\.\d+){15})"', rdp)[-1])

    # 2. netns ims + SLAAC global IPv6
    sh("ip netns del ims 2>/dev/null || true")
    sh("ip netns add ims")
    sh(f"ip link set {ifname} netns ims 2>/dev/null || ip netns exec lte ip link set {ifname} netns ims 2>/dev/null || true")
    sh("ip netns exec ims ip link set lo up")
    sh(f"ip netns exec ims sysctl -w net.ipv6.conf.{ifname}.accept_ra=2 net.ipv6.conf.{ifname}.autoconf=1 net.ipv6.conf.{ifname}.disable_ipv6=0 >/dev/null 2>&1 || true")
    sh(f"ip netns exec ims ip link set {ifname} mtu 1500 up")
    if ":" in raw_eif:
        ll = dec_v6_hex_bytes(raw_eif)
        sh(f"ip netns exec ims ip -6 addr replace {ll}/64 dev {ifname}")

    ue_ip = None
    for _ in range(16):
        out = sh(f"ip netns exec ims ip -6 addr show dev {ifname} scope global")
        gm = re.search(r"inet6\s+([0-9a-f:]+)/", out)
        if gm:
            ue_ip = gm.group(1)
            break
        time.sleep(0.5)
    print(f"IMS if={ifname} UE={ue_ip} P-CSCF={pcscf}")
    if not ue_ip:
        at("AT+CGACT=0,2", 5000)
        at("AT+ERAT=6", 10000)
        return 2
    sh(f"ip netns exec ims ip -6 route replace default dev {ifname}")

    try:
        # 3. REGISTER #1 -> 401
        call_id = str(uuid.uuid4())
        from_tag = uuid.uuid4().hex[:8]
        sec_cli = f"ipsec-3gpp;alg=hmac-md5-96;ealg=null;spi-c={UE_SPI_C};spi-s={UE_SPI_S};port-c={UE_PORT_C};port-s={UE_PORT_S}"
        reg1 = (
            f"REGISTER sip:{domain} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP [{ue_ip}]:5060;branch=z9hG4bK-{uuid.uuid4().hex[:12]};rport\r\n"
            f"Max-Forwards: 70\r\n"
            f"From: <{impu}>;tag={from_tag}\r\n"
            f"To: <{impu}>\r\n"
            f"Call-ID: {call_id}\r\n"
            f"CSeq: 1 REGISTER\r\n"
            f"Contact: <sip:{imsi}@[{ue_ip}]:5060>;+g.3gpp.icsi-ref=\"urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel\";+sip.instance=\"{imei_urn}\"\r\n"
            f"Authorization: Digest username=\"{impi}\",realm=\"{domain}\",nonce=\"\",uri=\"sip:{domain}\",response=\"\"\r\n"
            f"Supported: path, sec-agree\r\n"
            f"Require: sec-agree\r\n"
            f"Proxy-Require: sec-agree\r\n"
            f"Security-Client: {sec_cli}\r\n"
            f"Expires: 600000\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        with open("/var/tmp/v_reg1.bin", "wb") as f:
            f.write(reg1.encode())
        rx1 = run_in_ims(f"""
import socket
s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s.settimeout(8.0)
s.bind(("{ue_ip}", 5060))
s.sendto(open("/var/tmp/v_reg1.bin", "rb").read(), ("{pcscf}", 5060))
print(s.recvfrom(4096)[0].decode("utf-8", "replace"))
s.close()
""")
        if "401 Unauthorized" not in rx1:
            print("REG1 failed:\n", rx1)
            return 3
        h1 = parse_headers(rx1)
        nonce_b64 = re.search(r'nonce="([^"]+)"', h1["www-authenticate"][0]).group(1)
        realm = re.search(r'realm="([^"]+)"', h1["www-authenticate"][0]).group(1)
        sec_srv_raw = h1["security-server"][0]
        sec_srv = parse_sec_server(sec_srv_raw)
        raw_nonce = base64.b64decode(nonce_b64)
        status, aka_data = sim_aka_auth(raw_nonce[:16], raw_nonce[16:32])
        if status != "ok":
            print("AKA failed:", status, aka_data.hex())
            return 4
        res_b, ck_b, ik_b = aka_data
        cnonce = uuid.uuid4().hex[:8]
        dig = digest_aka_response(impi, realm, nonce_b64, f"sip:{domain}", res_b, qop="auth", nc="00000001", cnonce=cnonce)
        setup_xfrm(ue_ip, pcscf, UE_SPI_C, UE_SPI_S, UE_PORT_C, UE_PORT_S,
                   sec_srv["spi-c"], sec_srv["spi-s"], sec_srv["port-c"], sec_srv["port-s"], ik_b.hex())

        # 4. Protected REGISTER #2 -> 200 OK
        reg2 = (
            f"REGISTER sip:{domain} SIP/2.0\r\n"
            f"Via: SIP/2.0/UDP [{ue_ip}]:{UE_PORT_S};branch=z9hG4bK-{uuid.uuid4().hex[:12]};rport\r\n"
            f"Max-Forwards: 70\r\n"
            f"From: <{impu}>;tag={from_tag}\r\n"
            f"To: <{impu}>\r\n"
            f"Call-ID: {call_id}\r\n"
            f"CSeq: 2 REGISTER\r\n"
            f"Contact: <sip:{imsi}@[{ue_ip}]:{UE_PORT_S}>;+g.3gpp.icsi-ref=\"urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel\";+sip.instance=\"{imei_urn}\"\r\n"
            f"Authorization: Digest username=\"{impi}\",realm=\"{realm}\",nonce=\"{nonce_b64}\",uri=\"sip:{domain}\",response=\"{dig}\",algorithm=AKAv1-MD5,cnonce=\"{cnonce}\",qop=auth,nc=00000001\r\n"
            f"Supported: path, sec-agree\r\n"
            f"Require: sec-agree\r\n"
            f"Proxy-Require: sec-agree\r\n"
            f"Security-Client: {sec_cli}\r\n"
            f"Security-Verify: {sec_srv_raw}\r\n"
            f"Expires: 600000\r\n"
            f"Content-Length: 0\r\n\r\n"
        )
        # Keep sockets open in netns worker for REGISTER #2 + INVITE + responses + CANCEL/BYE!
        sdp = build_sdp(ue_ip, 40000)
        inv_cid = str(uuid.uuid4())
        inv_tag = uuid.uuid4().hex[:8]
        inv_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]

        with open("/var/tmp/v_reg2.bin", "wb") as f:
            f.write(reg2.encode())
        with open("/var/tmp/v_sdp.bin", "wb") as f:
            f.write(sdp.encode())

        worker = f"""
import re, select, socket, time, uuid

UE_IP = "{ue_ip}"
PCSCF = "{pcscf}"
UE_PORT_C = {UE_PORT_C}
UE_PORT_S = {UE_PORT_S}
PC_PORT_S = {sec_srv['port-s']}
CALLEE = "{callee}"
DOMAIN = "{domain}"
IMSI = "{imsi}"
SEC_VERIFY = {sec_srv_raw!r}
HOLD_SEC = {hold_sec}
INV_CID = "{inv_cid}"
INV_TAG = "{inv_tag}"
INV_BRANCH = "{inv_branch}"

s_tx = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s_tx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s_tx.bind((UE_IP, UE_PORT_C))
s_rx = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s_rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s_rx.bind((UE_IP, UE_PORT_S))

def wait_rx(timeout):
    r, _, _ = select.select([s_rx, s_tx], [], [], timeout)
    out = []
    for sock in r:
        data, addr = sock.recvfrom(8192)
        out.append((addr, data.decode("utf-8", "replace")))
    return out

s_tx.sendto(open("/var/tmp/v_reg2.bin", "rb").read(), (PCSCF, PC_PORT_S))
reg_ok = None
for _ in range(5):
    for addr, msg in wait_rx(3.0):
        print("=== REG2 RX from", addr, "===")
        print(msg.strip())
        if msg.startswith("SIP/2.0 200 OK"):
            reg_ok = msg
            break
    if reg_ok:
        break

if not reg_ok:
    raise SystemExit("REG2 did not return 200 OK")

# Extract Service-Route and P-Associated-URI
unfolded = re.sub(r"\\r?\\n[ \\t]+", " ", reg_ok)
routes = re.findall(r"^Service-Route:\\s*(.+)$", unfolded, re.I | re.M)
p_assoc = re.findall(r"^P-Associated-URI:\\s*(<[^>]+>)", unfolded, re.I | re.M)
from_uri = p_assoc[0] if p_assoc else f"<sip:{{IMSI}}@{{DOMAIN}}>"
route_hdrs = "".join(f"Route: {{rt.strip()}}\\r\\n" for rt in routes)
sdp_bytes = open("/var/tmp/v_sdp.bin", "rb").read()
req_uri = f"tel:{{CALLEE}}"
inv = (
    f"INVITE {{req_uri}} SIP/2.0\\r\\n"
    f"Via: SIP/2.0/UDP [{{UE_IP}}]:{{UE_PORT_S}};branch={{INV_BRANCH}};rport\\r\\n"
    f"Max-Forwards: 70\\r\\n"
    f"{{route_hdrs}}"
    f"From: {{from_uri}};tag={{INV_TAG}}\\r\\n"
    f"To: <{{req_uri}}>\\r\\n"
    f"Call-ID: {{INV_CID}}\\r\\n"
    f"CSeq: 1 INVITE\\r\\n"
    f"Contact: <sip:{{IMSI}}@[{{UE_IP}}]:{{UE_PORT_S}}>;+g.3gpp.icsi-ref=\\"urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel\\"\\r\\n"
    f"P-Preferred-Identity: {{from_uri}}\\r\\n"
    f"P-Preferred-Service: urn:urn-7:3gpp-service.ims.icsi.mmtel\\r\\n"
    f"Accept-Contact: *;+g.3gpp.icsi-ref=\\"urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel\\"\\r\\n"
    f"P-Access-Network-Info: 3GPP-E-UTRAN-FDD\\r\\n"
    f"Supported: timer, sec-agree\\r\\n"
    f"Require: sec-agree\\r\\n"
    f"Proxy-Require: sec-agree\\r\\n"
    f"Security-Verify: {{SEC_VERIFY}}\\r\\n"
    f"Allow: INVITE, ACK, CANCEL, BYE, OPTIONS, UPDATE, PRACK, NOTIFY\\r\\n"
    f"Content-Type: application/sdp\\r\\n"
    f"Content-Length: {{len(sdp_bytes)}}\\r\\n\\r\\n"
).encode() + sdp_bytes

print(f"=== SENDING SIP INVITE {{req_uri}} -> [{{PCSCF}}]:{{PC_PORT_S}} ===")
s_tx.sendto(inv, (PCSCF, PC_PORT_S))

end = time.time() + HOLD_SEC
answered = False
to_hdr = f"<{{req_uri}}>"
cseq_bye = 2
while time.time() < end:
    for addr, msg in wait_rx(min(1.0, end - time.time())):
        first = msg.splitlines()[0] if msg else ""
        print(f"=== INV RX ({{time.strftime('%H:%M:%S')}}) from {{addr}}: {{first}} ===")
        print(msg.strip())
        u = re.sub(r"\\r?\\n[ \\t]+", " ", msg)
        tm = re.search(r"^To:\\s*(.+)$", u, re.I | re.M)
        if tm:
            to_hdr = tm.group(1).strip()
        if msg.startswith("SIP/2.0 200 OK"):
            answered = True
            ack = (
                f"ACK {{req_uri}} SIP/2.0\\r\\n"
                f"Via: SIP/2.0/UDP [{{UE_IP}}]:{{UE_PORT_S}};branch=z9hG4bK-{{uuid.uuid4().hex[:12]}};rport\\r\\n"
                f"Max-Forwards: 70\\r\\n"
                f"{{route_hdrs}}"
                f"From: {{from_uri}};tag={{INV_TAG}}\\r\\n"
                f"To: {{to_hdr}}\\r\\n"
                f"Call-ID: {{INV_CID}}\\r\\n"
                f"CSeq: 1 ACK\\r\\n"
                f"Content-Length: 0\\r\\n\\r\\n"
            ).encode()
            s_tx.sendto(ack, (PCSCF, PC_PORT_S))
            print(">>> SENT ACK")
        elif re.match(r"SIP/2\\.0 [456]\\d\\d", msg):
            ack = (
                f"ACK {{req_uri}} SIP/2.0\\r\\n"
                f"Via: SIP/2.0/UDP [{{UE_IP}}]:{{UE_PORT_S}};branch={{INV_BRANCH}};rport\\r\\n"
                f"Max-Forwards: 70\\r\\n"
                f"{{route_hdrs}}"
                f"From: {{from_uri}};tag={{INV_TAG}}\\r\\n"
                f"To: {{to_hdr}}\\r\\n"
                f"Call-ID: {{INV_CID}}\\r\\n"
                f"CSeq: 1 ACK\\r\\n"
                f"Content-Length: 0\\r\\n\\r\\n"
            ).encode()
            s_tx.sendto(ack, (PCSCF, PC_PORT_S))
            print(">>> SENT error ACK, stopping")
            end = time.time()
            break

if answered:
    bye = (
        f"BYE {{req_uri}} SIP/2.0\\r\\n"
        f"Via: SIP/2.0/UDP [{{UE_IP}}]:{{UE_PORT_S}};branch=z9hG4bK-{{uuid.uuid4().hex[:12]}};rport\\r\\n"
        f"Max-Forwards: 70\\r\\n"
        f"{{route_hdrs}}"
        f"From: {{from_uri}};tag={{INV_TAG}}\\r\\n"
        f"To: {{to_hdr}}\\r\\n"
        f"Call-ID: {{INV_CID}}\\r\\n"
        f"CSeq: {{cseq_bye}} BYE\\r\\n"
        f"Content-Length: 0\\r\\n\\r\\n"
    ).encode()
    s_tx.sendto(bye, (PCSCF, PC_PORT_S))
    print(">>> SENT BYE")
else:
    cancel = (
        f"CANCEL {{req_uri}} SIP/2.0\\r\\n"
        f"Via: SIP/2.0/UDP [{{UE_IP}}]:{{UE_PORT_S}};branch={{INV_BRANCH}};rport\\r\\n"
        f"Max-Forwards: 70\\r\\n"
        f"{{route_hdrs}}"
        f"From: {{from_uri}};tag={{INV_TAG}}\\r\\n"
        f"To: <{{req_uri}}>\\r\\n"
        f"Call-ID: {{INV_CID}}\\r\\n"
        f"CSeq: 1 CANCEL\\r\\n"
        f"Content-Length: 0\\r\\n\\r\\n"
    ).encode()
    s_tx.sendto(cancel, (PCSCF, PC_PORT_S))
    print(">>> SENT CANCEL")

for _ in range(2):
    for addr, msg in wait_rx(1.5):
        print("=== FINAL RX ===", msg.splitlines()[0] if msg else "")
s_tx.close()
s_rx.close()
"""
        print(run_in_ims(worker))
        return 0
    finally:
        sh("ip netns exec ims ip xfrm state flush; ip netns exec ims ip xfrm policy flush")
        at("AT+CGACT=0,2", 5000)
        at("AT+ERAT=6", 10000)


if __name__ == "__main__":
    raise SystemExit(main())
