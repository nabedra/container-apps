#!/usr/bin/env python3
"""PYSEC-003, live part, inside the client container: runs helpers/PYCMP-005/e2e.py UNCHANGED (runpy, same argv as
there) and records, below the SDK, what the process connects to and what the answers hold.

    python -I -B live_runner.py E2E_PY OUT_JSON REPORT_JSON [e2e arguments]

Recorded: every connect()/connect_ex() address of the process (sockets), the request line of every request written to a
TLS socket and the bytes read from it, kept per request. At the end the answers are decoded (chunked or length) and
scanned: IPv4 addresses and host names (``http(s)://host[:port]`` followed by a delimiter), the values of the keys
``address``, ``leader_id``, ``url`` and ``bootstrap`` of every JSON document or line. Nothing secret is stored: for a
``bootstrap`` script only its length and the hosts and addresses in it are kept, the script is never written; the
API key and the token values are not looked at.

Expectations (fixed before the run): the e2e result is whatever e2e.py returns (29 of 29 checks, 87 of 87 calls when
the cluster behaves, as in PYCMP-005); every connect() address is the endpoint (NCA_ENDPOINT); the answers contain the
addresses of the 4 machines (172.31.245.11 to .14, port 7400), the leader id, a webhook URL and a bootstrap script."""
import json
import os
import re
import runpy
import socket
import ssl
import sys

e2e, out_json, report = sys.argv[1], sys.argv[2], sys.argv[3]
CONNECTS: list[str] = []
SEGMENTS: list[dict] = []
CURRENT: dict[int, dict] = {}
METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
CAP = 8 << 20

_connect, _connect_ex = socket.socket.connect, socket.socket.connect_ex


def connect(self, address):
    CONNECTS.append(repr(address))
    return _connect(self, address)


def connect_ex(self, address):
    CONNECTS.append(repr(address))
    return _connect_ex(self, address)


socket.socket.connect, socket.socket.connect_ex = connect, connect_ex

_send, _read = ssl.SSLSocket.send, ssl.SSLSocket.read


def send(self, data, flags=0):
    head = bytes(memoryview(data)[:200])
    if head.startswith(METHODS):
        line = head.split(b"\r\n", 1)[0].decode("ascii", "replace").split(" ")
        seg = {"req": f"{line[0]} {line[1].split('?')[0]}", "data": bytearray()}
        SEGMENTS.append(seg)
        CURRENT[id(self)] = seg
    return _send(self, data, flags)


def read(self, nbytes=1024, buffer=None):
    result = _read(self, nbytes, buffer) if buffer is not None else _read(self, nbytes)
    seg = CURRENT.get(id(self))
    if seg is not None and len(seg["data"]) < CAP:
        seg["data"] += bytes(buffer[:result]) if buffer is not None else result
    return result


ssl.SSLSocket.send, ssl.SSLSocket.read = send, read

IP = re.compile(r"(?<![\d.])((?:\d{1,3}\.){3}\d{1,3})(?::(\d{1,5}))?(?![\d.])")
URL = re.compile(r"https?://([A-Za-z0-9._-]+)(?::(\d{1,5}))?(?=[/\s'\"?#\\]|$)")


def dechunk(body):
    out, i = b"", 0
    while True:
        j = body.find(b"\r\n", i)
        if j < 0:
            return out + body[i:]
        try:
            n = int(body[i:j].split(b";")[0], 16)
        except ValueError:
            return out + body[i:]
        if n == 0:
            return out
        out += body[j + 2:j + 2 + n]
        i = j + 2 + n + 2


def walk(node, found):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("address", "leader_id", "url", "bootstrap") and isinstance(value, str):
                found.setdefault(key, []).append(value)
            walk(value, found)
    elif isinstance(node, list):
        for item in node:
            walk(item, found)


def analyse():
    addresses, hosts, keyed = {}, {}, {}
    boot = []
    for seg in SEGMENTS:
        raw = bytes(seg["data"])
        head, _, body = raw.partition(b"\r\n\r\n")
        if b"transfer-encoding: chunked" in head.lower():
            body = dechunk(body)
        text = body.decode("utf-8", "replace")
        docs = []
        for candidate in [text] + text.splitlines():
            candidate = candidate.strip()
            if candidate[:1] in "{[":
                try:
                    docs.append(json.loads(candidate))
                    if candidate is text:
                        break
                except ValueError:
                    pass
        found: dict = {}
        for doc in docs:
            walk(doc, found)
        scan = text
        for value in found.pop("bootstrap", []):
            boot.append({"request": seg["req"], "length": len(value),
                         "addresses": sorted({m.group(0) for m in IP.finditer(value)}),
                         "hosts": sorted({m.group(1) + (":" + m.group(2) if m.group(2) else "") for m in URL.finditer(value)})})
            scan = scan.replace(value, "")  # the script is not scanned as text: it holds a token
        for key, values in found.items():
            for v in values:
                keyed.setdefault(key, {}).setdefault(v if key != "bootstrap" else "?", set()).add(seg["req"])
        for m in IP.finditer(scan):
            addresses.setdefault(m.group(0), set()).add(seg["req"])
        for m in URL.finditer(scan):
            hosts.setdefault(m.group(1) + (":" + m.group(2) if m.group(2) else ""), set()).add(seg["req"])
    pack = lambda d: {k: sorted(v)[:6] for k, v in sorted(d.items())}  # noqa: E731
    return {"addresses": pack(addresses), "url_hosts": pack(hosts), "bootstrap": boot,
            "keyed": {k: pack(v) for k, v in keyed.items()}}


sys.argv = ["e2e.py", "--out", out_json] + sys.argv[4:]
code = 0
try:
    runpy.run_path(e2e, run_name="__main__")
except SystemExit as exit_:
    code = exit_.code if isinstance(exit_.code, int) else 1
finally:
    try:
        summary = analyse()
    except Exception as error:  # noqa: BLE001
        summary = {"analysis_error": type(error).__name__}
    summary["connect_calls"] = len(CONNECTS)
    summary["connect_addresses"] = {a: CONNECTS.count(a) for a in sorted(set(CONNECTS))}
    summary["requests"] = len(SEGMENTS)
    summary["exit"] = code
    with open(report, "w", encoding="utf-8") as handle:
        json.dump(summary, handle, indent=1, sort_keys=True)
sys.exit(code)
