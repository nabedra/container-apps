#!/usr/bin/env python3
"""COR-071: the program every pod of the check runs (standard library only).

One program for the apps ``echo``, ``client`` and ``pair``. It listens on TCP and UDP port 8080 and
keeps three things apart:

  * ``/tmp/agent.json`` (written at start): the pod's app, a random ``nonce`` that names this process
    and the addresses the pod holds (from /proc/net/fib_trie). The nonce is the pod's identity: a
    call back that reaches another pod, or the machine, cannot answer with it.
  * the ECHO log: for each ``GET /hit?xid=X`` (TCP) or datagram ``HIT X n`` (UDP) the source address and
    port the connection or datagram came from, as this pod's kernel reports them, and the result of the
    call back this pod then makes to that address on port 8080 (TCP: ``GET /whoami``; UDP: datagram
    ``CB X``, up to 3 tries one second apart, answered ``ACK X <json>``). The call back answer carries
    the answerer's nonce.
  * the RECV log: every request that reached the pod's own listeners (``/whoami``, ``CB``), with its source.

``GET /log`` returns both logs. ``GET /__nca_health`` is the health path.
"""
import json
import os
import socket
import threading
import time
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT = 8080
NONCE = os.urandom(8).hex()
APP = os.environ.get("APP", "?")
LOCK = threading.Lock()
ECHO = []
RECV = []


def own_addresses():
    found, last = [], None
    with open("/proc/net/fib_trie") as f:
        for line in f:
            s = line.strip()
            if s.startswith("|--"):
                last = s[3:].strip()
            elif s.startswith("/32 host LOCAL") and last and not last.startswith("127."):
                found.append(last)
    return sorted(set(found))


ME = {"app": APP, "nonce": NONCE, "own": own_addresses(), "hostname": socket.gethostname(), "pid": os.getpid()}
with open("/tmp/agent.json", "w") as f:
    json.dump(ME, f)


def note(log, entry):
    entry["at"] = round(time.time(), 3)
    with LOCK:
        log.append(entry)


def call_back_tcp(src, xid):
    t0 = time.monotonic()
    try:
        c = http.client.HTTPConnection(src, PORT, timeout=3)
        c.request("GET", f"/whoami?xid={xid}&cb=1")
        r = c.getresponse()
        body = json.loads(r.read())
        c.close()
        return {"ok": r.status == 200, "answer": body, "ms": round((time.monotonic() - t0) * 1000, 1)}
    except Exception as e:
        return {"ok": False, "error": repr(e), "ms": round((time.monotonic() - t0) * 1000, 1)}


def call_back_udp(src, xid):
    t0 = time.monotonic()
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(1.0)
    last = None
    for attempt in (1, 2, 3):
        try:
            s.sendto(f"CB {xid} {attempt}".encode(), (src, PORT))
            data, frm = s.recvfrom(65535)
            parts = data.decode().split(" ", 2)
            if parts[0] == "ACK" and parts[1] == xid:
                return {"ok": True, "attempts": attempt, "answer": json.loads(parts[2]), "answered_from": frm[0],
                        "ms": round((time.monotonic() - t0) * 1000, 1)}
        except Exception as e:
            last = repr(e)
    return {"ok": False, "attempts": 3, "error": last, "ms": round((time.monotonic() - t0) * 1000, 1)}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        src, sport = self.client_address[:2]
        if u.path == "/__nca_health":
            self.send_json({"ok": True})
        elif u.path == "/whoami":
            note(RECV, {"proto": "tcp", "kind": "whoami", "xid": q.get("xid"), "src": src, "sport": sport})
            self.send_json({**ME, "seen_src": src, "seen_sport": sport})
        elif u.path == "/hit":
            xid = q.get("xid", "")
            cb = call_back_tcp(src, xid)
            entry = {"proto": "tcp", "xid": xid, "src": src, "sport": sport, "callback": cb}
            note(ECHO, entry)
            self.send_json({"echo": ME, "src": src, "sport": sport, "callback": cb})
        elif u.path == "/log":
            with LOCK:
                self.send_json({"me": ME, "echo": list(ECHO), "recv": list(RECV)})
        else:
            self.send_json({"error": "not found"}, 404)


def udp_server():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", PORT))

    def handle(data, src, sport):
        parts = data.decode(errors="replace").split(" ", 2)
        if parts[0] == "HIT" and len(parts) >= 2:
            xid = parts[1]
            cb = call_back_udp(src, xid)
            note(ECHO, {"proto": "udp", "xid": xid, "src": src, "sport": sport, "try": parts[2] if len(parts) > 2 else None,
                        "callback": cb})
            s.sendto(("OK " + json.dumps({"echo": ME, "src": src, "sport": sport, "callback": cb})).encode(), (src, sport))
        elif parts[0] == "CB" and len(parts) >= 2:
            note(RECV, {"proto": "udp", "kind": "cb", "xid": parts[1], "src": src, "sport": sport})
            s.sendto(f"ACK {parts[1]} {json.dumps(ME)}".encode(), (src, sport))

    while True:
        data, (src, sport) = s.recvfrom(65535)
        threading.Thread(target=handle, args=(data, src, sport), daemon=True).start()


threading.Thread(target=udp_server, daemon=True).start()
ThreadingHTTPServer.request_queue_size = 64
ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
