#!/usr/bin/env python3
"""COR-209 name prober. Runs inside the client pod (python:3.11-slim-bookworm), standard library only.

    prober.py probe     sample ``api.internal`` until stdin gets a line or closes; one JSON line per sample
    prober.py names N1 N2 ...   one JSON document: every name asked once (see below)

Sources of ``probe`` (four threads, each one JSON line per sample on stdout):
    ns   raw UDP A query to the first nameserver of /etc/resolv.conf (what the pod's resolver library asks), every 100 ms
    gw   raw UDP A query to the pod's default gateway (the daemon's resolver on the bridge), every 100 ms
    gh   ``getent hosts api.internal`` every 200 ms
    ga   ``getent ahosts api.internal`` (IPv4 addresses, unique) every 200 ms
Each line: s (source), t0 (sent), t1 (answered), rc (DNS rcode, or the getent exit status), a (sorted IPv4
addresses), ttl (smallest TTL of the answers, raw sources), err (text on a timeout). The clock is the host's
(containers share it). The first line is a ``head`` line with the nameserver and gateway used.
``names``: for each name a raw A and AAAA query to the nameserver and to the gateway, ``getent hosts`` and
``getent ahosts``. It judges nothing.
"""
import ipaddress
import json
import socket
import struct
import subprocess
import sys
import threading
import time

LOCK = threading.Lock()
STOP = threading.Event()
NAME = "api.internal"


def nameserver():
    for line in open("/etc/resolv.conf"):
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            return parts[1]
    return None


def gateway():
    for line in open("/proc/net/route").read().splitlines()[1:]:
        f = line.split()
        if f[1] == "00000000":
            return str(ipaddress.IPv4Address(socket.ntohl(int(f[2], 16))))
    return None


def build(qid, name, qtype):
    head = struct.pack(">HHHHHH", qid, 0x0100, 1, 0, 0, 0)
    q = b"".join(bytes([len(x)]) + x.encode() for x in name.rstrip(".").split(".")) + b"\0"
    return head + q + struct.pack(">HH", qtype, 1)


def skip_name(msg, i):
    while True:
        n = msg[i]
        if n == 0:
            return i + 1
        if n & 0xC0 == 0xC0:
            return i + 2
        i += 1 + n


def parse(msg):
    qid, flags, qd, an, ns, ar = struct.unpack(">HHHHHH", msg[:12])
    i = 12
    for _ in range(qd):
        i = skip_name(msg, i) + 4
    addrs, ttls = [], []
    for _ in range(an):
        i = skip_name(msg, i)
        rtype, _cls, ttl, rdlen = struct.unpack(">HHIH", msg[i:i + 10])
        i += 10
        if rtype == 1 and rdlen == 4:
            addrs.append(str(ipaddress.IPv4Address(msg[i:i + 4])))
            ttls.append(ttl)
        elif rtype == 28 and rdlen == 16:
            addrs.append(str(ipaddress.IPv6Address(msg[i:i + 16])))
            ttls.append(ttl)
        i += rdlen
    return {"rc": flags & 15, "tc": bool(flags & 0x200), "an": an, "a": sorted(addrs), "ttl": min(ttls) if ttls else None}


def ask(server, name, qtype, qid, timeout=1.0):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    t0 = time.time()
    try:
        s.sendto(build(qid, name, qtype), (server, 53))
        msg = s.recv(4096)
        out = parse(msg)
        out["err"] = None
    except Exception as e:  # timeout or malformed
        out = {"rc": None, "tc": False, "an": 0, "a": [], "ttl": None, "err": type(e).__name__ + ": " + str(e)[:80]}
    finally:
        s.close()
    out["t0"], out["t1"] = t0, time.time()
    return out


def getent(kind, name):
    t0 = time.time()
    r = subprocess.run(["getent", kind, name], capture_output=True, text=True, timeout=10)
    addrs = set()
    for line in r.stdout.splitlines():
        first = line.split()[0] if line.split() else ""
        try:
            if isinstance(ipaddress.ip_address(first), ipaddress.IPv4Address):
                addrs.add(first)
        except ValueError:
            pass
    return {"rc": r.returncode, "a": sorted(addrs), "ttl": None, "err": None, "t0": t0, "t1": time.time(), "out": r.stdout[:400]}


def emit(obj):
    with LOCK:
        sys.stdout.write(json.dumps(obj, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def loop(tag, period, fn):
    nxt = time.time()
    while not STOP.is_set():
        r = fn()
        r["s"] = tag
        r.pop("out", None)
        emit(r)
        nxt += period
        delay = nxt - time.time()
        if delay > 0:
            STOP.wait(delay)
        else:
            nxt = time.time()


def probe():
    ns, gw = nameserver(), gateway()
    emit({"s": "head", "nameserver": ns, "gateway": gw, "name": NAME, "t": time.time()})
    counter = [0]

    def raw(server):
        def f():
            counter[0] = (counter[0] + 1) % 60000
            return ask(server, NAME, 1, counter[0])
        return f

    threads = [
        threading.Thread(target=loop, args=("ns", 0.1, raw(ns))),
        threading.Thread(target=loop, args=("gw", 0.1, raw(gw))),
        threading.Thread(target=loop, args=("gh", 0.2, lambda: getent("hosts", NAME))),
        threading.Thread(target=loop, args=("ga", 0.2, lambda: getent("ahosts", NAME))),
    ]
    for t in threads:
        t.start()
    sys.stdin.readline()  # a line or EOF stops the run
    STOP.set()
    for t in threads:
        t.join()
    emit({"s": "end", "t": time.time()})


def names(items):
    ns, gw = nameserver(), gateway()
    out = {"nameserver": ns, "gateway": gw, "names": {}}
    qid = 1000
    for name in items:
        row = {}
        for where, server in (("ns", ns), ("gw", gw)):
            for tname, qtype in (("A", 1), ("AAAA", 28)):
                qid += 1
                r = ask(server, name, qtype, qid, timeout=2.0)
                row[f"{where}_{tname}"] = {k: r[k] for k in ("rc", "a", "ttl", "err", "t0", "t1")}
        for kind in ("hosts", "ahosts"):
            try:
                r = getent(kind, name)
                row[f"getent_{kind}"] = {"rc": r["rc"], "a": r["a"], "out": r["out"]}
            except Exception as e:
                row[f"getent_{kind}"] = {"rc": None, "a": [], "out": "", "err": type(e).__name__}
        out["names"][name] = row
    print(json.dumps(out))


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "probe":
        probe()
    elif mode == "names":
        names(sys.argv[2:])
    else:
        sys.exit(2)
