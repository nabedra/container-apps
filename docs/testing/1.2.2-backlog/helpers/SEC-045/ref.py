#!/usr/bin/env python3
"""SEC-045 plaintext reference packets, standard library only. Run in a machine's network namespace (nsenter -n).

  ref.py bare  DST COUNT MARKER   one UDP datagram per packet to DST:9055 carrying MARKER (a bare IP packet on the underlay)
  ref.py vxlan DST COUNT MARKER   one UDP datagram per packet to DST:4789 carrying a VXLAN header (VNI 88), an Ethernet frame
                                  and an inner IPv4/UDP packet from 100.64.0.2 to 100.64.1.2 with MARKER (the overlay before 1.2)

COUNT packets, 5 per second. Prints one JSON line.
"""
import json
import os
import socket
import struct
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "SEC-044"))
import inject  # noqa: E402  (the packet makers of SEC-044)


def main():
    kind, dst, count, marker = sys.argv[1:5]
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sent = 0
    for seq in range(1, int(count) + 1):
        text = f"{marker}|{seq}|reference\n".encode()
        if kind == "bare":
            s.sendto(text, (dst, 9055))
        else:
            inner = inject.ip_packet(17, "100.64.0.2", "100.64.1.2", inject.udp_segment("100.64.0.2", "100.64.1.2", 41000, 8080, text), 0x4500 + seq)
            frame = bytes.fromhex("02644001 0018".replace(" ", "")) + bytes.fromhex("026440000018") + b"\x08\x00" + inner
            s.sendto(struct.pack("!B3xI", 0x08, 88 << 8) + frame, (dst, 4789))
        sent += 1
        time.sleep(0.2)
    print(json.dumps({"kind": kind, "dst": dst, "sent": sent}))


if __name__ == "__main__":
    main()
