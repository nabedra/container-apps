#!/usr/bin/env python3
"""COR-071: runs INSIDE a pod (``docker exec -i <pod container> python3 - '<json>' < probe.py``), so every connection
it opens leaves from the pod's own network namespace, with the pod's own address as the source.

Argument (JSON): {"mode": "exchange", "prefix": "...", "targets": ["100.64.1.2", ...]}
                 {"mode": "outside", "prefix": "...", "host": "172.31.250.1", "port": 9099}

exchange: for each target, one TCP exchange (``GET /hit?xid=..`` on port 8080, answered after the target pod
called back to the source address it saw) and then one UDP exchange (datagram ``HIT xid n`` to port 8080; up to 3
tries, 5 s each). The reply is kept whole. The probe also records the local address of its own socket (what the
pod's kernel used as the source) and this pod's identity (/tmp/agent.json written by agent.py).
outside: one TCP and one UDP exchange with a listener outside the pod CIDR (line protocol: send ``HELLO xid``,
read one line ``SEEN <src> <sport>``).

Prints one JSON object on stdout.
"""
import http.client
import json
import socket
import sys
import time

PORT = 8080
args = json.loads(sys.argv[1])
prefix = args["prefix"]
with open("/tmp/agent.json") as f:
    me = json.load(f)
rows = []


def tcp_exchange(target, xid):
    r = {"xid": xid, "proto": "tcp", "target": target}
    t0 = time.monotonic()
    try:
        c = http.client.HTTPConnection(target, PORT, timeout=15)
        c.connect()
        r["local"] = list(c.sock.getsockname()[:2])
        c.request("GET", f"/hit?xid={xid}")
        resp = c.getresponse()
        r["status"] = resp.status
        r["reply"] = json.loads(resp.read())
        c.close()
    except Exception as e:
        r["error"] = repr(e)
    r["ms"] = round((time.monotonic() - t0) * 1000, 1)
    return r


def udp_exchange(target, xid):
    r = {"xid": xid, "proto": "udp", "target": target}
    t0 = time.monotonic()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.connect((target, PORT))
        r["local"] = list(s.getsockname()[:2])
        for attempt in (1, 2, 3):
            s.send(f"HIT {xid} {attempt}".encode())
            r["tries"] = attempt
            try:
                data = s.recv(65535)
            except socket.timeout:
                continue
            kind, _, rest = data.decode().partition(" ")
            if kind == "OK":
                r["reply"] = json.loads(rest)
                break
    except Exception as e:
        r["error"] = repr(e)
    r["ms"] = round((time.monotonic() - t0) * 1000, 1)
    return r


def outside_exchange(proto, host, port, xid):
    r = {"xid": xid, "proto": proto, "target": host}
    try:
        if proto == "tcp":
            s = socket.create_connection((host, port), timeout=10)
            r["local"] = list(s.getsockname()[:2])
            s.sendall(f"HELLO {xid}\n".encode())
            data = s.makefile().readline()
        else:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(5)
            s.connect((host, port))
            r["local"] = list(s.getsockname()[:2])
            s.send(f"HELLO {xid}".encode())
            data = s.recv(65535).decode()
        r["reply"] = data.strip()
        s.close()
    except Exception as e:
        r["error"] = repr(e)
    return r


if args["mode"] == "exchange":
    for i, t in enumerate(args["targets"]):
        rows.append(tcp_exchange(t, f"{prefix}-{i}-tcp"))
        rows.append(udp_exchange(t, f"{prefix}-{i}-udp"))
else:
    rows.append(outside_exchange("tcp", args["host"], args["port"], f"{prefix}-out-tcp"))
    rows.append(outside_exchange("udp", args["host"], args["port"], f"{prefix}-out-udp"))
print(json.dumps({"me": me, "rows": rows}))
