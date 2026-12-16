#!/usr/bin/env python3
"""FT-024 client loop, run as the command of a pod. Standard library only.

    qloop.py NAME [NAME ...]

Every second (a tick on a fixed 1 s grid) it asks each NAME for an A record through the pod's own resolver: the
first ``nameserver`` of /etc/resolv.conf, UDP port 53, no EDNS, RD set, one attempt, 3 s timeout. Each query runs in
its own thread so a timeout never delays the next tick. One JSON line per query goes to stdout (the pod's log):

    t   epoch seconds when the query was sent
    n   the name
    rc  response code of the answer (0 NOERROR, 2 SERVFAIL, 3 NXDOMAIN, ...), null when there was no answer
    a   sorted A addresses of the answer section
    ms  latency in milliseconds (send to answer, or to the timeout)
    e   null, or the error: "timeout" or the exception name (for example ConnectionRefusedError)
    tc  the truncation bit of the answer

The first line (``hdr``) holds the nameserver lines of /etc/resolv.conf and the host name. It judges nothing.
"""
import json
import socket
import struct
import sys
import threading
import time

TIMEOUT = 3.0
LOCK = threading.Lock()


def resolver():
    lines = []
    with open("/etc/resolv.conf") as f:
        for line in f:
            line = line.strip()
            if line.startswith("nameserver"):
                lines.append(line)
    return lines[0].split()[1], lines


def build(qid, name):
    head = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    q = b"".join(bytes([len(x)]) + x.encode() for x in name.rstrip(".").split(".")) + b"\0"
    return head + q + struct.pack(">HH", 1, 1)


def skip_name(msg, i):
    while True:
        n = msg[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n


def parse(msg):
    qid, flags, qd, an, _ns, _ar = struct.unpack(">HHHHHH", msg[:12])
    i = 12
    for _ in range(qd):
        i = skip_name(msg, i) + 4
    addrs = []
    for _ in range(an):
        i = skip_name(msg, i)
        rtype, _cls, _ttl, rdlen = struct.unpack(">HHIH", msg[i:i + 10])
        i += 10
        if rtype == 1 and rdlen == 4:
            addrs.append(socket.inet_ntoa(msg[i:i + 4]))
        i += rdlen
    return qid, flags & 15, bool(flags & 0x200), sorted(addrs)


def ask(server, name, qid):
    rec = {"t": round(time.time(), 3), "n": name, "rc": None, "a": [], "ms": None, "e": None, "tc": False}
    t0 = time.perf_counter()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.sendto(build(qid, name), (server, 53))
        deadline = t0 + TIMEOUT
        while True:
            left = deadline - time.perf_counter()
            if left <= 0:
                rec["e"] = "timeout"
                break
            s.settimeout(left)
            data, addr = s.recvfrom(4096)
            if addr[0] != server or len(data) < 12:
                continue
            rid, rcode, tc, addrs = parse(data)
            if rid != qid:
                continue
            rec["rc"], rec["a"], rec["tc"] = rcode, addrs, tc
            break
    except socket.timeout:
        rec["e"] = "timeout"
    except Exception as e:  # noqa: BLE001
        rec["e"] = type(e).__name__
    finally:
        s.close()
    rec["ms"] = round((time.perf_counter() - t0) * 1000, 1)
    with LOCK:
        sys.stdout.write(json.dumps(rec, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def main():
    names = sys.argv[1:]
    server, lines = resolver()
    with LOCK:
        print(json.dumps({"hdr": True, "resolv_conf": lines, "server": server, "host": socket.gethostname(),
                          "names": names, "t": round(time.time(), 3)}), flush=True)
    qid = 1
    nxt = float(int(time.time()) + 1)
    while True:
        delay = nxt - time.time()
        if delay > 0:
            time.sleep(delay)
        for name in names:
            qid = qid % 65535 + 1
            threading.Thread(target=ask, args=(server, name, qid), daemon=True).start()
        nxt += 1.0
        if nxt < time.time() - 5:        # the process was stopped for long: restart the grid
            nxt = float(int(time.time()) + 1)


if __name__ == "__main__":
    main()
