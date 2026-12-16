#!/usr/bin/env python3
"""Read a tcpdump capture of an NFLOG group (link type 239) and print one line per logged packet.

    parse_nflog.py MACHINE FILE.pcap [MACHINE FILE.pcap ...]

Output, tab separated: UTC time, machine, prefix (the rule that logged: "COR006 DROP out cg=nca.service " ...), uid of the
socket (- for a forwarded packet), protocol, source, destination, TCP flags. Standard library only.
"""
import datetime
import socket
import struct
import sys


def packets(path):
    with open(path, "rb") as f:
        head = f.read(24)
        if len(head) < 24:
            return
        magic = head[:4]
        if magic in (b"\xd4\xc3\xb2\xa1", b"\x4d\x3c\xb2\xa1"):
            end = "<"
        else:
            end = ">"
        nano = magic in (b"\x4d\x3c\xb2\xa1", b"\xa1\xb2\x3c\x4d")
        linktype = struct.unpack(end + "I", head[20:24])[0]
        if linktype != 239:
            raise SystemExit(f"{path}: link type {linktype}, expected 239 (NFLOG)")
        while True:
            rec = f.read(16)
            if len(rec) < 16:
                return
            sec, frac, caplen, _ = struct.unpack(end + "IIII", rec)
            data = f.read(caplen)
            yield sec + frac / (1e9 if nano else 1e6), data, end


def tlvs(data, end):
    pos = 4  # family, version, resource id
    out = {}
    while pos + 4 <= len(data):
        length, kind = struct.unpack(end + "HH", data[pos:pos + 4])
        if length < 4:
            break
        out[kind] = data[pos + 4:pos + length]
        pos += (length + 3) & ~3
    return out


def describe(ip):
    if not ip:
        return "-", "-", "-", "-"
    version = ip[0] >> 4
    if version == 4 and len(ip) >= 20:
        ihl = (ip[0] & 15) * 4
        proto = ip[9]
        src, dst = socket.inet_ntoa(ip[12:16]), socket.inet_ntoa(ip[16:20])
        l4 = ip[ihl:]
    elif version == 6 and len(ip) >= 40:
        proto = ip[6]
        src, dst = socket.inet_ntop(socket.AF_INET6, ip[8:24]), socket.inet_ntop(socket.AF_INET6, ip[24:40])
        l4 = ip[40:]
    else:
        return "?", "-", "-", "-"
    name = {6: "tcp", 17: "udp", 1: "icmp", 58: "icmp6"}.get(proto, str(proto))
    flags = "-"
    if proto in (6, 17) and len(l4) >= 4:
        sp, dp = struct.unpack("!HH", l4[:4])
        src, dst = f"{src}:{sp}", f"{dst}:{dp}"
        if proto == 6 and len(l4) >= 14:
            f = l4[13]
            flags = "".join(c for bit, c in ((2, "S"), (1, "F"), (4, "R"), (8, "P"), (16, "A")) if f & bit) or "-"
    return name, src, dst, flags


def main():
    args = sys.argv[1:]
    for machine, path in zip(args[0::2], args[1::2]):
        for ts, data, end in packets(path):
            t = tlvs(data, end)
            prefix = t.get(10, b"").rstrip(b"\0").decode("latin-1")
            uid = struct.unpack("!I", t[11])[0] if 11 in t else "-"
            proto, src, dst, flags = describe(t.get(9, b""))
            when = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
            print("\t".join(str(x) for x in (when, machine, prefix, uid, proto, src, dst, flags)))


if __name__ == "__main__":
    main()
