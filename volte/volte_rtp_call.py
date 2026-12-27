#!/usr/bin/env python3
"""Native VoLTE/IMS voice call with real RTP/AMR media via ctypes
(libopencore-amrnb enc+dec, libopencore-amrwb dec) and ALSA (aplay/arecord).

Zero Android blobs, zero extra packages required!
Usage: volte_rtp_call.py <number_e164> [call_seconds]
"""
import base64
import ctypes
import re
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import uuid

from volte_register import (
    UE_PORT_C, UE_PORT_S, UE_SPI_C, UE_SPI_S,
    at, dec_v6_dotted, dec_v6_hex_bytes, digest_aka_response,
    get_imei_urn, parse_sec_server, setup_xfrm, sh, sim_aka_auth,
)

# RFC 4867 speech frame byte lengths (excluding ToC byte)
AMR_NB_BYTES = [12, 13, 15, 17, 19, 20, 26, 31, 5, 0, 0, 0, 0, 0, 0, 0]
AMR_WB_BYTES = [17, 23, 32, 36, 40, 46, 50, 58, 60, 5, 0, 0, 0, 0, 0, 0]


def parse_headers(msg):
    unfolded = re.sub(r"\r?\n[ \t]+", " ", msg)
    hdrs = {}
    for ln in unfolded.splitlines():
        if ":" in ln:
            k, v = ln.split(":", 1)
            hdrs.setdefault(k.strip().lower(), []).append(v.strip())
    return hdrs


def build_sdp(ue_ip, rtp_port=40000):
    # Prefer AMR-WB/16000 (octet-align=1, then bw-eff) using libvo-amrwbenc +
    # libopencore-amrwb for full-duplex HD Voice; keep AMR-NB (102) as fallback.
    lines = [
        "v=0",
        f"o=- {int(time.time())} {int(time.time())} IN IP6 {ue_ip}",
        "s=x676b-volte",
        f"c=IN IP6 {ue_ip}",
        "t=0 0",
        f"m=audio {rtp_port} RTP/AVP 104 105 102",
        "b=AS:41",
        "a=rtpmap:104 AMR-WB/16000",
        "a=fmtp:104 octet-align=1; mode-change-capability=2; max-red=0",
        "a=rtpmap:105 AMR-WB/16000",
        "a=fmtp:105 octet-align=0; mode-change-capability=2; max-red=0",
        "a=rtpmap:102 AMR/8000",
        "a=fmtp:102 octet-align=1; mode-change-capability=2; max-red=0",
        "a=ptime:20",
        "a=maxptime:80",
        "a=sendrecv",
    ]
    return "\r\n".join(lines) + "\r\n"


def parse_remote_sdp(msg):
    parts = re.split(r"\r?\n\r?\n", msg, maxsplit=1)
    if len(parts) < 2:
        return None
    sdp = parts[1]
    cm = re.search(r"^c=IN IP6\s+(\S+)", sdp, re.M)
    mm = re.search(r"^m=audio\s+(\d+)\s+RTP/AVP\s+(\d+)", sdp, re.M)
    if not (cm and mm):
        return None
    pt = int(mm.group(2))
    rm = re.search(rf"^a=rtpmap:{pt}\s+([^/\s]+)/(\d+)", sdp, re.M)
    codec = rm.group(1).upper() if rm else "AMR-WB"
    rate = int(rm.group(2)) if rm else 16000
    fm = re.search(rf"^a=fmtp:{pt}\s+([^\r\n]+)", sdp, re.M)
    oa = 1 if (fm and "octet-align=1" in fm.group(1)) else 0
    return {
        "ip": cm.group(1).strip(),
        "port": int(mm.group(1)),
        "pt": pt,
        "codec": codec,
        "rate": rate,
        "octet_align": oa,
    }


def setup_alsa_for_volte(enable=True):
    # Pure AP <-> ADDA/codec routing (no PCM_2 modem hostless needed for VoLTE!)
    if enable:
        cmds = [
            "amixer -c0 cset name='ADDA_DL_CH1 PCM_2_CAP_CH1' off",
            "amixer -c0 cset name='ADDA_DL_CH2 PCM_2_CAP_CH1' off",
            "amixer -c0 cset name='PCM_2_PB_CH1 ADDA_UL_CH1' off",
            "amixer -c0 cset name='PCM_2_PB_CH2 ADDA_UL_CH2' off",
            "amixer -c0 cset name='Sidetone Filter Switch' off",
            "amixer -c0 cset name='Sidetone_Gain' 0",
            "amixer -c0 cset name='Ext_Speaker_Amp Switch' off",
            "amixer -c0 cset name='Lineout Volume' 0,0",
            "amixer -c0 cset name='LOL Mux' 'Open'",
            "amixer -c0 cset name='Headphone Volume' 0,0",
            "amixer -c0 cset name='ADDA_DL_CH1 DL1_CH1' on",
            "amixer -c0 cset name='ADDA_DL_CH2 DL1_CH2' on",
            "amixer -c0 cset name='ADDA_DL_GAIN' 32768",
            "amixer -c0 cset name='RCV Mux' 'Voice Playback'",
            "amixer -c0 cset name='Handset Volume' 4",
            "amixer -c0 cset name='UL1_CH1 ADDA_UL_CH1' on",
            "amixer -c0 cset name='UL1_CH2 ADDA_UL_CH2' on",
            "amixer -c0 cset name='ADC L Mux' 'Left Preamplifier'",
            "amixer -c0 cset name='ADC R Mux' 'Right Preamplifier'",
            "amixer -c0 cset name='PGA L Mux' 'AIN0'",
            "amixer -c0 cset name='PGA R Mux' 'AIN0'",
            "amixer -c0 cset name='PGA Volume' 2,2",
        ]
    else:
        cmds = [
            "amixer -c0 cset name='ADDA_DL_CH1 DL1_CH1' off",
            "amixer -c0 cset name='ADDA_DL_CH2 DL1_CH2' off",
            "amixer -c0 cset name='UL1_CH1 ADDA_UL_CH1' off",
            "amixer -c0 cset name='UL1_CH2 ADDA_UL_CH2' off",
            "amixer -c0 cset name='Handset Volume' 0",
        ]
    for c in cmds:
        sh(c + " >/dev/null 2>&1")


def rtp_bridge_script(ue_ip, local_port, rem_ip, rem_port, pt, codec, rate, oa, duration):
    return f"""
import ctypes, select, socket, struct, subprocess, threading, time

AMR_NB_BYTES = [12, 13, 15, 17, 19, 20, 26, 31, 5, 0, 0, 0, 0, 0, 0, 0]
AMR_WB_BYTES = [17, 23, 32, 36, 40, 46, 50, 58, 60, 5, 0, 0, 0, 0, 0, 0]

def unpack_bwe_first_frame(payload, is_wb):
    # Bandwidth-efficient RFC 4867 single frame: 4-bit CMR | 1-bit F | 4-bit FT | 1-bit Q | data...
    if len(payload) < 2:
        return None
    bits = int.from_bytes(payload, "big")
    nbits = len(payload) * 8
    # skip CMR (4 bits), F (1 bit)
    ft = (bits >> (nbits - 9)) & 0x0F
    q = (bits >> (nbits - 10)) & 0x01
    sizes = AMR_WB_BYTES if is_wb else AMR_NB_BYTES
    fbytes = sizes[ft]
    if fbytes == 0:
        return None
    hdr = bytes([(ft << 3) | (q << 2)])
    # Extract fbytes*8 bits starting at bit offset 10
    rem = nbits - 10
    if rem < fbytes * 8:
        return None
    data_int = (bits >> (rem - fbytes * 8)) & ((1 << (fbytes * 8)) - 1)
    return hdr + data_int.to_bytes(fbytes, "big")

def pack_bwe_single(frame, cmr=15):
    # frame = [ToC byte (F=0|FT|Q|00)] + speech bytes
    toc = frame[0]
    ft = (toc >> 3) & 0x0F
    q = (toc >> 2) & 0x01
    body = frame[1:]
    val = ((cmr & 0x0F) << 6) | (0 << 5) | (ft << 1) | q
    total_bits = 10 + len(body) * 8
    pad = (8 - (total_bits % 8)) % 8
    val = (val << (len(body) * 8)) | int.from_bytes(body, "big")
    val <<= pad
    return val.to_bytes((total_bits + pad) // 8, "big")

def unpack_oa_first_frame(payload, is_wb):
    # Octet-aligned RFC 4867: byte0=CMR(4)|0000, byte1=ToC(F|FT|Q|00), bytes[2:]=frame
    if len(payload) < 2:
        return None
    toc = payload[1]
    ft = (toc >> 3) & 0x0F
    sizes = AMR_WB_BYTES if is_wb else AMR_NB_BYTES
    fbytes = sizes[ft]
    if fbytes == 0 or len(payload) < 2 + fbytes:
        return None
    return bytes([toc & 0x7C]) + payload[2:2 + fbytes]

is_wb = ("WB" in {codec!r})
sr = {rate}
oa = {oa}
pt = {pt}
dur = {duration}

sock = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind(("{ue_ip}", {local_port}))
sock.settimeout(0.2)
dst = ("{rem_ip}", {rem_port})

aplay = subprocess.Popen(
    ["aplay", "-D", "hw:0,0", "-f", "S16_LE", "-r", str(sr), "-c", "1", "--buffer-time=80000"],
    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
)

nb_lib = ctypes.CDLL("libopencore-amrnb.so.0")
nb_lib.Decoder_Interface_init.restype = ctypes.c_void_p
nb_lib.Decoder_Interface_Decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_short), ctypes.c_int]
nb_lib.Encoder_Interface_init.argtypes = [ctypes.c_int]
nb_lib.Encoder_Interface_init.restype = ctypes.c_void_p
nb_lib.Encoder_Interface_Encode.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
nb_lib.Encoder_Interface_Encode.restype = ctypes.c_int
nb_dec = nb_lib.Decoder_Interface_init() if not is_wb else None
nb_enc = nb_lib.Encoder_Interface_init(0) if not is_wb else None
wb_lib = ctypes.CDLL("libopencore-amrwb.so.0") if is_wb else None
wb_enc_lib = ctypes.CDLL("/usr/local/lib/libvo-amrwbenc.so.0") if is_wb else None
if wb_lib:
    wb_lib.D_IF_init.restype = ctypes.c_void_p
    wb_lib.D_IF_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_short), ctypes.c_int]
if wb_enc_lib:
    wb_enc_lib.E_IF_init.restype = ctypes.c_void_p
    wb_enc_lib.E_IF_encode.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
    wb_enc_lib.E_IF_encode.restype = ctypes.c_int
wb_dec = wb_lib.D_IF_init() if is_wb else None
wb_enc = wb_enc_lib.E_IF_init() if is_wb else None

rx_cnt = 0
tx_cnt = 0
rx_ok = 0
stop = False

def rx_loop():
    global rx_cnt, rx_ok
    pcm_out = (ctypes.c_short * (320 if is_wb else 160))()
    while not stop:
        try:
            pkt, _ = sock.recvfrom(2048)
        except socket.timeout:
            continue
        except OSError:
            break
        if len(pkt) < 13:
            continue
        rx_cnt += 1
        cc = pkt[0] & 0x0F
        hdr_len = 12 + cc * 4
        if len(pkt) <= hdr_len:
            continue
        payload = pkt[hdr_len:]
        frame = unpack_oa_first_frame(payload, is_wb) if oa else unpack_bwe_first_frame(payload, is_wb)
        if not frame:
            continue
        if is_wb:
            wb_lib.D_IF_decode(wb_dec, frame, pcm_out, 0)
        else:
            nb_lib.Decoder_Interface_Decode(nb_dec, frame, pcm_out, 0)
        rx_ok += 1
        try:
            aplay.stdin.write(bytes(pcm_out))
            aplay.stdin.flush()
        except Exception:
            break

t_rx = threading.Thread(target=rx_loop, daemon=True)
t_rx.start()

arec = subprocess.Popen(
    ["arecord", "-D", "hw:0,9", "-f", "S16_LE", "-r", str(sr), "-c", "1"],
    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
)
seq = 1
ts = 0
ssrc = 0x12345678
outbuf = ctypes.create_string_buffer(128)
frame_bytes = 640 if is_wb else 320
ts_step = 320 if is_wb else 160
end = time.time() + dur
while time.time() < end:
    raw = arec.stdout.read(frame_bytes)
    if len(raw) < frame_bytes:
        break
    if is_wb:
        # mode 8 = 23.85 kbps (HD Voice), dtx=0
        n = wb_enc_lib.E_IF_encode(wb_enc, 8, raw, outbuf, 0)
        cmr = 8
    else:
        # mode 7 = MR122 (12.2 kbps)
        n = nb_lib.Encoder_Interface_Encode(nb_enc, 7, raw, outbuf, 0)
        cmr = 7
    if n > 1:
        fr = outbuf.raw[:n]
        pl = (bytes([(cmr << 4) & 0xF0]) + fr) if oa else pack_bwe_single(fr, cmr=cmr)
        hdr = struct.pack("!BBHII", 0x80, pt & 0x7F, seq & 0xFFFF, ts & 0xFFFFFFFF, ssrc)
        sock.sendto(hdr + pl, dst)
        tx_cnt += 1
        seq += 1
        ts += ts_step

stop = True
t_rx.join(timeout=1.0)
if arec:
    arec.terminate()
aplay.terminate()
sock.close()
print(f"RTP_STATS codec={{'AMR-WB' if is_wb else 'AMR-NB'}} oa={{oa}} rx={{rx_cnt}} rx_decoded={{rx_ok}} tx={{tx_cnt}}")
"""


def run_in_ims(py_code, path="/var/tmp/volte_ims_rtp_worker.py"):
    with open(path, "w") as f:
        f.write(py_code)
    return sh(f"ip netns exec ims python3 {path}")


def main():
    if len(sys.argv) < 2:
        print(f"usage: {sys.argv[0]} <number_e164> [call_seconds]", file=sys.stderr)
        return 2
    callee = sys.argv[1]
    call_sec = int(sys.argv[2]) if len(sys.argv) > 2 else 20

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
        # 2. REGISTER #1 -> 401 -> AKA -> xfrm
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
        with open("/var/tmp/vr_reg1.bin", "wb") as f:
            f.write(reg1.encode())
        rx1 = run_in_ims(f"""
import socket
s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s.settimeout(8.0)
s.bind(("{ue_ip}", 5060))
s.sendto(open("/var/tmp/vr_reg1.bin", "rb").read(), ("{pcscf}", 5060))
print(s.recvfrom(4096)[0].decode("utf-8", "replace"))
s.close()
""")
        h1 = parse_headers(rx1)
        nonce_b64 = re.search(r'nonce="([^"]+)"', h1["www-authenticate"][0]).group(1)
        realm = re.search(r'realm="([^"]+)"', h1["www-authenticate"][0]).group(1)
        sec_srv_raw = h1["security-server"][0]
        sec_srv = parse_sec_server(sec_srv_raw)
        raw_nonce = base64.b64decode(nonce_b64)
        status, aka_data = sim_aka_auth(raw_nonce[:16], raw_nonce[16:32])
        res_b, ck_b, ik_b = aka_data
        cnonce = uuid.uuid4().hex[:8]
        dig = digest_aka_response(impi, realm, nonce_b64, f"sip:{domain}", res_b, qop="auth", nc="00000001", cnonce=cnonce)
        setup_xfrm(ue_ip, pcscf, UE_SPI_C, UE_SPI_S, UE_PORT_C, UE_PORT_S,
                   sec_srv["spi-c"], sec_srv["spi-s"], sec_srv["port-c"], sec_srv["port-s"], ik_b.hex())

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
        sdp = build_sdp(ue_ip, 40000)
        with open("/var/tmp/vr_reg2.bin", "wb") as f:
            f.write(reg2.encode())
        with open("/var/tmp/vr_sdp.bin", "wb") as f:
            f.write(sdp.encode())

        # Setup ALSA before INVITE answers
        setup_alsa_for_volte(True)

        # SIP + RTP orchestration inside netns ims
        inv_cid = str(uuid.uuid4())
        inv_tag = uuid.uuid4().hex[:8]
        inv_branch = "z9hG4bK-" + uuid.uuid4().hex[:12]
        sig_code = f"""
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
    return [sock.recvfrom(8192)[1].decode("utf-8", "replace") for sock in r] if False else [
        sock.recvfrom(8192)[0].decode("utf-8", "replace") for sock in r
    ]

s_tx.sendto(open("/var/tmp/vr_reg2.bin", "rb").read(), (PCSCF, PC_PORT_S))
reg_ok = None
for _ in range(5):
    for msg in wait_rx(3.0):
        if msg.startswith("SIP/2.0 200 OK"):
            reg_ok = msg
            break
    if reg_ok:
        break
if not reg_ok:
    raise SystemExit("REG2 failed")
print("REG2_200_OK")

unfolded = re.sub(r"\\r?\\n[ \\t]+", " ", reg_ok)
routes = re.findall(r"^Service-Route:\\s*(.+)$", unfolded, re.I | re.M)
p_assoc = re.findall(r"^P-Associated-URI:\\s*(<[^>]+>)", unfolded, re.I | re.M)
from_uri = p_assoc[0] if p_assoc else f"<sip:{{IMSI}}@{{DOMAIN}}>"
route_hdrs = "".join(f"Route: {{rt.strip()}}\\r\\n" for rt in routes)
sdp_bytes = open("/var/tmp/vr_sdp.bin", "rb").read()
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
s_tx.sendto(inv, (PCSCF, PC_PORT_S))
print("INVITE_SENT", req_uri)

end = time.time() + 30
to_hdr = f"<{{req_uri}}>"
ans_msg = None
while time.time() < end:
    for msg in wait_rx(1.0):
        first = msg.splitlines()[0] if msg else ""
        print("RX:", first)
        u = re.sub(r"\\r?\\n[ \\t]+", " ", msg)
        tm = re.search(r"^To:\\s*(.+)$", u, re.I | re.M)
        if tm:
            to_hdr = tm.group(1).strip()
        if msg.startswith("SIP/2.0 200 OK"):
            ans_msg = msg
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
            print("ACK_SENT")
            open("/var/tmp/vr_ans.txt", "w").write(msg)
            open("/var/tmp/vr_bye.bin", "wb").write((
                f"BYE {{req_uri}} SIP/2.0\\r\\n"
                f"Via: SIP/2.0/UDP [{{UE_IP}}]:{{UE_PORT_S}};branch=z9hG4bK-{{uuid.uuid4().hex[:12]}};rport\\r\\n"
                f"Max-Forwards: 70\\r\\n"
                f"{{route_hdrs}}"
                f"From: {{from_uri}};tag={{INV_TAG}}\\r\\n"
                f"To: {{to_hdr}}\\r\\n"
                f"Call-ID: {{INV_CID}}\\r\\n"
                f"CSeq: 2 BYE\\r\\n"
                f"Content-Length: 0\\r\\n\\r\\n"
            ).encode())
            break
    if ans_msg:
        break

if not ans_msg:
    print("NO_ANSWER")
s_tx.close()
s_rx.close()
"""
        print(run_in_ims(sig_code))

        try:
            ans_msg = open("/var/tmp/vr_ans.txt").read()
        except FileNotFoundError:
            return 3
        rem = parse_remote_sdp(ans_msg)
        print("REMOTE_SDP:", rem)
        if not rem:
            return 4

        print(f"=== STARTING RTP BRIDGE ({rem['codec']}/{rem['rate']} pt={rem['pt']} oa={rem['octet_align']}) for {call_sec}s ===")
        print(run_in_ims(rtp_bridge_script(
            ue_ip, 40000, rem["ip"], rem["port"],
            rem["pt"], rem["codec"], rem["rate"], rem["octet_align"], call_sec,
        ), path="/var/tmp/rtp_bridge.py"))

        # Send BYE
        bye_code = f"""
import socket
s = socket.socket(socket.AF_INET6, socket.SOCK_DGRAM)
s.settimeout(3.0)
s.bind(("{ue_ip}", {UE_PORT_C}))
s.sendto(open("/var/tmp/vr_bye.bin", "rb").read(), ("{pcscf}", {sec_srv['port-s']}))
print("BYE_SENT")
s.close()
"""
        print(run_in_ims(bye_code))
        return 0
    finally:
        setup_alsa_for_volte(False)
        sh("ip netns exec ims ip xfrm state flush; ip netns exec ims ip xfrm policy flush")
        at("AT+CGACT=0,2", 5000)
        at("AT+ERAT=6", 10000)


if __name__ == "__main__":
    raise SystemExit(main())
