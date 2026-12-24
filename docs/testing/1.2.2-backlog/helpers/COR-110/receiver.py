#!/usr/bin/env python3
"""COR-110 receivers. One Listener per (seed, case, route): an HTTPS server in the client container (outside the machines)
that logs every request and carries the delivery hold injector.

Modes (set by the driver): ok (200), fail (500), hold (the request is read and logged, the answer is withheld until
`release_hold()`, at most HOLD_MAX seconds because the daemon's request timeout is 10 s, then 200).
Gate: while closed, an accepted TCP connection is parked before the TLS handshake, so the request is sent only after `open_gate()`.
Secrets: {label: bytes} held in memory, used only to verify the signature header; no value is logged.
One row per request: arrival of the TCP connection, time the request was read, time of the answer, source address, answer, event id
(header and body), delivery id, the body (an event, no secret), its sha256, the labels of the secrets under which the signature
verifies, and the signature's `t` against the arrival.
"""
import hashlib
import hmac
import json
import socket
import ssl
import threading
import time

HOLD_MAX = 8.5
GATE_MAX = 9.5


def make_ctx(cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


def _read_request(sock):
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("closed before the request head")
        buf += chunk
        if len(buf) > 1 << 20:
            raise ConnectionError("head too large")
    head, _, rest = buf.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    method, path, _ = lines[0].split(" ", 2)
    headers = {}
    for ln in lines[1:]:
        k, _, v = ln.partition(":")
        headers[k.strip().lower()] = v.strip()
    need = int(headers.get("content-length", "0"))
    while len(rest) < need:
        chunk = sock.recv(65536)
        if not chunk:
            raise ConnectionError("closed before the body")
        rest += chunk
    return method, path, headers, rest[:need]


class Listener:
    def __init__(self, tag, port, ctx, secrets_by_label):
        self.tag = tag
        self.port = port
        self.ctx = ctx
        self.secrets = secrets_by_label
        self.mode = "ok"
        self.gate = threading.Event()
        self.gate.set()
        self.parked = threading.Event()        # a connection arrived at a closed gate
        self.arrived = threading.Event()       # a request was read in hold mode
        self.release = threading.Event()
        self.rows = []
        self.lock = threading.Lock()
        self.closed = False
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        self.sock.listen(64)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    # ---- control used by the driver
    def close_gate(self):
        self.gate.clear()
        self.parked.clear()

    def open_gate(self):
        self.gate.set()

    def arm_hold(self):
        self.arrived.clear()
        self.release.clear()
        self.mode = "hold"

    def release_hold(self):
        self.mode = "ok"
        self.release.set()

    def count(self, since_ns=0):
        with self.lock:
            return sum(1 for r in self.rows if r["t_in"] is not None and r["t_in"] > since_ns)

    def snapshot(self):
        with self.lock:
            return [dict(r) for r in self.rows]

    def close(self):
        self.closed = True
        self.gate.set()
        self.release.set()
        try:
            self.sock.close()
        except OSError:
            pass

    # ---- server
    def _serve(self):
        while not self.closed:
            try:
                conn, addr = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(conn, addr), daemon=True).start()

    def _handle(self, conn, addr):
        row = {"tag": self.tag, "port": self.port, "source": addr[0], "t_tcp": time.time_ns(), "parked": False,
               "t_gate_open": None, "t_in": None, "t_ans": None, "mode": None, "status": None, "path": None,
               "event_id_header": None, "delivery_id": None, "body": None, "body_sha256": None, "sig_labels": None,
               "sig_t_skew_ms": None, "error": None}
        try:
            if not self.gate.is_set():
                row["parked"] = True
                self.parked.set()
                self.gate.wait(GATE_MAX)
                row["t_gate_open"] = time.time_ns()
            with self.lock:
                self.rows.append(row)
            tls = self.ctx.wrap_socket(conn, server_side=True)
            tls.settimeout(20)
            method, path, headers, body = _read_request(tls)
            row["t_in"] = time.time_ns()
            row["path"] = path
            row["event_id_header"] = headers.get("x-nca-event-id")
            row["delivery_id"] = headers.get("x-nca-delivery-id")
            row["body_sha256"] = hashlib.sha256(body).hexdigest()
            try:
                row["body"] = json.loads(body)
            except ValueError:
                row["body"] = None
            labels = []
            sig = headers.get("x-nca-signature", "")
            parts = dict(p.split("=", 1) for p in sig.split(",") if "=" in p)
            if "t" in parts:
                try:
                    t_ms = int(parts["t"])
                    row["sig_t_skew_ms"] = row["t_in"] // 1_000_000 - t_ms
                    for label, key in self.secrets.items():
                        want = hmac.new(key, f"{t_ms}.".encode() + body, hashlib.sha256).hexdigest()
                        if hmac.compare_digest(want, parts.get("v1", "")):
                            labels.append(label)
                except ValueError:
                    pass
            row["sig_labels"] = labels
            mode = self.mode
            row["mode"] = mode
            status = 200
            if mode == "fail":
                status = 500
            elif mode == "hold":
                self.arrived.set()
                self.release.wait(HOLD_MAX)
            tls.sendall(f"HTTP/1.1 {status} X\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())
            row["status"] = status
            row["t_ans"] = time.time_ns()
            try:
                tls.close()
            except OSError:
                pass
        except Exception as e:  # noqa: BLE001
            row["error"] = f"{type(e).__name__}: {str(e)[:120]}"
            try:
                conn.close()
            except OSError:
                pass
