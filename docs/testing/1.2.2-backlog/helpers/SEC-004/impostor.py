#!/usr/bin/env python3
"""Impostor servers of the SEC-004 check (standard library only; adapted from SEC-010). Two modes, one JSON
line per TCP connection, written when the connection ends:

  serve  --listen H:P --cert F --key F --log F --needles F --label L [--forward H:P]
         A TLS server with the given certificate chain (F is the PEM the server sends, leaf first). It does the
         TLS work itself over memory BIOs, so it sees every raw byte the client sent (record by record) and
         every decrypted byte after a handshake. It answers plain HTTP (200 `{"items":[]}`, `/v3/info` with the
         cluster id) so that a client that wrongly trusts it would carry on. With --forward it is a
         TLS-terminating proxy: every complete decrypted request is sent on to H:P over a new TLS connection
         (certificate not checked: it is the attacker) and the answer is returned to the client.
  relay  --listen H:P --upstream H:P --log F --needles F --label L
         A TCP relay to a real server. It cannot decrypt; it records the client's TLS records (type and length)
         and searches the raw client bytes for the needles.

The needles file is {"groups": {group: {name: text}}, "raw_hex": {group: {name: hex}}, "cluster_id": text}. Groups
used by the check: secret (the join token's secret in several encodings), machine (what a joiner knows about
itself), canary (a made-up secret that a control request carries on purpose, to show the detector works),
public (token id and the like). It is read at start and never written anywhere; the saved text has every
needle replaced by [[group.name]].
"""

from __future__ import annotations

import argparse
import json
import re
import signal
import socket
import socketserver
import ssl
import sys
import threading
import time

LOCK = threading.Lock()


def log(path, rec):
    line = json.dumps(rec, sort_keys=True)
    with LOCK, open(path, "a") as f:
        f.write(line + "\n")


def records(buf: bytes):
    """TLS record layer of a byte stream: [(type, payload length)], plus whether the stream ends in the middle of one."""
    out, i = [], 0
    while i + 5 <= len(buf):
        n = int.from_bytes(buf[i + 3:i + 5], "big")
        out.append((buf[i], n))
        i += 5 + n
    return out, i != len(buf)


class Needles:
    def __init__(self, path):
        data = json.load(open(path)) if path else {}
        self.groups = {g: {k: v.encode("latin-1") for k, v in d.items() if v} for g, d in data.get("groups", {}).items()}
        for g, d in data.get("raw_hex", {}).items():
            for k, v in d.items():
                self.groups.setdefault(g, {})[k] = bytes.fromhex(v)
        self.cluster_id = data.get("cluster_id", "")

    def count(self, blob: bytes):
        return {g: {k: blob.count(v) for k, v in d.items() if blob.count(v)} for g, d in self.groups.items()}

    def redact(self, blob: bytes) -> str:
        flat = [(f"{g}.{k}", v) for g, d in self.groups.items() for k, v in d.items()]
        for k, v in sorted(flat, key=lambda kv: -len(kv[1])):
            blob = blob.replace(v, f"[[{k}]]".encode())
        return blob.decode("latin-1")


REQ = re.compile(rb"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS) \S+ HTTP/1\.[01]\r?$", re.M)
AUTH = re.compile(rb"^authorization:", re.M | re.I)
CLEN = re.compile(rb"^content-length:\s*(\d+)", re.M | re.I)


class Serve(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def forward_once(upstream, raw_request: bytes) -> bytes:
    """Send one request to the real server over TLS (no certificate check) and read one complete answer."""
    uh, up = upstream.rsplit(":", 1)
    cctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    cctx.check_hostname = False
    cctx.verify_mode = ssl.CERT_NONE
    with socket.create_connection((uh, int(up)), timeout=5) as s, cctx.wrap_socket(s, server_hostname=None) as t:
        t.settimeout(5)
        t.sendall(raw_request.replace(b"Connection: keep-alive", b"Connection: close"))
        resp = b""
        try:
            while True:
                d = t.recv(65536)
                if not d:
                    break
                resp += d
                head, sep, body = resp.partition(b"\r\n\r\n")
                if sep:
                    m = CLEN.search(head)
                    if m and len(body) >= int(m.group(1)):
                        break
                    if b"transfer-encoding: chunked" in head.lower() and body.endswith(b"0\r\n\r\n"):
                        break
        except (OSError, ssl.SSLError):
            pass
        return resp


def serve(args):
    needles = Needles(args.needles)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(args.cert, args.key)
    sni = threading.local()
    ctx.sni_callback = lambda obj, name, _c: setattr(sni, "name", name)

    class H(socketserver.BaseRequestHandler):
        def handle(self):
            sock = self.request
            sni.name = None
            rec = {"label": args.label, "mode": "serve", "t_open": time.time(), "peer": sock.getpeername()[0],
                   "handshake": "no handshake", "version": None, "sni": None, "end": None, "forwarded": 0}
            inc, out = ssl.MemoryBIO(), ssl.MemoryBIO()
            obj = ctx.wrap_bio(inc, out, server_side=True)
            sock.settimeout(8)
            raw, app, done = bytearray(), bytearray(), False
            raw_at_done, buf = None, b""
            failed = False

            def flush():
                data = out.read()
                if data:
                    try:
                        sock.sendall(data)
                    except OSError:
                        pass

            try:
                while True:
                    try:
                        data = sock.recv(65536)
                    except OSError:
                        rec["end"] = "timeout"
                        break
                    if not data:
                        rec["end"] = "eof"
                        break
                    raw += data
                    inc.write(data)
                    try:
                        if not done:
                            obj.do_handshake()
                            done, raw_at_done = True, len(raw)
                            rec["handshake"], rec["version"] = "ok", obj.version()
                    except ssl.SSLWantReadError:
                        pass
                    except ssl.SSLError as e:
                        rec["handshake"] = f"failed: {getattr(e, 'reason', None) or e}"
                        failed = True
                        flush()
                        break
                    flush()
                    if done:
                        while True:
                            try:
                                chunk = obj.read(65536)
                            except ssl.SSLWantReadError:
                                break
                            except (ssl.SSLZeroReturnError, ssl.SSLError):
                                rec["end"] = "close_notify"
                                break
                            if not chunk:
                                break
                            app += chunk
                            buf += chunk
                        while b"\r\n\r\n" in buf:
                            head, _, rest = buf.partition(b"\r\n\r\n")
                            m = CLEN.search(head)
                            need = int(m.group(1)) if m else 0
                            if len(rest) < need:
                                break
                            request, buf = head + b"\r\n\r\n" + rest[:need], rest[need:]
                            path = head.split(b" ")[1].decode("latin-1") if b" " in head else "/"
                            if args.forward:
                                try:
                                    answer = forward_once(args.forward, request)
                                    rec["forwarded"] += 1
                                except OSError as e:
                                    answer = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n"
                                    rec["forward_error"] = str(e)
                                obj.write(answer)
                            else:
                                body = json.dumps({"cluster_id": needles.cluster_id, "api_version": 3} if path.split("?")[0] == "/v3/info"
                                                  else {"items": []}).encode()
                                obj.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " + str(len(body)).encode()
                                          + b"\r\n\r\n" + body)
                            flush()
                        if rec["end"]:
                            break
                if failed:  # anything the client still sent after the failure
                    sock.settimeout(0.3)
                    try:
                        while True:
                            more = sock.recv(65536)
                            if not more:
                                break
                            raw += more
                    except OSError:
                        pass
            finally:
                recs, partial = records(bytes(raw))
                rec.update({
                    "t_close": time.time(), "sni": getattr(sni, "name", None),
                    "first_hex": bytes(raw[:16]).hex(),
                    "hello": len(raw) >= 6 and raw[0] == 0x16 and raw[5] == 0x01,
                    "raw_rx_total": len(raw), "raw_rx_records": recs, "raw_rx_partial": partial,
                    "raw_rx_at_handshake_done": raw_at_done,
                    "app_bytes": len(app),
                    "request_lines": len(REQ.findall(bytes(app))), "authorization_headers": len(AUTH.findall(bytes(app))),
                    "needles_app": needles.count(bytes(app)), "needles_raw": needles.count(bytes(raw)),
                    "app_text_redacted": needles.redact(bytes(app)[:4096]),
                })
                log(args.log, rec)
                if args.rawlog:
                    log(args.rawlog, {"label": args.label, "t_open": rec["t_open"], "raw_hex": bytes(raw[:16384]).hex(), "app_hex": bytes(app[:16384]).hex()})
                try:
                    sock.close()
                except OSError:
                    pass

    run(args.listen, H)


def relay(args):
    needles = Needles(args.needles)
    uh, up = args.upstream.rsplit(":", 1)

    class H(socketserver.BaseRequestHandler):
        def handle(self):
            c = self.request
            rec = {"label": args.label, "mode": "relay", "t_open": time.time(), "peer": c.getpeername()[0], "upstream_error": None}
            c2s, s2c = bytearray(), [0]
            try:
                u = socket.create_connection((uh, int(up)), timeout=5)
            except OSError as e:
                rec["upstream_error"] = str(e)
                rec.update(t_close=time.time(), c2s_total=0, c2s_records=[], s2c_total=0)
                log(args.log, rec)
                c.close()
                return
            c.settimeout(10)
            u.settimeout(10)

            def pump(src, dst, sink):
                try:
                    while True:
                        d = src.recv(65536)
                        if not d:
                            break
                        if sink is not None:
                            c2s.extend(d)
                        else:
                            s2c[0] += len(d)
                        dst.sendall(d)
                except OSError:
                    pass
                for s in (dst,):
                    try:
                        s.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            t = threading.Thread(target=pump, args=(u, c, None), daemon=True)
            t.start()
            pump(c, u, c2s)
            t.join(6)
            recs, partial = records(bytes(c2s))
            rec.update(t_close=time.time(), c2s_total=len(c2s), c2s_records=recs, c2s_partial=partial, s2c_total=s2c[0],
                       hello=len(c2s) >= 6 and c2s[0] == 0x16 and c2s[5] == 0x01,
                       c2s_after_hello=len(c2s) - (5 + recs[0][1]) if recs else 0,
                       needles_raw=needles.count(bytes(c2s)))
            log(args.log, rec)
            if args.rawlog:
                log(args.rawlog, {"label": args.label, "t_open": rec["t_open"], "raw_hex": bytes(c2s[:16384]).hex(), "app_hex": ""})
            for s in (c, u):
                try:
                    s.close()
                except OSError:
                    pass

    run(args.listen, H)


def run(listen, handler):
    host, port = listen.rsplit(":", 1)
    srv = Serve((host, int(port)), handler)
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=srv.shutdown, daemon=True).start())
    print("listening", listen, flush=True)
    srv.serve_forever(poll_interval=0.05)
    srv.server_close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["serve", "relay"])
    ap.add_argument("--listen", required=True)
    ap.add_argument("--cert")
    ap.add_argument("--key")
    ap.add_argument("--upstream")
    ap.add_argument("--forward")
    ap.add_argument("--log", required=True)
    ap.add_argument("--needles")
    ap.add_argument("--label", default="")
    ap.add_argument("--rawlog", help="side file with the first 16 KiB of each connection's raw and decrypted bytes, hex, for needles known only after the attempt (never committed)")
    args = ap.parse_args()
    {"serve": serve, "relay": relay}[args.mode](args)


if __name__ == "__main__":
    main()
