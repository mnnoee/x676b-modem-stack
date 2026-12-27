#!/usr/bin/env python3
"""Native VoLTE/IMS SIP REGISTER with 3GPP AKA (USIM/ISIM via AT+CCHO/AT+CGLA)
and Linux IPsec (ip xfrm) SA setup — zero Android blobs.

Verified flow against MTS Russia (250/01):
  1. Switch to LTE (AT+ERAT=3), activate cid=2 APN "ims" with P-CSCF_discovery=1.
  2. Bring up ccmni* in netns `ims`, wait for SLAAC global IPv6, read P-CSCF.
  3. Send initial REGISTER (UDP 5060) with Security-Client (ipsec-3gpp).
  4. Parse 401 Unauthorized (AKAv1-MD5 nonce, Security-Server SPIs/ports).
  5. Run 3G/ISIM AKA AUTHENTICATE via AT+CCHO/AT+CGLA -> RES, CK, IK.
  6. Compute RFC 3310 AKAv1-MD5 digest response (password = raw RES bytes).
  7. Install 4 IPsec ESP transport-mode SAs + policies via `ip xfrm` (hmac-md5-96, ealg=null).
  8. Send protected REGISTER from port-c (5061) to server port-s -> expect 200 OK!
"""
import base64
import hashlib
import re
import socket
import subprocess
import sys
import time
import uuid

USIM_AID = "A0000000871002FF86FF0789FFFFFFFF"
ISIM_AID = "A0000000871004FF86FF0789FFFFFFFF"

UE_SPI_C = 10001
UE_SPI_S = 10002
UE_PORT_C = 5061
UE_PORT_S = 5062
IMEI_URN = "<urn:gsma:imei:00000000-000000-0>"


def get_imei_urn():
    out = at("AT+CGSN", 5000)
    m = re.search(r"(\d{15})", out)
    if not m:
        return IMEI_URN
    s = m.group(1)
    return f"<urn:gsma:imei:{s[:8]}-{s[8:14]}-0>"


def at(cmd, t=10000, l=0):
    args = ["md1d", "at", "-t", str(t)]
    if l:
        args += ["-l", str(l)]
    args.append(cmd)
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout or ""


def sh(cmd):
    return subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout or ""


def dec_v6_dotted(s):
    return socket.inet_ntop(socket.AF_INET6, bytes(int(x) for x in s.split(".")))


def dec_v6_hex_bytes(s):
    return socket.inet_ntop(socket.AF_INET6, bytes(int(x, 16) for x in s.split(":")))


def cgla(ch, apdu):
    out = at(f'AT+CGLA={ch},{len(apdu)},"{apdu}"', 8000)
    m = re.search(r'\+CGLA:\s*\d+,\s*"([0-9A-Fa-f]+)"', out)
    if not m:
        raise RuntimeError(f"CGLA failed: {out.strip()}")
    return m.group(1).upper()


def sim_aka_auth(rand_b, autn_b):
    """Run 3G AKA AUTHENTICATE on ISIM (fallback to USIM). Returns (res, ck, ik) or ('sync', auts)."""
    cmd_data = bytes([len(rand_b)]) + rand_b + bytes([len(autn_b)]) + autn_b
    apdu = f"00880081{len(cmd_data):02X}{cmd_data.hex().upper()}00"
    last_err = None
    for aid_name, aid in [("ISIM", ISIM_AID), ("USIM", USIM_AID)]:
        open_out = at(f'AT+CCHO="{aid}"', 6000)
        m = re.search(r"^(\d+)\s*$", open_out, re.M)
        if not m:
            last_err = f"CCHO {aid_name} failed: {open_out.strip()}"
            continue
        ch = int(m.group(1))
        try:
            resp = cgla(ch, apdu)
            sw = resp[-4:]
            # 61 XX -> GET RESPONSE
            if sw.startswith("61"):
                le = sw[2:]
                resp = cgla(ch, f"00C00000{le}")
                sw = resp[-4:]
            data_hex = resp[:-4]
            print(f"AKA ({aid_name}): sw={sw} len={len(data_hex)//2}")
            if sw != "9000" or not data_hex:
                last_err = f"{aid_name} sw={sw} resp={resp}"
                continue
            b = bytes.fromhex(data_hex)
            if b[0] == 0xDB:
                # 0xDB <res_len> <RES> <ck_len> <CK> <ik_len> <IK> ...
                i = 1
                res_len = b[i]; i += 1
                res = b[i:i + res_len]; i += res_len
                ck_len = b[i]; i += 1
                ck = b[i:i + ck_len]; i += ck_len
                ik_len = b[i]; i += 1
                ik = b[i:i + ik_len]; i += ik_len
                return ("ok", (res, ck, ik))
            if b[0] == 0xDC:
                auts_len = b[1]
                auts = b[2:2 + auts_len]
                return ("sync", auts)
            last_err = f"{aid_name} unexpected tag 0x{b[0]:02x}: {data_hex}"
        finally:
            at(f"AT+CCHC={ch}", 4000)
    raise RuntimeError(last_err or "AKA failed")


def md5hex(b):
    return hashlib.md5(b).hexdigest()


def digest_aka_response(username, realm, nonce, uri, res_bytes, qop="auth", nc="00000001", cnonce="0a4f113b"):
    # RFC 3310: HA1 = MD5(username ":" realm ":" RES_raw_bytes)
    ha1 = md5hex(f"{username}:{realm}:".encode() + res_bytes)
    ha2 = md5hex(f"REGISTER:{uri}".encode())
    if qop:
        resp = md5hex(f"{ha1}:{nonce}:{nc}:{cnonce}:{qop}:{ha2}".encode())
    else:
        resp = md5hex(f"{ha1}:{nonce}:{ha2}".encode())
    return resp


def setup_xfrm(ue_ip, pcscf_ip, ue_spi_c, ue_spi_s, ue_port_c, ue_port_s,
               pc_spi_c, pc_spi_s, pc_port_c, pc_port_s, ik_hex):
    """Install 4 ESP transport-mode SAs + 4 policies in netns ims (hmac-md5-96, ealg=null)."""
    cmds = [
        "ip netns exec ims ip xfrm state flush",
        "ip netns exec ims ip xfrm policy flush",
        # 1) UE port-c -> P-CSCF port-s (spi = pc_spi_s)
        f"ip netns exec ims ip xfrm state add src {ue_ip} dst {pcscf_ip} proto esp spi {pc_spi_s} mode transport auth-trunc hmac\\(md5\\) 0x{ik_hex} 96 enc cipher_null \"\" sel src {ue_ip} dst {pcscf_ip} sport {ue_port_c} dport {pc_port_s}",
        # 2) UE port-s -> P-CSCF port-c (spi = pc_spi_c)
        f"ip netns exec ims ip xfrm state add src {ue_ip} dst {pcscf_ip} proto esp spi {pc_spi_c} mode transport auth-trunc hmac\\(md5\\) 0x{ik_hex} 96 enc cipher_null \"\" sel src {ue_ip} dst {pcscf_ip} sport {ue_port_s} dport {pc_port_c}",
        # 3) P-CSCF port-c -> UE port-s (spi = ue_spi_s)
        f"ip netns exec ims ip xfrm state add src {pcscf_ip} dst {ue_ip} proto esp spi {ue_spi_s} mode transport auth-trunc hmac\\(md5\\) 0x{ik_hex} 96 enc cipher_null \"\" sel src {pcscf_ip} dst {ue_ip} sport {pc_port_c} dport {ue_port_s}",
        # 4) P-CSCF port-s -> UE port-c (spi = ue_spi_c)
        f"ip netns exec ims ip xfrm state add src {pcscf_ip} dst {ue_ip} proto esp spi {ue_spi_c} mode transport auth-trunc hmac\\(md5\\) 0x{ik_hex} 96 enc cipher_null \"\" sel src {pcscf_ip} dst {ue_ip} sport {pc_port_s} dport {ue_port_c}",
        # Policies (out / in)
        f"ip netns exec ims ip xfrm policy add src {ue_ip} dst {pcscf_ip} sport {ue_port_c} dport {pc_port_s} dir out tmpl src {ue_ip} dst {pcscf_ip} proto esp spi {pc_spi_s} mode transport",
        f"ip netns exec ims ip xfrm policy add src {ue_ip} dst {pcscf_ip} sport {ue_port_s} dport {pc_port_c} dir out tmpl src {ue_ip} dst {pcscf_ip} proto esp spi {pc_spi_c} mode transport",
        f"ip netns exec ims ip xfrm policy add src {pcscf_ip} dst {ue_ip} sport {pc_port_c} dport {ue_port_s} dir in tmpl src {pcscf_ip} dst {ue_ip} proto esp spi {ue_spi_s} mode transport",
        f"ip netns exec ims ip xfrm policy add src {pcscf_ip} dst {ue_ip} sport {pc_port_s} dport {ue_port_c} dir in tmpl src {pcscf_ip} dst {ue_ip} proto esp spi {ue_spi_c} mode transport",
    ]
    for c in cmds:
        out = sh(c)
        if out.strip():
            print("XFRM:", c, "=>", out.strip())


def sip_exchange_split(src_ip, send_port, recv_port, dst_ip, dst_port, pkt_bytes, timeout=10.0):
    with open("/var/tmp/sip_tx_cur.bin", "wb") as f:
        f.write(pkt_bytes)
    sender = f"""
import select, socket
s_tx = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s_tx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s_tx.bind(("{src_ip}", {send_port}))
s_rx = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s_rx.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s_rx.bind(("{src_ip}", {recv_port}))
pkt = open("/var/tmp/sip_tx_cur.bin", "rb").read()
s_tx.sendto(pkt, ("{dst_ip}", {dst_port}))
r, _, _ = select.select([s_rx, s_tx], [], [], {timeout})
if not r:
    print("NO_REPLY: timed out")
else:
    for sock in r:
        data, addr = sock.recvfrom(4096)
        tag = "RX_PORT_S" if sock is s_rx else "RX_PORT_C"
        print(f"{{tag}} from {{addr}} ({{len(data)}} bytes):")
        print(data.decode("utf-8", "replace"))
s_tx.close()
s_rx.close()
"""
    with open("/var/tmp/sip_send_cur.py", "w") as f:
        f.write(sender)
    return sh("ip netns exec ims python3 /var/tmp/sip_send_cur.py")


def sip_exchange(src_ip, src_port, dst_ip, dst_port, pkt_bytes, timeout=8.0):
    with open("/var/tmp/sip_tx_cur.bin", "wb") as f:
        f.write(pkt_bytes)
    sender = f"""
import socket
s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s.settimeout({timeout})
s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("{src_ip}", {src_port}))
pkt = open("/var/tmp/sip_tx_cur.bin", "rb").read()
s.sendto(pkt, ("{dst_ip}", {dst_port}))
try:
    data, addr = s.recvfrom(4096)
    print(data.decode("utf-8", "replace"))
except Exception as e:
    print("NO_REPLY:", e)
finally:
    s.close()
"""
    with open("/var/tmp/sip_send_cur.py", "w") as f:
        f.write(sender)
    return sh("ip netns exec ims python3 /var/tmp/sip_send_cur.py")


def parse_sec_server(hdr):
    d = {}
    for k in ("spi-c", "spi-s", "port-c", "port-s"):
        m = re.search(rf"{k}=(\d+)", hdr)
        if m:
            d[k] = int(m.group(1))
    m = re.search(r"alg=([^;\s]+)", hdr)
    d["alg"] = m.group(1) if m else "hmac-md5-96"
    m = re.search(r"ealg=([^;\s]+)", hdr)
    d["ealg"] = m.group(1) if m else "null"
    m = re.search(r"q=([^;\s]+)", hdr)
    d["q"] = m.group(1) if m else "0.1"
    return d


def main():
    keep = "--keep" in sys.argv
    imsi_out = at("AT+CIMI", 5000)
    imsi = re.search(r"(\d{14,15})", imsi_out).group(1)
    imei_urn = get_imei_urn()
    domain = f"ims.mnc0{imsi[3:5]}.mcc{imsi[:3]}.3gppnetwork.org"
    impi = f"{imsi}@{domain}"
    impu = f"sip:{impi}"
    print(f"IMSI={imsi} IMPI={impi}")

    # 1. LTE + IMS PDN
    at("AT+EIMS=1", 5000)
    at("AT+ERAT=3", 10000)
    for _ in range(15):
        if ",7" in at("AT+COPS?", 5000) and "CGATT: 1" in at("AT+CGATT?", 5000):
            break
        time.sleep(1)
    print("RAT:", at("AT+COPS?", 5000).strip().replace("\n", " | "))
    at("AT+CGACT=0,2", 8000)
    at('AT+CGDCONT=2,"IPV4V6","ims","",0,0,0,0,1,0', 5000)
    em = None
    for attempt in range(4):
        time.sleep(2)
        act = at("AT+CGACT=1,2", 15000, 1500)
        em = re.search(r"\+EIF:\s*(\d+),\s*ifup,\s*\d+,\s*([^,\r\n]+)", act)
        if em:
            break
        print(f"CGACT attempt {attempt+1} failed: {act.strip().replace(chr(10), ' | ')}")
    if not em:
        print("FATAL: no +EIF ifup")
        at("AT+ERAT=6", 10000)
        return 1

    eif_id = int(em.group(1))
    ifname = f"ccmni{eif_id % 100}"
    raw_eif = em.group(2).strip()
    at(f'AT+EIF={eif_id},"ifst","up",3', 5000)
    rdp = at("AT+CGCONTRDP=2", 5000)
    pm = re.findall(r'"(\d+(?:\.\d+){15})"', rdp)
    pcscf = dec_v6_dotted(pm[-1])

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

    # 3. Initial REGISTER -> 401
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
    rx1 = sip_exchange(ue_ip, 5060, pcscf, 5060, reg1.encode())
    print("=== RX #1 ===")
    print(rx1.strip())
    if "401 Unauthorized" not in rx1:
        print("Expected 401")
        if not keep:
            at("AT+CGACT=0,2", 5000)
            at("AT+ERAT=6", 10000)
        return 3

    # Unfold SIP headers
    rx1_u = re.sub(r"\r?\n[ \t]+", " ", rx1)
    nm = re.search(r'nonce="([^"]+)"', rx1_u)
    rm = re.search(r'realm="([^"]+)"', rx1_u)
    sm = re.search(r"Security-Server:\s*([^\r\n]+)", rx1_u, re.I)
    if not (nm and rm and sm):
        print("Missing nonce/realm/Security-Server")
        return 4

    nonce_b64 = nm.group(1)
    realm = rm.group(1)
    sec_srv_raw = sm.group(1).strip()
    sec_srv = parse_sec_server(sec_srv_raw)
    print("Security-Server parsed:", sec_srv)

    raw_nonce = base64.b64decode(nonce_b64)
    rand_b, autn_b = raw_nonce[:16], raw_nonce[16:32]
    print(f"AKA RAND={rand_b.hex()} AUTN={autn_b.hex()}")

    # 4. SIM AKA
    status, aka_data = sim_aka_auth(rand_b, autn_b)
    if status != "ok":
        print(f"AKA returned {status}: {aka_data.hex()}")
        if not keep:
            at("AT+CGACT=0,2", 5000)
            at("AT+ERAT=6", 10000)
        return 5
    res_b, ck_b, ik_b = aka_data
    print(f"AKA OK: RES({len(res_b)})={res_b.hex()} IK({len(ik_b)})={ik_b.hex()} CK({len(ck_b)})={ck_b.hex()}")

    # 5. Digest response + IPsec xfrm
    cnonce = uuid.uuid4().hex[:8]
    nc = "00000001"
    uri = f"sip:{domain}"
    dig = digest_aka_response(impi, realm, nonce_b64, uri, res_b, qop="auth", nc=nc, cnonce=cnonce)
    setup_xfrm(
        ue_ip, pcscf,
        UE_SPI_C, UE_SPI_S, UE_PORT_C, UE_PORT_S,
        sec_srv["spi-c"], sec_srv["spi-s"], sec_srv["port-c"], sec_srv["port-s"],
        ik_b.hex(),
    )

    # 6. Protected REGISTER #2 (port-c -> port-s)
    reg2 = (
        f"REGISTER {uri} SIP/2.0\r\n"
        f"Via: SIP/2.0/UDP [{ue_ip}]:{UE_PORT_S};branch=z9hG4bK-{uuid.uuid4().hex[:12]};rport\r\n"
        f"Max-Forwards: 70\r\n"
        f"From: <{impu}>;tag={from_tag}\r\n"
        f"To: <{impu}>\r\n"
        f"Call-ID: {call_id}\r\n"
        f"CSeq: 2 REGISTER\r\n"
        f"Contact: <sip:{imsi}@[{ue_ip}]:{UE_PORT_S}>;+g.3gpp.icsi-ref=\"urn%3Aurn-7%3A3gpp-service.ims.icsi.mmtel\";+sip.instance=\"{imei_urn}\"\r\n"
        f"Authorization: Digest username=\"{impi}\",realm=\"{realm}\",nonce=\"{nonce_b64}\",uri=\"{uri}\",response=\"{dig}\",algorithm=AKAv1-MD5,cnonce=\"{cnonce}\",qop=auth,nc={nc}\r\n"
        f"Supported: path, sec-agree\r\n"
        f"Require: sec-agree\r\n"
        f"Proxy-Require: sec-agree\r\n"
        f"Security-Client: {sec_cli}\r\n"
        f"Security-Verify: {sec_srv_raw}\r\n"
        f"Expires: 600000\r\n"
        f"Content-Length: 0\r\n\r\n"
    )
    print(f"=== SENDING PROTECTED REGISTER #2 [{ue_ip}]:{UE_PORT_C} -> [{pcscf}]:{sec_srv['port-s']} (listen {UE_PORT_S}+{UE_PORT_C}) ===")
    rx2 = sip_exchange_split(ue_ip, UE_PORT_C, UE_PORT_S, pcscf, sec_srv["port-s"], reg2.encode(), timeout=10.0)
    print("=== RX #2 ===")
    print(rx2.strip())
    if "NO_REPLY" in rx2 or "401" in rx2:
        print("=== XFRM STATS ===")
        print(sh("ip netns exec ims ip -s xfrm state"))

    if not keep:
        sh("ip netns exec ims ip xfrm state flush; ip netns exec ims ip xfrm policy flush")
        at("AT+CGACT=0,2", 5000)
        at("AT+ERAT=6", 10000)
    return 0 if "200 OK" in rx2 else 6


if __name__ == "__main__":
    raise SystemExit(main())
