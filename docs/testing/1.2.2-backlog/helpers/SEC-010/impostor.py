#!/usr/bin/env python3
"""Impostor servers of the SEC-010 check (standard library only). Three modes, one JSON line per TCP
connection, written when the connection ends:

  serve  --listen H:P --cert F --key F --log F --needles F --label L
         A TLS 1.2/1.3 server with the given certificate. It does the TLS work itself over memory BIOs so it
         sees the raw bytes of the TCP stream (every byte the client sent, record by record) and every
         decrypted byte after the handshake. It answers plain HTTP (200 `{"items":[]}`, `/v3/info` with the
         cluster id) so that a client that wrongly trusts it would carry on. Needles are searched in the
         decrypted bytes and in the raw bytes; the saved text has every needle replaced by [[name]].
  relay  --listen H:P --upstream H:P --log F --label L
         A TCP relay to a real server. It cannot decrypt; it records the client's TLS records (type and
         length) so that a client that stopped after the server's certificate can be told from one that
         sent a Finished message and a request.
  proxy  --listen H:P --log F
         Records the first bytes of each connection and answers 502 (a stand-in for an HTTP proxy).

The needles file is {"secret": {name: text}, "secret_raw_hex": hex, "public": {name: text}, "cluster_id": text}.
It is read at start and never written anywhere.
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
        self.secret = {k: v.encode("latin-1") for k, v in data.get("secret", {}).items() if v}
        if data.get("secret_raw_hex"):
            self.secret["secret_raw"] = bytes.fromhex(data["secret_raw_hex"])
        self.public = {k: v.encode("latin-1") for k, v in data.get("public", {}).items() if v}
        self.cluster_id = data.get("cluster_id", "")

    def count(self, blob: bytes):
        return ({k: blob.count(v) for k, v in self.secret.items()}, {k: blob.count(v) for k, v in self.public.items()})

    def redact(self, blob: bytes) -> str:
        for k, v in sorted({**self.secret, **self.public}.items(), key=lambda kv: -len(kv[1])):
            blob = blob.replace(v, f"[[{k}]]".encode())
        return blob.decode("latin-1")


REQ = re.compile(rb"^(GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS) \S+ HTTP/1\.[01]\r?$", re.M)
AUTH = re.compile(rb"^authorization:", re.M | re.I)


class Serve(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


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
                   "handshake": "no handshake", "version": None, "sni": None, "end": None}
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
                            head, _, buf = buf.partition(b"\r\n\r\n")
                            path = head.split(b" ")[1].decode("latin-1") if b" " in head else "/"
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
                sec, pub = needles.count(bytes(app))
                rsec, rpub = needles.count(bytes(raw))
                rec.update({
                    "t_close": time.time(), "sni": getattr(sni, "name", None),
                    "first_hex": bytes(raw[:16]).hex(),
                    "hello": len(raw) >= 6 and raw[0] == 0x16 and raw[5] == 0x01,
                    "raw_rx_total": len(raw), "raw_rx_records": recs, "raw_rx_partial": partial,
                    "raw_rx_at_handshake_done": raw_at_done,
                    "raw_rx_after_first_record_hex": bytes(raw[5 + recs[0][1]:][:512]).hex() if recs else "",
                    "app_bytes": len(app),
                    "request_lines": len(REQ.findall(bytes(app))), "authorization_headers": len(AUTH.findall(bytes(app))),
                    "needles_app_secret": sec, "needles_app_public": pub,
                    "needles_raw_secret": rsec, "needles_raw_public": rpub,
                    "app_text_redacted": needles.redact(bytes(app)[:4096]),
                })
                log(args.log, rec)
                try:
                    sock.close()
                except OSError:
                    pass

    run(args.listen, H)


def relay(args):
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
                       c2s_after_hello=len(c2s) - (5 + recs[0][1]) if recs else 0)
            log(args.log, rec)
            for s in (c, u):
                try:
                    s.close()
                except OSError:
                    pass

    run(args.listen, H)


def proxy(args):
    class H(socketserver.BaseRequestHandler):
        def handle(self):
            c = self.request
            c.settimeout(1.0)
            data = b""
            try:
                while b"\r\n\r\n" not in data and len(data) < 65536:
                    d = c.recv(65536)
                    if not d:
                        break
                    data += d
                c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            log(args.log, {"mode": "proxy", "t_open": time.time(), "peer": c.getpeername()[0], "first": data[:120].decode("latin-1")})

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
    ap.add_argument("mode", choices=["serve", "relay", "proxy"])
    ap.add_argument("--listen", required=True)
    ap.add_argument("--cert")
    ap.add_argument("--key")
    ap.add_argument("--upstream")
    ap.add_argument("--log", required=True)
    ap.add_argument("--needles")
    ap.add_argument("--label", default="")
    args = ap.parse_args()
    {"serve": serve, "relay": relay, "proxy": proxy}[args.mode](args)


if __name__ == "__main__":
    main()
