#!/usr/bin/env python3
"""SEC-205: a reader for the captures taken inside the pods' network namespaces (classic pcap, Ethernet, IPv4).

read(path) -> list of dicts {t, src, dst, proto ("tcp"|"udp"|"icmp"|n), sport, dport, flags, payload (bytes, first 120)}.
"""
import socket
import struct


def read(path):
    out = []
    with open(path, "rb") as f:
        head = f.read(24)
        if len(head) < 24:
            return out
        magic = struct.unpack("<I", head[:4])[0]
        if magic in (0xA1B2C3D4, 0xA1B23C4D):
            end, nano = "<", magic == 0xA1B23C4D
        else:
            end, nano = ">", struct.unpack(">I", head[:4])[0] == 0xA1B23C4D
        link = struct.unpack(end + "I", head[20:24])[0]
        while True:
            rec = f.read(16)
            if len(rec) < 16:
                break
            sec, frac, caplen, _ = struct.unpack(end + "IIII", rec)
            data = f.read(caplen)
            t = sec + frac / (1e9 if nano else 1e6)
            if link == 1:
                if len(data) < 14 or data[12:14] != b"\x08\x00":
                    continue
                ip = data[14:]
            elif link == 276:  # LINUX_SLL2
                ip = data[20:]
            elif link == 113:  # LINUX_SLL
                ip = data[16:]
            else:
                continue
            if len(ip) < 20 or ip[0] >> 4 != 4:
                continue
            ihl = (ip[0] & 15) * 4
            proto = ip[9]
            row = {"t": t, "src": socket.inet_ntoa(ip[12:16]), "dst": socket.inet_ntoa(ip[16:20]), "proto": proto,
                   "sport": None, "dport": None, "flags": 0, "payload": b""}
            body = ip[ihl:]
            if proto == 17 and len(body) >= 8:
                row["proto"] = "udp"
                row["sport"], row["dport"] = struct.unpack("!HH", body[:4])
                row["payload"] = body[8:128]
            elif proto == 6 and len(body) >= 20:
                row["proto"] = "tcp"
                row["sport"], row["dport"] = struct.unpack("!HH", body[:4])
                row["flags"] = body[13]
                off = (body[12] >> 4) * 4
                row["payload"] = body[off:off + 120]
            elif proto == 1:
                row["proto"] = "icmp"
                row["payload"] = body[:60]
            out.append(row)
    return out
