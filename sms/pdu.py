"""Decode SMS-DELIVER (3GPP TS 23.040 and GSM default alphabet)."""

from dataclasses import dataclass

GSM = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ"
    " !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§"
    "¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
EXT = dict(zip((10, 20, 40, 41, 47, 60, 61, 62, 64, 101), "\f^{}\\[~]|€"))


@dataclass
class Message:
    stamp: int
    date: str
    sender: str
    body: str
    part: tuple | None = None


def gsm7(data, count, offset=0):
    if offset + 7 * count > 8 * len(data):
        raise ValueError("short septet data")
    value = int.from_bytes(data, "little") >> offset
    result = []
    escape = False
    for _ in range(count):
        code = value & 127
        value >>= 7
        if escape:
            result.append(EXT.get(code, "�"))
            escape = False
        elif code == 27:
            escape = True
        else:
            result.append(GSM[code])
    return "".join(result)


def swapped(data):
    return "".join(f"{n & 15:x}{n >> 4:x}" for n in data)


def header(data):
    size = data[0] + 1
    if size > len(data):
        raise ValueError("short UDH")
    pos = 1
    part = None
    while pos < size:
        kind, length = data[pos : pos + 2]
        pos += 2
        item = data[pos : pos + length]
        pos += length
        if pos > size:
            raise ValueError("short information element")
        if (kind, length) in ((0, 3), (8, 4)):
            total, seq = item[-2:]
            if not 1 <= seq <= total:
                raise ValueError("invalid concatenation")
            part = (item[:-2].hex(), total, seq)
    return size, part


def deliver(stamp, raw, length):
    data = bytes.fromhex(raw)
    if len(data) != length:
        data = data[1 + data[0] :]
    if len(data) != length or data[0] & 3:
        raise ValueError("expected SMS-DELIVER")
    first, digits, toa = data[:3]
    pos = 3 + (digits + 1) // 2
    addr = data[3:pos]
    if toa & 112 == 80:
        sender = gsm7(addr, digits * 4 // 7)
    else:
        sender = ("+" if toa & 112 == 16 else "") + swapped(addr)[:digits]
    dcs = data[pos + 1]
    date = swapped(data[pos + 2 : pos + 8])
    date = f"20{date[:2]}-{date[2:4]}-{date[4:6]} {date[6:8]}:{date[8:10]}:{date[10:]}"
    udl = data[pos + 9]
    ud = data[pos + 10 :]
    size, part = header(ud) if first & 64 else (0, None)
    if dcs < 128 and dcs & 32:
        raise ValueError("compressed SMS")
    alphabet = (dcs >> 2) & 3
    if dcs >= 240:
        alphabet = (dcs >> 2) & 1
    elif dcs >= 224:
        alphabet = 2
    elif dcs >= 192:
        alphabet = 0
    if alphabet == 0:
        skip = (size * 8 + 6) // 7
        if udl < skip:
            raise ValueError("short message")
        body = gsm7(ud, udl - skip, 7 * skip)
    elif size <= udl <= len(ud):
        payload = ud[size:udl]
        if alphabet == 2:
            body = payload.decode("utf-16-be")
        elif alphabet == 1:
            body = payload.hex()
        else:
            raise ValueError("reserved DCS")
    else:
        raise ValueError("short message")
    return Message(stamp, date, sender, body, part)


def combine(messages):
    """Keep incomplete messages visible and separate reused references."""
    groups = {}
    seen = set()
    result = []
    for msg in messages:
        if not msg.part:
            result.append(msg)
            continue
        # The modem may deliver the same segment again in text or PDU mode.
        key_date = msg.date[:19].replace("/", "-")
        identity = (msg.sender, key_date, msg.part, msg.body)
        if identity in seen:
            continue
        seen.add(identity)
        ref, total, index = msg.part
        key = (msg.sender, ref, total)
        group = groups.setdefault(key, {})
        if group and (
            index in group or abs(msg.stamp - next(iter(group.values())).stamp) > 86400
        ):
            result.extend(group.values())
            group.clear()
        group[index] = msg
        if len(group) == total:
            first = group[1]
            body = "".join(group[n].body for n in range(1, total + 1))
            result.append(Message(first.stamp, first.date, first.sender, body))
            del groups[key]
    for group in groups.values():
        result.extend(group.values())
    return sorted(result, key=lambda m: m.stamp)
