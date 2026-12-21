#!/usr/bin/env python3
"""COR-076 DNS query tool. Standard library only; the same file runs in a pod and on a machine.

    dnsq.py --server auto|IP --id-base N [--timeout S] TYPE:name [TYPE:name ...]

One query per argument, in order, with the id ``id-base + index``: UDP, no EDNS, RD set, one question, one
attempt, ``timeout`` seconds (a stub resolver without EDNS). If the UDP answer has the TC flag, the same query is
asked once over TCP to the same server. ``--server auto`` is the first ``nameserver`` of /etc/resolv.conf.
Prints one JSON object: the server, the nameserver lines of /etc/resolv.conf, and per query the UDP answer, the
TCP answer when there was one, and the final answer (the TCP answer after TC, else the UDP one). Each answer
has the header flags, the rcode, the section counts, the size, the decoded records and the raw packet (hex).
It judges nothing.
"""
import argparse
import ipaddress
import json
import socket
import struct
import sys
import time

QTYPES = {"A": 1, "NS": 2, "CNAME": 5, "SOA": 6, "MX": 15, "TXT": 16, "AAAA": 28}
TYPE_NAMES = {v: k for k, v in QTYPES.items()}


def build(qid, name, qtype):
    head = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    question = b"".join(bytes([len(label)]) + label.encode() for label in name.rstrip(".").split(".")) + b"\0"
    return head + question + struct.pack(">HH", QTYPES[qtype], 1)


def read_name(msg, i):
    labels, jumped, end = [], False, None
    for _ in range(128):
        n = msg[i]
        if n == 0:
            i += 1
            break
        if n & 0xC0 == 0xC0:
            if end is None:
                end = i + 2
            i = ((n & 0x3F) << 8) | msg[i + 1]
            jumped = True
            continue
        labels.append(msg[i + 1:i + 1 + n].decode("latin-1").lower())
        i += 1 + n
    return ".".join(labels), (end if jumped and end is not None else i)


def rdata(msg, rtype, i, n):
    body = msg[i:i + n]
    if rtype == 1 and n == 4:
        return str(ipaddress.IPv4Address(body))
    if rtype == 28 and n == 16:
        return str(ipaddress.IPv6Address(body))
    if rtype in (2, 5):
        return read_name(msg, i)[0] + "."
    if rtype == 15:
        return f"{struct.unpack('>H', body[:2])[0]} {read_name(msg, i + 2)[0]}."
    if rtype == 16:
        strings, j = [], 0
        while j < n:
            ln = body[j]
            strings.append(body[j + 1:j + 1 + ln].decode("latin-1"))
            j += 1 + ln
        return "|".join(strings)
    if rtype == 6:
        mname, j = read_name(msg, i)
        rname, j = read_name(msg, j)
        return f"{mname}. {rname}. " + " ".join(str(v) for v in struct.unpack(">IIIII", msg[j:j + 20]))
    return body.hex()


def parse(msg):
    qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", msg[:12])
    out = {"id": qid, "qr": bool(flags & 0x8000), "opcode": (flags >> 11) & 15, "aa": bool(flags & 0x400),
           "tc": bool(flags & 0x200), "rd": bool(flags & 0x100), "ra": bool(flags & 0x80), "rcode": flags & 15,
           "counts": {"qd": qd, "an": an, "ns": ns, "ar": ar}, "size": len(msg), "question": None,
           "an": [], "ns": [], "ar": []}
    i = 12
    for _ in range(qd):
        name, i = read_name(msg, i)
        qtype, qclass = struct.unpack(">HH", msg[i:i + 4])
        i += 4
        out["question"] = [name, TYPE_NAMES.get(qtype, str(qtype)), qclass]
    for section, count in (("an", an), ("ns", ns), ("ar", ar)):
        for _ in range(count):
            name, i = read_name(msg, i)
            rtype, rclass, ttl, rdlen = struct.unpack(">HHIH", msg[i:i + 10])
            i += 10
            out[section].append({"name": name, "type": TYPE_NAMES.get(rtype, str(rtype)), "class": rclass, "ttl": ttl,
                                 "data": rdata(msg, rtype, i, rdlen)})
            i += rdlen
    return out


def answer(msg):
    a = parse(msg)
    a["raw"] = msg.hex()
    return a


def udp_ask(server, pkt, qid, timeout):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(pkt, (server, 53))
        deadline = time.monotonic() + timeout
        while True:
            s.settimeout(max(0.01, deadline - time.monotonic()))
            data, addr = s.recvfrom(65535)
            if addr[0] == server and len(data) >= 12 and struct.unpack(">H", data[:2])[0] == qid:
                return data
    finally:
        s.close()


def tcp_ask(server, pkt, timeout):
    s = socket.create_connection((server, 53), timeout=timeout)
    s.settimeout(timeout)
    try:
        s.sendall(struct.pack(">H", len(pkt)) + pkt)
        head = recv_exact(s, 2)
        return recv_exact(s, struct.unpack(">H", head)[0])
    finally:
        s.close()


def recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ConnectionError(f"closed after {len(buf)} of {n} bytes")
        buf += chunk
    return buf


def resolv_conf():
    try:
        with open("/etc/resolv.conf") as f:
            return [line.strip() for line in f if line.strip().startswith("nameserver")]
    except OSError:
        return []


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", default="auto")
    ap.add_argument("--id-base", type=lambda v: int(v, 0), required=True)
    ap.add_argument("--timeout", type=float, default=5.0)
    ap.add_argument("queries", nargs="+")
    args = ap.parse_args()
    lines = resolv_conf()
    server = args.server
    if server == "auto":
        server = lines[0].split()[1]
    result = {"server": server, "resolv_conf": lines, "hostname": socket.gethostname(), "results": []}
    for index, text in enumerate(args.queries):
        qtype, name = text.split(":", 1)
        qid = args.id_base + index
        pkt = build(qid, name, qtype)
        r = {"qtype": qtype, "name": name, "id": qid, "query": pkt.hex(), "udp": None, "tcp": None, "final": None,
             "error": None, "t_udp": None, "t_tcp": None}
        try:
            t = time.monotonic()
            r["udp"] = answer(udp_ask(server, pkt, qid, args.timeout))
            r["t_udp"] = round(time.monotonic() - t, 4)
            r["final"] = "udp"
            if r["udp"]["tc"]:
                t = time.monotonic()
                r["tcp"] = answer(tcp_ask(server, pkt, args.timeout))
                r["t_tcp"] = round(time.monotonic() - t, 4)
                r["final"] = "tcp"
        except Exception as e:  # noqa: BLE001
            r["error"] = f"{type(e).__name__}: {e}"
        result["results"].append(r)
    json.dump(result, sys.stdout, separators=(",", ":"))
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
