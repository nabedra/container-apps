#!/usr/bin/env python3
"""VPQ-001: the reader of recorded handshakes. One row for every TCP connection of a capture, none left out.

  tlsread.py CAPTURE.pcap [--json OUT]

A connection is followed from its SYN. Both directions are put together by sequence number (a ClientHello
with X25519MLKEM768 is longer than one packet), and the plaintext handshake messages are read: ClientHello
(groups, key shares, server name), ServerHello (the group of its key_share), a HelloRetryRequest, alerts.

kind: tls            ClientHello and ServerHello seen
      tls-no-answer  ClientHello seen, no ServerHello (`alert`, `rst`, or nothing)
      tls-truncated  the client's first bytes are TLS but no whole ClientHello
      not-tls        data that is not a TLS handshake
      no-data        opened and closed without a byte
      refused        the SYN was answered with a reset, or not at all
      midstream      no SYN in the capture, with data: it cannot be judged
"""
import json
import struct
import sys

LIMIT = 1 << 16  # bytes of each direction that are kept: the handshake is at its start
HRR = bytes.fromhex("cf21ad74e59a6111be1d8c021e65b891c2a211167abb8c5e079e09e2c8a8339c")
GROUPS = {0x11EC: "X25519MLKEM768", 0x001D: "x25519", 0x0017: "secp256r1", 0x0018: "secp384r1",
          0x0019: "secp521r1", 0x001E: "x448"}


def name(group):
    return None if group is None else GROUPS.get(group, "0x%04x" % group)


def grease(value):
    return value & 0x0F0F == 0x0A0A and value >> 8 == value & 0xFF


def packets(path):
    with open(path, "rb") as f:
        head = f.read(24)
        magic = head[:4]
        if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
            order = "<"
        elif magic in (b"\xa1\xb2\xc3\xd4", b"\xa1\xb2\x3c\x4d"):
            order = ">"
        else:
            raise SystemExit("not a pcap file")
        scale = 1e-9 if magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d") else 1e-6
        link = struct.unpack(order + "I", head[20:24])[0]
        while True:
            h = f.read(16)
            if len(h) < 16:
                return
            sec, sub, caught, length = struct.unpack(order + "IIII", h)
            data = f.read(caught)
            if len(data) < caught:
                return
            yield sec + sub * scale, link, data, caught < length


def tcp_of(link, data):
    """(src, sport, dst, dport, seq, flags, payload) or None."""
    if link == 1:
        offset, proto = 14, struct.unpack("!H", data[12:14])[0]
        while proto == 0x8100:
            proto = struct.unpack("!H", data[offset + 2:offset + 4])[0]
            offset += 4
    elif link == 113:
        offset, proto = 16, struct.unpack("!H", data[14:16])[0]
    elif link == 276:
        offset, proto = 20, struct.unpack("!H", data[0:2])[0]
    else:
        raise SystemExit(f"unknown link type {link}")
    ip = data[offset:]
    if proto == 0x0800 and len(ip) >= 20 and ip[9] == 6:
        ihl = (ip[0] & 15) * 4
        total = struct.unpack("!H", ip[2:4])[0] or len(ip)  # 0: a segment the card splits later
        src, dst = ".".join(map(str, ip[12:16])), ".".join(map(str, ip[16:20]))
        tcp = ip[ihl:total]
    elif proto == 0x86DD and len(ip) >= 40 and ip[6] == 6:
        length = struct.unpack("!H", ip[4:6])[0]
        src, dst = ip[8:24].hex(), ip[24:40].hex()
        tcp = ip[40:40 + length]
    else:
        return None
    if len(tcp) < 20:
        return None
    sport, dport, seq = struct.unpack("!HHI", tcp[:8])
    return src, sport, dst, dport, seq, tcp[13], tcp[(tcp[12] >> 4) * 4:]


class Stream:
    def __init__(self, isn=None):
        self.isn, self.parts, self.bytes = isn, {}, 0

    def add(self, seq, payload):
        if not payload:
            return
        self.bytes += len(payload)
        if self.isn is None:
            self.isn = (seq - 1) & 0xFFFFFFFF
        at = (seq - self.isn - 1) & 0xFFFFFFFF
        if at < LIMIT and len(payload) > len(self.parts.get(at, b"")):
            self.parts[at] = payload

    def data(self):
        out = bytearray()
        for at in sorted(self.parts):
            if at > len(out):
                break  # a hole: nothing after it is used
            out += self.parts[at][len(out) - at:]
        return bytes(out)


def handshake(stream):
    """(plaintext handshake messages [(type, body)], the first plaintext alert, whether it is TLS at all)."""
    at, buffer, messages, alert = 0, b"", [], None
    if stream and (stream[0] not in (20, 21, 22) or (len(stream) > 1 and stream[1] != 3)):
        return [], None, False
    while at + 5 <= len(stream):
        kind, length = stream[at], struct.unpack("!H", stream[at + 3:at + 5])[0]
        body = stream[at + 5:at + 5 + length]
        at += 5 + length
        if kind == 23:
            break
        if kind == 21 and len(body) >= 2:
            alert = body[1]
            break
        if kind == 22:
            buffer += body
        while len(buffer) >= 4 and len(buffer) >= 4 + int.from_bytes(buffer[1:4], "big"):
            size = int.from_bytes(buffer[1:4], "big")
            messages.append((buffer[0], buffer[4:4 + size]))
            buffer = buffer[4 + size:]
    return messages, alert, True


def extensions(data):
    out = {}
    total = struct.unpack("!H", data[:2])[0] if len(data) >= 2 else 0
    at = 2
    while at + 4 <= 2 + total:
        kind, length = struct.unpack("!HH", data[at:at + 4])
        out[kind] = data[at + 4:at + 4 + length]
        at += 4 + length
    return out


def client_hello(body):
    at = 34
    at += 1 + body[at]
    at += 2 + struct.unpack("!H", body[at:at + 2])[0]
    at += 1 + body[at]
    ext = extensions(body[at:])
    out = {"groups": [], "shares": [], "sni": None}
    if 10 in ext:
        values = struct.unpack("!%dH" % ((len(ext[10]) - 2) // 2), ext[10][2:])
        out["groups"] = [name(v) for v in values if not grease(v)]
    if 51 in ext:
        at = 2
        while at + 4 <= len(ext[51]):
            group, length = struct.unpack("!HH", ext[51][at:at + 4])
            if not grease(group):
                out["shares"].append(name(group))
            at += 4 + length
    if 0 in ext:
        out["sni"] = ext[0][5:].decode("ascii", "replace")
    return out


def server_hello(body):
    retry = body[2:34] == HRR
    at = 34
    at += 1 + body[at]
    at += 3
    ext = extensions(body[at:])
    group = struct.unpack("!H", ext[51][:2])[0] if 51 in ext else None
    return retry, name(group)


def classify(c):
    client, server = c.pop("c2s"), c.pop("s2c")
    c["bytes"] = client.bytes + server.bytes
    c.update({"group": None, "retry": False, "groups": [], "shares": [], "sni": None, "alert": None})
    if not c["syn"]:
        c["kind"] = "midstream" if c["bytes"] else "midstream-empty"
        return c
    if not c["bytes"]:
        c["kind"] = "refused" if not c["synack"] else "no-data"
        return c
    first_bytes = client.data()
    sent, client_alert, tls = handshake(first_bytes)
    if not tls or not first_bytes:
        c["kind"] = "not-tls"
        return c
    try:
        answered, server_alert, _ = handshake(server.data())
        c["alert"] = server_alert if server_alert is not None else client_alert
        hellos = [b for t, b in sent if t == 1]
        if not hellos:
            c["kind"] = "tls-truncated"
            return c
        c.update(client_hello(hellos[0]))
        c["kind"] = "tls-no-answer"
        for t, body in answered:
            if t == 2:
                retry, group = server_hello(body)
                if retry:
                    c["retry"] = True
                else:
                    c["group"], c["kind"] = group, "tls"
    except (IndexError, struct.error):
        c["kind"] = "tls-truncated"
    return c


def read(path):
    """(connections in the order they began, counts about the capture itself)."""
    open_, done = {}, []
    facts = {"packets": 0, "tcp_packets": 0, "cut_short": 0}
    for time, link, data, cut in packets(path):
        facts["packets"] += 1
        facts["cut_short"] += cut
        got = tcp_of(link, data)
        if not got:
            continue
        facts["tcp_packets"] += 1
        src, sport, dst, dport, seq, flags, payload = got
        key = frozenset(((src, sport), (dst, dport)))
        c = open_.get(key)
        syn, ack, rst = flags & 2, flags & 16, flags & 4
        new = {"t": time, "src": src, "sport": sport, "dst": dst, "dport": dport, "syn": False,
               "synack": False, "rst": False}
        if syn and not ack:
            if c is None or c["c2s"].isn != seq:
                if c is not None:
                    done.append(classify(c))
                open_[key] = dict(new, syn=True, c2s=Stream(seq), s2c=Stream())
            continue
        if c is None:
            c = open_[key] = dict(new, c2s=Stream(), s2c=Stream())
        forward = (src, sport) == (c["src"], c["sport"])
        if syn and ack:
            c["synack"] = True
            c["s2c"].isn = seq
        c["rst"] = c["rst"] or bool(rst)
        (c["c2s"] if forward else c["s2c"]).add(seq, payload)
    done += [classify(c) for c in open_.values()]
    done.sort(key=lambda c: c["t"])
    return done, facts


if __name__ == "__main__":
    found, facts = read(sys.argv[1])
    if "--json" in sys.argv:
        with open(sys.argv[sys.argv.index("--json") + 1], "w") as out:
            json.dump({"capture": facts, "connections": found}, out, indent=1)
    counts = {}
    for c in found:
        key = (c["kind"], c["dport"], c["group"])
        counts[key] = counts.get(key, 0) + 1
    print(facts)
    for (kind, port, group), n in sorted(counts.items(), key=str):
        print(f"{n:6} {kind:14} port {port:<6} group {group}")
