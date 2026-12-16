#!/usr/bin/env python3
"""A unix-socket proxy between `nca` (run with NCA_SOCKET=<socket>, no current context) and a controller's TLS port.

Two jobs, both outside the product:

* Small pages. A GET of a list route that carries no `limit` gets `limit=<page-size>` added (`--machines-page-size`
  for /v3/machines), and so does the `POST /v3/usage:costs` read. `nca` never sends a limit itself, so with 23 items
  and the default page size of 100 it would read one page. Every request and answer is logged (one JSON line each:
  method, path, status, number of items, whether a next page token came back).
* A cut stream. With `--cut-after N` a streaming answer (NDJSON) is relayed as HTTP chunks and the connection is
  closed after N body bytes without the final chunk, in the middle of a line when N says so, which is what a broken
  connection looks like to the client.

The proxy speaks HTTPS to the controller with the admin API key and the cluster CA. Nothing else is changed: no
header, body, status or route.
"""
from __future__ import annotations

import argparse
import http.client
import http.server
import json
import os
import re
import socketserver
import ssl
import sys
import threading
import time

LIST_ROUTES = [
    re.compile(p) for p in (
        r"^/v3/machines$", r"^/v3/apps$", r"^/v3/apps/[^/]+/(pods|history|sources)$", r"^/v3/jobs$", r"^/v3/runs$",
        r"^/v3/tokens$", r"^/v3/secrets$", r"^/v3/certificates$", r"^/v3/volumes$", r"^/v3/usage$", r"^/v3/webhooks$",
        r"^/v3/webhooks/[^/]+/deliveries$", r"^/v3/events$", r"^/v3/usage:costs$",
    )
]


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    allow_reuse_address = True


def make_handler(cfg):
    ctx = ssl.create_default_context(cafile=cfg.ca)
    key = open(cfg.key_file).read().strip()
    log_lock = threading.Lock()
    cut_done = {"n": 0}

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def address_string(self):
            return "unix"

        def log_message(self, *a):
            pass

        def _log(self, rec):
            with log_lock, open(cfg.log, "a") as f:
                f.write(json.dumps(rec) + "\n")

        def _forward(self):
            raw_path = self.path
            path, _, query = raw_path.partition("?")
            is_list = any(r.match(path) for r in LIST_ROUTES)
            params = [p for p in query.split("&") if p]
            has_limit = any(p.startswith("limit=") for p in params)
            if is_list and not has_limit and self.command in ("GET", "POST") and "follow=true" not in params:
                size = cfg.machines_page_size if path == "/v3/machines" else cfg.page_size
                params.append(f"limit={size}")
            new_path = path + ("?" + "&".join(params) if params else "")
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else None
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "connection", "content-length", "authorization", "transfer-encoding")}
            headers["Authorization"] = f"Bearer {key}"
            conn = http.client.HTTPSConnection(cfg.host, cfg.port, context=ctx, timeout=120)
            try:
                conn.request(self.command, new_path, body=body, headers=headers)
                resp = conn.getresponse()
            except OSError as e:
                self._log({"method": self.command, "path": new_path, "error": str(e)})
                self.send_error(502)
                return
            ctype = resp.getheader("Content-Type") or ""
            streaming = "ndjson" in ctype or (resp.getheader("Transfer-Encoding") or "").lower() == "chunked"
            self.send_response_only(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "content-length", "connection", "date", "server"):
                    continue
                self.send_header(k, v)
            if not streaming:
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                rec = {"method": self.command, "path": new_path, "status": resp.status, "bytes": len(data)}
                try:
                    doc = json.loads(data)
                    if isinstance(doc, dict) and isinstance(doc.get("items"), list):
                        rec["items"] = len(doc["items"])
                        rec["next"] = bool(doc.get("next_page_token"))
                except ValueError:
                    pass
                self._log(rec)
                conn.close()
                return
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            sent = 0
            cut = False
            try:
                while True:
                    chunk = resp.read1(4096)
                    if not chunk:
                        break
                    if cfg.cut_after is not None and cut_done["n"] == 0 and sent + len(chunk) >= cfg.cut_after:
                        chunk = chunk[: cfg.cut_after - sent]
                        if chunk:
                            self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                            self.wfile.flush()
                        sent += len(chunk)
                        cut = True
                        cut_done["n"] += 1
                        break
                    self.wfile.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
                    self.wfile.flush()
                    sent += len(chunk)
                if not cut:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            self._log({"method": self.command, "path": new_path, "status": resp.status, "stream_bytes": sent, "cut": cut})
            if cut:
                self.close_connection = True
                try:
                    self.connection.shutdown(2)
                except OSError:
                    pass
            conn.close()

        do_GET = do_POST = do_PUT = do_DELETE = _forward

    return H


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--listen", required=True)
    ap.add_argument("--host", required=True)
    ap.add_argument("--port", type=int, default=7400)
    ap.add_argument("--ca", required=True)
    ap.add_argument("--key-file", required=True, help="file holding the API key (0600)")
    ap.add_argument("--log", required=True)
    ap.add_argument("--page-size", type=int, default=7)
    ap.add_argument("--machines-page-size", type=int, default=2)
    ap.add_argument("--cut-after", type=int)
    cfg = ap.parse_args()
    if os.path.exists(cfg.listen):
        os.unlink(cfg.listen)
    srv = Server(cfg.listen, make_handler(cfg))
    os.chmod(cfg.listen, 0o600)
    print("ready", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
