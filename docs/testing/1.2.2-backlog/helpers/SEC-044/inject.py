#!/usr/bin/env python3
"""SEC-044: hand-made IPv4 packets, standard library only. Needs CAP_NET_RAW (root).

  inject.py ip  KIND SRC DST DPORT SPORT COUNT MARKER
      raw IP socket in the network namespace it runs in (the harness runs it in machine 2's: ``nsenter -n``). The kernel
      routes by DST, so a packet for a pod of another machine leaves through the WireGuard device with the SRC written here.
  inject.py eth IFACE DSTMAC KIND SRC DST DPORT SPORT COUNT MARKER
      the same packet in an Ethernet frame from the interface IFACE of the container it runs in (own MAC as source) to
      DSTMAC, on the layer 2 of the cluster's Docker bridge: a plain packet on the underlay, addressed to a machine.

  KIND  udp  one datagram per packet, payload ``<MARKER>|<seq>|x\\n``
        syn  one TCP SYN per packet (no payload; MARKER is ignored); the harness tells the packets apart by SPORT
  COUNT packets, 5 per second.

It prints one JSON line: what it sent. It never reads a key and holds no secret.
"""
import json
import socket
import struct
import sys
import time


def checksum(data):
    if len(data) % 2:
        data += b"\0"
    s = sum(struct.unpack("!%dH" % (len(data) // 2), data))
    while s >> 16:
        s = (s & 0xFFFF) + (s >> 16)
    return (~s) & 0xFFFF


def ip_packet(proto, src, dst, l4, ident):
    total = 20 + len(l4)
    head = struct.pack("!BBHHHBBH4s4s", 0x45, 0, total, ident, 0x4000, 64, proto, 0, socket.inet_aton(src), socket.inet_aton(dst))
    head = head[:10] + struct.pack("!H", checksum(head)) + head[12:]
    return head + l4


def udp_segment(src, dst, sport, dport, payload):
    length = 8 + len(payload)
    pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, 17, length)
    head = struct.pack("!HHHH", sport, dport, length, 0)
    csum = checksum(pseudo + head + payload) or 0xFFFF
    return struct.pack("!HHHH", sport, dport, length, csum) + payload


def syn_segment(src, dst, sport, dport, seq):
    head = struct.pack("!HHIIBBHHH", sport, dport, seq, 0, 5 << 4, 0x02, 64240, 0, 0)
    pseudo = socket.inet_aton(src) + socket.inet_aton(dst) + struct.pack("!BBH", 0, 6, len(head))
    csum = checksum(pseudo + head)
    return head[:16] + struct.pack("!H", csum) + head[18:]


def build(kind, src, dst, dport, sport, marker, seq):
    if kind == "udp":
        payload = f"{marker}|{seq}|x\n".encode()
        return ip_packet(17, src, dst, udp_segment(src, dst, sport, dport, payload), 0x4400 + seq)
    return ip_packet(6, src, dst, syn_segment(src, dst, sport, dport, 0x5000 + seq), 0x4400 + seq)


def main():
    mode = sys.argv[1]
    if mode == "ip":
        kind, src, dst, dport, sport, count, marker = sys.argv[2:9]
        sock = socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_RAW)
        send = lambda pkt: sock.sendto(pkt, (dst, 0))
        extra = {}
    else:
        iface, dstmac, kind, src, dst, dport, sport, count, marker = sys.argv[2:11]
        sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW)
        sock.bind((iface, 0))
        mac = sock.getsockname()[4]
        dmac = bytes.fromhex(dstmac.replace(":", ""))
        send = lambda pkt: sock.send(dmac + mac + b"\x08\x00" + pkt)
        extra = {"own_mac": mac.hex(":")}
    sent = 0
    errors = []
    for seq in range(1, int(count) + 1):
        try:
            send(build(kind, src, dst, int(dport), int(sport), marker, seq))
            sent += 1
        except OSError as e:
            errors.append(f"{type(e).__name__}: {e}")
        time.sleep(0.2)
    print(json.dumps({"mode": mode, "kind": kind, "src": src, "dst": dst, "dport": int(dport), "sport": int(sport),
                      "count": int(count), "sent": sent, "errors": errors, **extra}))


if __name__ == "__main__":
    main()
