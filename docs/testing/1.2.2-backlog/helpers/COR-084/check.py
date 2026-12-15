#!/usr/bin/env python3
"""COR-084 client for one combination (one ingress machine, one mode). Standard library only.

    check.py --ingress 172.31.252.12 --domain ws-int.cor084.test --mode internal --cafile root.crt \
             --out OUT/m2-internal.json [--parts ws,sse,chunked] [--idle 300] [--messages 1000]

Connects to the ingress machine's address (port 80 for ``--mode http``, 443 for ``--mode internal``) with
``Host``/SNI = the route's domain. With ``internal`` the TLS handshake verifies the certificate chain and
the name against ``--cafile`` (verification is never turned off). The client offers no ALPN, so the
connection is HTTP/1.1.

ws       A real HTTP/1.1 upgrade and RFC 6455 frames (this file has its own small client; no library, so no
         automatic ping exists). ``--messages`` unique messages are sent (text for even index, binary for odd,
         70,000 bytes every 100th, which uses the 64-bit length form); at most 16 are in flight, each echo is
         compared at once with the message of the same position. Then the connection carries no byte for
         ``--idle`` seconds, counted from the last echo, and one more message must be echoed on it.
sse      GET /sse; the server writes one event per second for 60 s with its time.time() just before the write.
chunked  GET /chunked; the same with a plain chunked text/plain body.
The streams are read on their own connections while the websocket sits idle. Arrival is time.time() on
return of the recv that completed the event; latency = arrival - the server's write timestamp (one host clock).
"""
import argparse
import base64
import hashlib
import json
import os
import re
import select
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time

LOCK = threading.Lock()


def say(tag, text):
    with LOCK:
        print(f"{time.strftime('%H:%M:%S')} [{tag}] {text}", flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def connect(a):
    raw = socket.create_connection((a.ingress, a.port or (443 if a.mode == "internal" else 80)), timeout=30)
    raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    info = {"mode": a.mode}
    if a.mode == "internal":
        ctx = ssl.create_default_context(cafile=a.cafile)  # CERT_REQUIRED and check_hostname are on
        assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname
        s = ctx.wrap_socket(raw, server_hostname=a.domain)
        cert = s.getpeercert()
        info.update(tls=s.version(), alpn=s.selected_alpn_protocol(), verified=True,
                    subject=dict(x[0] for x in cert["subject"]), issuer=dict(x[0] for x in cert["issuer"]),
                    san=[v for k, v in cert.get("subjectAltName", ())], not_after=cert["notAfter"])
    else:
        s = raw
    return s, info


class Conn:
    def __init__(self, s):
        self.s, self.buf = s, b""

    def fill(self):
        d = self.s.recv(65536)
        if not d:
            raise EOFError("connection closed by peer")
        self.buf += d
        return d

    def read(self, n):
        while len(self.buf) < n:
            self.fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def head(self):
        while b"\r\n\r\n" not in self.buf:
            self.fill()
        h, _, self.buf = self.buf.partition(b"\r\n\r\n")
        lines = h.decode("latin-1").split("\r\n")
        hdr = {}
        for ln in lines[1:]:
            k, _, v = ln.partition(":")
            hdr[k.strip().lower()] = v.strip()
        return lines[0], hdr


# ---- websocket -----------------------------------------------------------------------------------
def mask_xor(p, mask):
    n = len(p)
    if not n:
        return b""
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(p, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")


def frame(op, payload):
    n = len(payload)
    head = bytes([0x80 | op])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 65536:
        head += bytes([0x80 | 126]) + struct.pack(">H", n)
    else:
        head += bytes([0x80 | 127]) + struct.pack(">Q", n)
    mask = os.urandom(4)
    return head + mask + mask_xor(payload, mask)


def read_frame(c):
    b1, b2 = c.read(2)
    ln = b2 & 127
    if ln == 126:
        ln = struct.unpack(">H", c.read(2))[0]
    elif ln == 127:
        ln = struct.unpack(">Q", c.read(8))[0]
    assert not (b2 & 128), "server frame is masked"
    return b1 >> 7, b1 & 15, c.read(ln)


def make_messages(n):
    token = os.urandom(8).hex()
    out = []
    for i in range(n):
        size = 70000 if i % 100 == 99 else 40 + (i * 37) % 1500
        if i % 2 == 0:
            head = f"m{i:04d}:{token}:".encode()
            pad = b""
            seed = head
            while len(head) + len(pad) < size:
                seed = hashlib.sha256(seed).digest()
                pad += seed.hex().encode()
            out.append((1, (head + pad)[:size]))
        else:
            head = struct.pack(">I", i) + bytes.fromhex(token)
            out.append((2, head + os.urandom(size - len(head))))
    assert len({p for _, p in out}) == n
    return out


def safe(into, part, a, tag):
    try:
        into[part] = stream_part(a, tag, part)
    except Exception as exc:  # noqa: BLE001
        into[part] = {"part": part, "ok": False, "error": f"{type(exc).__name__}: {exc}"}
        say(tag, f"{part}: ERROR {exc}")


def ws_part(a, tag):
    res = {"part": "ws", "uptime_start": uptime(), "idle_wanted_s": a.idle, "messages_wanted": a.messages}
    s, info = connect(a)
    res["connection"] = info
    s.settimeout(90)
    c = Conn(s)
    key = base64.b64encode(os.urandom(16)).decode()
    s.sendall((f"GET /ws HTTP/1.1\r\nHost: {a.domain}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    status, hdr = c.head()
    want = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
    res["handshake"] = {"status_line": status, "upgrade": hdr.get("upgrade"), "connection": hdr.get("connection"),
                        "accept_ok": hdr.get("sec-websocket-accept") == want, "server_header": hdr.get("server"), "via": hdr.get("via")}
    if not status.startswith("HTTP/1.1 101") or not res["handshake"]["accept_ok"]:
        res["ok"] = False
        res["error"] = "handshake failed"
        return res
    say(tag, f"ws: upgraded ({status})")
    msgs = make_messages(a.messages)
    sent = got = mism = 0
    up = down = 0
    first_mismatch = None
    t0 = time.time()
    window = 16
    while got < len(msgs):
        while sent < len(msgs) and sent - got < window:
            op, p = msgs[sent]
            s.sendall(frame(op, p))
            up += len(p)
            sent += 1
        fin, op, p = read_frame(c)
        want_op, want_p = msgs[got]
        if not fin or op != want_op or p != want_p:
            mism += 1
            if first_mismatch is None:
                first_mismatch = {"index": got, "op": op, "fin": fin, "len": len(p), "want_op": want_op, "want_len": len(want_p)}
        down += len(p)
        got += 1
    t_last = time.time()
    res["echo"] = {"sent": sent, "echoed_in_order": got - mism, "mismatches": mism, "first_mismatch": first_mismatch,
                   "bytes_up": up, "bytes_down": down, "seconds": round(t_last - t0, 2), "unique_messages": len(msgs),
                   "text_messages": sum(1 for o, _ in msgs if o == 1), "binary_messages": sum(1 for o, _ in msgs if o == 2),
                   "largest": max(len(p) for _, p in msgs)}
    say(tag, f"ws: {got - mism}/{sent} echoed in order in {t_last - t0:.1f} s; idle for {a.idle} s now")
    res["idle_started_at"] = t_last
    # streams run on other connections while this one carries nothing
    threads = []
    streams = {}
    for part in [p for p in a.parts if p in ("sse", "chunked")]:
        th = threading.Thread(target=safe, args=(streams, part, a, tag))
        th.start()
        threads.append(th)
    time.sleep(max(0, t_last + a.idle - time.time()))
    for th in threads:
        th.join()
    res["streams_during_idle"] = streams
    idle_real = time.time() - t_last
    readable = bool(select.select([s], [], [], 0)[0]) or (hasattr(s, "pending") and s.pending() > 0) or bool(c.buf)
    res["before_last_message"] = {"idle_s": round(idle_real, 2), "socket_readable_or_closed": readable, "buffered_bytes": len(c.buf)}
    op, p = 1, f"after-idle:{os.urandom(12).hex()}".encode()
    t_send = time.time()
    s.sendall(frame(op, p))
    fin, rop, rp = read_frame(c)
    res["last"] = {"sent_at_idle_s": round(t_send - t_last, 2), "echoed": (fin and rop == op and rp == p), "echo_delay_s": round(time.time() - t_send, 3)}
    say(tag, f"ws: after {t_send - t_last:.1f} s idle the last message echoed={res['last']['echoed']}")
    s.sendall(frame(8, struct.pack(">H", 1000)))
    try:
        fin, cop, cp = read_frame(c)
        res["close"] = {"opcode": cop, "payload": cp.hex()}
    except Exception as exc:  # noqa: BLE001
        res["close"] = {"error": f"{type(exc).__name__}: {exc}"}
    res["uptime_end"] = uptime()
    res["ok"] = (res["echo"]["echoed_in_order"] == a.messages and res["echo"]["sent"] == a.messages
                 and res["last"]["echoed"] and res["before_last_message"]["idle_s"] >= a.idle and not readable)
    return res


# ---- streamed responses -------------------------------------------------------------------------
def stream_part(a, tag, kind):
    path, delim = ("/sse", b"\n\n") if kind == "sse" else ("/chunked", b"\n")
    res = {"part": kind, "uptime_start": uptime()}
    s, info = connect(a)
    res["connection"] = info
    s.settimeout(150)
    c = Conn(s)
    t_req = time.time()
    s.sendall(f"GET {path} HTTP/1.1\r\nHost: {a.domain}\r\nAccept: */*\r\nConnection: close\r\n\r\n".encode())
    status, hdr = c.head()
    t_head = time.time()
    res["response"] = {"status_line": status, "content_type": hdr.get("content-type"), "transfer_encoding": hdr.get("transfer-encoding"),
                       "content_length": hdr.get("content-length"), "head_after_s": round(t_head - t_req, 3), "via": hdr.get("via")}
    chunked = "chunked" in hdr.get("transfer-encoding", "").lower()
    raw, data, events = c.buf, b"", []
    c.buf = b""
    done = False
    t_arrival = t_head
    eof = False
    while not done:
        # decode what is in `raw`
        progressed = True
        while progressed and not done:
            progressed = False
            if chunked:
                nl = raw.find(b"\r\n")
                if nl >= 0:
                    size = int(raw[:nl].split(b";")[0], 16)
                    if size == 0:
                        done = True
                    elif len(raw) >= nl + 2 + size + 2:
                        data += raw[nl + 2:nl + 2 + size]
                        raw = raw[nl + 2 + size + 2:]
                        progressed = True
            else:
                data, raw = data + raw, b""
            while delim in data:
                ev, _, data = data.partition(delim)
                events.append((t_arrival, ev.decode()))
        if done or eof:
            break
        try:
            d = s.recv(65536)
        except socket.timeout:
            res["error"] = "read timed out"
            break
        t_arrival = time.time()
        if not d:
            eof = True
        raw += d
    t_end = time.time()
    rows = []
    for arr, ev in events:
        m = re.search(r"seq=(\d+) ts=([0-9.]+)", ev)
        if m:
            rows.append({"seq": int(m.group(1)), "ts": float(m.group(2)), "arrival": arr, "latency": round(arr - float(m.group(2)), 4)})
    res["events"] = rows
    res["request_at"] = t_req
    res["first_event_after_request_s"] = round(rows[0]["arrival"] - t_req, 3) if rows else None
    res["total_s"] = round(t_end - t_req, 2)
    res["chunked"] = chunked
    lat = sorted(r["latency"] for r in rows)
    if lat:
        res["latency"] = {"min": lat[0], "median": lat[len(lat) // 2] if len(lat) % 2 else round((lat[len(lat) // 2 - 1] + lat[len(lat) // 2]) / 2, 4), "max": lat[-1]}
    res["uptime_end"] = uptime()
    res["ok"] = (status.startswith("HTTP/1.1 200") and [r["seq"] for r in rows] == list(range(60)) and bool(lat) and lat[-1] <= 1.0)
    say(tag, f"{kind}: {len(rows)} events, latency {res.get('latency')}, first event after {res['first_event_after_request_s']} s, ok={res['ok']}")
    s.close()
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ingress", required=True)
    ap.add_argument("--domain", required=True)
    ap.add_argument("--mode", choices=["http", "internal"], required=True)
    ap.add_argument("--cafile")
    ap.add_argument("--port", type=int, default=0, help="override 80/443 (only for a test of this script against a local server)")
    ap.add_argument("--out", required=True)
    ap.add_argument("--parts", default="ws,sse,chunked")
    ap.add_argument("--idle", type=float, default=300)
    ap.add_argument("--messages", type=int, default=1000)
    a = ap.parse_args()
    a.parts = a.parts.split(",")
    tag = f"{a.ingress.split('.')[-1]}/{a.mode}"
    out = {"ingress": a.ingress, "domain": a.domain, "mode": a.mode, "parts": a.parts, "started": time.time(), "uptime_start": uptime()}
    try:
        if "ws" in a.parts:
            out["ws"] = ws_part(a, tag)
        else:
            th = [threading.Thread(target=safe, args=(out, p, a, tag)) for p in a.parts if p in ("sse", "chunked")]
            [t.start() for t in th]
            [t.join() for t in th]
        if "ws" in out:
            for p, r in out["ws"].pop("streams_during_idle", {}).items():
                out[p] = r
    except Exception as exc:  # noqa: BLE001
        out["error"] = f"{type(exc).__name__}: {exc}"
        say(tag, f"ERROR {out['error']}")
    out["uptime_end"] = uptime()
    with open(a.out, "w") as f:
        json.dump(out, f, indent=1)


if __name__ == "__main__":
    main()
