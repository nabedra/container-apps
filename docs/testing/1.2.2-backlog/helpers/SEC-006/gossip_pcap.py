#!/usr/bin/env python3
"""Reading of a tcpdump capture of SWIM datagrams, and exact re-sending of captured datagrams.

Nothing here builds, signs or alters a gossip packet. A datagram is read (classic pcap, Ethernet, IPv4, UDP) and its
plain-text message part is looked at only to name its kind, its sender id and the incarnations it states; the key and
signature bytes in its header are skipped by length and never read out. ``resend`` sends the captured bytes unchanged
(the same bytes object) from an ordinary UDP socket to the address given.

Wire format of a packet of this release (daemon/src/swim/mod.rs, ``Transport::encode``): one byte key length, one byte
signature length, the sender's public key, the signature, then the JSON message.
"""
import json
import socket
import struct
import time
from collections import namedtuple

Datagram = namedtuple("Datagram", "ts src dst sport dport payload")
GOSSIP_PORT = 7400


def read_pcap(path, port=GOSSIP_PORT):
    """Every UDP datagram to or from ``port`` in the capture, in file order."""
    out = []
    with open(path, "rb") as f:
        head = f.read(24)
        if len(head) < 24:
            return out
        magic = struct.unpack("<I", head[:4])[0]
        if magic == 0xA1B2C3D4:
            end, nano = "<", False
        elif magic == 0xA1B23C4D:
            end, nano = "<", True
        elif struct.unpack(">I", head[:4])[0] == 0xA1B2C3D4:
            end, nano = ">", False
        else:
            raise ValueError("not a classic pcap file")
        link = struct.unpack(end + "I", head[20:24])[0]
        off = {1: 14, 113: 16, 276: 20, 12: 0, 101: 0}.get(link)
        if off is None:
            raise ValueError(f"unsupported link type {link}")
        while True:
            h = f.read(16)
            if len(h) < 16:
                break
            sec, frac, caplen, _ = struct.unpack(end + "IIII", h)
            data = f.read(caplen)
            ts = sec + frac / (1e9 if nano else 1e6)
            ip = data[off:]
            if len(ip) < 28 or ip[0] >> 4 != 4 or ip[9] != 17:
                continue
            ihl = (ip[0] & 15) * 4
            flags_frag = struct.unpack(">H", ip[6:8])[0]
            if flags_frag & 0x3FFF:  # fragment: not a whole datagram
                continue
            sport, dport, ulen = struct.unpack(">HHH", ip[ihl:ihl + 6])
            if port not in (sport, dport):
                continue
            payload = ip[ihl + 8:ihl + ulen]
            out.append(Datagram(ts, socket.inet_ntoa(ip[12:16]), socket.inet_ntoa(ip[16:20]), sport, dport, payload))
    return out


def message(payload):
    """The plain-text part of a signed packet as a dict, or None when the packet does not parse (no key or signature
    byte is returned)."""
    if len(payload) < 3:
        return None
    key_len, sig_len = payload[0], payload[1]
    body = payload[2 + key_len + sig_len:]
    try:
        return json.loads(body)
    except ValueError:
        return None


def describe(payload):
    """(kind, sender id, sender incarnation, sender liveness, seq or None, [(id, incarnation, liveness)] claims)."""
    m = message(payload)
    if not isinstance(m, dict) or len(m) != 1:
        return None
    (kind, body), = m.items()
    try:
        frm = body["from"]
        claims = [(u["id"], u["incarnation"], u["liveness"]) for u in body.get("updates", []) + body.get("members", [])]
        if kind == "PingReq":
            claims.append((body["target"]["id"], body["target"]["incarnation"], "target:" + body["target"]["liveness"]))
        return kind, frm["id"], frm["incarnation"], frm["liveness"], body.get("seq"), claims
    except (KeyError, TypeError):
        return None


def resend(datagrams, dests, port=GOSSIP_PORT, pace=0.002, repeat=1):
    """Send each captured datagram, unchanged, to every address in ``dests`` (``repeat`` times over). Returns the
    number of datagrams sent."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    n = 0
    try:
        for _ in range(repeat):
            for d in datagrams:
                for dest in dests:
                    s.sendto(d.payload, (dest, port))
                    n += 1
                    time.sleep(pace)
    finally:
        s.close()
    return n
