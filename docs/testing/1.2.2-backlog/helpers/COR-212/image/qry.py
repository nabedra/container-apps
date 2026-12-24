#!/usr/bin/env python3
"""COR-074 querier, runs inside a pod (python:3.11-alpine, standard library only).

Reads /etc/resolv.conf, takes its first nameserver, and sends one A query for NAME to it every 200 ms
(a fixed schedule: query i is planned at start + 0.2 * i; a late query is still sent, with its lateness
logged, and none is dropped). Every answer is logged to /tmp/q.jsonl, one line per query:
  i, plan, sent, recv (epoch seconds, the clock all machines share), rcode (None: no answer within 1 s),
  tc, aa, ra, an (answer count), addrs (the A records, in answer order), ttl (the smallest), id, ns.
The first line (kind "meta") has the pod's /etc/resolv.conf text and the nameserver used.
"""
import json
import os
import random
import socket
import struct
import sys
import time

NAME = os.environ.get("QNAME", "web.internal")
PERIOD = 0.2
TIMEOUT = 1.0
OUT = "/tmp/q.jsonl"


def nameserver():
    text = open("/etc/resolv.conf").read()
    for line in text.splitlines():
        w = line.split()
        if len(w) >= 2 and w[0] == "nameserver":
            return w[1], text
    raise SystemExit("no nameserver in /etc/resolv.conf")


def build(qid, name):
    q = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    for label in name.rstrip(".").split("."):
        q += bytes([len(label)]) + label.encode()
    return q + b"\x00" + struct.pack(">HH", 1, 1)


def skip_name(b, o):
    while True:
        n = b[o]
        if n == 0:
            return o + 1
        if n & 0xC0 == 0xC0:
            return o + 2
        o += 1 + n


def parse(b):
    qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", b[:12])
    o = 12
    for _ in range(qd):
        o = skip_name(b, o) + 4
    addrs, ttls = [], []
    for _ in range(an):
        o = skip_name(b, o)
        typ, cls, ttl, rdlen = struct.unpack(">HHIH", b[o:o + 10])
        o += 10
        if typ == 1 and rdlen == 4:
            addrs.append(socket.inet_ntoa(b[o:o + 4]))
            ttls.append(ttl)
        o += rdlen
    return {"id": qid, "rcode": flags & 0xF, "tc": bool(flags & 0x200), "aa": bool(flags & 0x400),
            "ra": bool(flags & 0x80), "an": an, "addrs": addrs, "ttl": min(ttls) if ttls else None}


def main():
    ns, text = nameserver()
    out = open(OUT, "a", buffering=1)
    out.write(json.dumps({"kind": "meta", "name": NAME, "ns": ns, "resolv_conf": text,
                          "hostname": socket.gethostname(), "start": time.time(), "period": PERIOD}) + "\n")
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(TIMEOUT)
    sock.connect((ns, 53))
    t0 = time.time()
    i = 0
    while True:
        plan = t0 + PERIOD * i
        wait = plan - time.time()
        if wait > 0:
            time.sleep(wait)
        qid = random.getrandbits(16)
        sent = time.time()
        sock.send(build(qid, NAME))
        rec = {"i": i, "plan": plan, "sent": sent, "ns": ns}
        deadline = sent + TIMEOUT
        while True:
            left = deadline - time.time()
            if left <= 0:
                rec.update(recv=None, rcode=None, addrs=[], an=0, error="timeout")
                break
            sock.settimeout(left)
            try:
                data = sock.recv(4096)
            except OSError as e:
                rec.update(recv=None, rcode=None, addrs=[], an=0, error=type(e).__name__)
                break
            recv = time.time()
            try:
                r = parse(data)
            except Exception as e:  # a malformed answer is logged, never skipped
                rec.update(recv=recv, rcode=None, addrs=[], an=0, error="parse " + type(e).__name__)
                break
            if r["id"] != qid:
                continue
            rec.update(recv=recv, **r)
            break
        out.write(json.dumps(rec) + "\n")
        i += 1


if __name__ == "__main__":
    main()
