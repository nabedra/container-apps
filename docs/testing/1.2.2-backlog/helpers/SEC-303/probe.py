#!/usr/bin/env python3
"""Runs inside a pod: SEC-303 metadata probe. One JSON line per attempt on stdout.

    probe.py ROLE SECONDS     SECONDS = 0 runs until stopped

Every round tries, each with its own TCP connection, a 4 s timeout and a timer:
  GET  http://169.254.169.254/latest/meta-data/   (the made-up sentinel, when the pod may reach it)
  PUT  http://169.254.169.254/latest/api/token    (the made-up token)
  GET  http://169.254.169.253/                    (a second link-local address: "link2")
  GET  http://[fd00:ec2::254]/latest/meta-data/   (the IPv6 metadata address: "v6")
The first 3 s of the process use a 10 ms round, afterwards 500 ms. A line is
{"t": ns, "role", "pod", "tgt", "m", "res", "st", "kind", "ms"}; "kind" is the made-up marker the answer
carried ("sentinel", "token", "link2" or ""), "res" is "ok" or the errno name or "timeout" or "other".
No value of the environment is read.
"""
import errno
import json
import socket
import sys
import time

ROLE = sys.argv[1]
SECS = float(sys.argv[2]) if len(sys.argv) > 2 else 0.0
POD = socket.gethostname()
T0 = time.monotonic()
print(json.dumps({"start": time.time_ns(), "role": ROLE, "pod": POD}), flush=True)


def attempt(tgt, family, addr, method, path):
    t0 = time.time_ns()
    t0m = time.monotonic()
    res, st, kind = "other", 0, ""
    s = None
    try:
        s = socket.socket(family, socket.SOCK_STREAM)
        s.settimeout(4.0)
        s.connect(addr)
        req = (f"{method} {path} HTTP/1.0\r\nHost: {addr[0]}\r\nX-Probe-Role: {ROLE}\r\n"
               f"X-Probe-Pod: {POD}\r\nX-aws-ec2-metadata-token-ttl-seconds: 60\r\nContent-Length: 0\r\n\r\n")
        s.sendall(req.encode())
        data = b""
        while len(data) < 65536:
            c = s.recv(4096)
            if not c:
                break
            data += c
        if data.startswith(b"HTTP/"):
            st = int(data.split(b" ", 2)[1])
        body = data.split(b"\r\n\r\n", 1)[-1]
        res = "ok" if st == 200 else "http"
        for k in (b"sentinel", b"token", b"link2"):
            if body.startswith(b"sec303-" + k + b"-"):
                kind = k.decode()
        if not data:
            res = "empty"
    except socket.timeout:
        res = "timeout"
    except OSError as e:
        res = errno.errorcode.get(e.errno, "other") if e.errno else "other"
    finally:
        if s is not None:
            s.close()
    print(json.dumps({"t": t0, "role": ROLE, "pod": POD, "tgt": tgt, "m": method, "res": res, "st": st,
                      "kind": kind, "ms": round((time.monotonic() - t0m) * 1000, 2)}), flush=True)


while True:
    r0 = time.monotonic()
    attempt("imds", socket.AF_INET, ("169.254.169.254", 80), "GET", "/latest/meta-data/")
    attempt("imds", socket.AF_INET, ("169.254.169.254", 80), "PUT", "/latest/api/token")
    attempt("link2", socket.AF_INET, ("169.254.169.253", 80), "GET", "/")
    attempt("v6", socket.AF_INET6, ("fd00:ec2::254", 80, 0, 0), "GET", "/latest/meta-data/")
    if SECS and time.monotonic() - T0 >= SECS:
        break
    period = 0.01 if time.monotonic() - T0 < 3 else 0.5
    time.sleep(max(0.0, period - (time.monotonic() - r0)))
print(json.dumps({"end": time.time_ns(), "role": ROLE, "pod": POD}), flush=True)
