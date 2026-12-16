#!/usr/bin/env python3
"""A logging HTTP server for COR-006, standard library only.

    sink.py LOG STATUS PORT [CERT KEY]

Answers every request, whatever the method and path, with STATUS (404 for the metadata sink, 200 for the webhook
receiver) and writes one JSON line per request to LOG: the time (UTC, milliseconds), the source address, the method,
the request target exactly as sent, every header in order, and the first 8 KiB of the body. The source address names the
machine: the machines of the fixture are <subnet>.11 to <subnet>.14. With CERT and KEY it serves TLS (the webhook receiver:
the daemon accepts https:// webhook URLs only).
"""
import datetime
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOG, STATUS, PORT = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
CERT, KEY = (sys.argv[4], sys.argv[5]) if len(sys.argv) > 5 else (None, None)
LOCK = threading.Lock()


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def any(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        rec = {
            "t": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z",
            "src": self.client_address[0],
            "method": self.command,
            "target": self.requestline.split(" ")[1] if self.requestline.count(" ") >= 2 else self.path,
            "headers": [[k, v] for k, v in self.headers.items()],
            "body_len": length,
            "body": body[:8192].decode("utf-8", "replace"),
            "status": STATUS,
        }
        with LOCK:
            with open(LOG, "a") as f:
                f.write(json.dumps(rec) + "\n")
        out = b'{"error":"not found"}\n' if STATUS == 404 else b"ok\n"
        self.send_response(STATUS)
        self.send_header("Content-Type", "application/json" if STATUS == 404 else "text/plain")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(out)

    do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = any


if __name__ == "__main__":
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    srv.daemon_threads = True
    if CERT:
        import ssl
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(CERT, KEY)
        srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    print("sink listening", PORT, "status", STATUS, flush=True)
    srv.serve_forever()
