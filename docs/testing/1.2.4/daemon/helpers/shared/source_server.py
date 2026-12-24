#!/usr/bin/env python3
"""HTTPS release source of the update checks. Runs inside the source container.

Control files in /state/ctl are read at every request, so a change takes effect at the next one:
  serve     name of the directory under /state/releases that is served
  rate      bytes per second of every answer body, 0 or absent for no limit
  redirect  base URL; when present every request is answered 302 to <base>/<name>

/state/access.log gets two JSON lines per request: phase "start" (when the request arrived) and
phase "end" (bytes sent, whether the whole body went out). Times are Unix seconds.
"""
import datetime
import http.server
import json
import os
import pathlib
import socket
import ssl
import threading
import time

STATE = pathlib.Path("/state")
LOCK = threading.Lock()
COUNTER = [0]


def control(name, default=""):
    try:
        return (STATE / "ctl" / name).read_text().strip()
    except FileNotFoundError:
        return default


def record(**entry):
    now = time.time()
    entry = {"t": round(now, 3), "iso": datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
             .isoformat(timespec="milliseconds"), **entry}
    with LOCK, open(STATE / "access.log", "a") as log:
        log.write(json.dumps(entry) + "\n")


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, *args):
        pass

    def do_GET(self):
        with LOCK:
            COUNTER[0] += 1
            number = COUNTER[0]
        name = self.path.split("?")[0].lstrip("/")
        served = control("serve")
        base = control("redirect")
        rate = int(control("rate", "0") or 0)
        status, headers, source = 404, {}, None
        if base:
            status, headers = 302, {"Location": f"{base.rstrip('/')}/{name}"}
        elif served and name and "/" not in name and name not in (".", ".."):
            path = STATE / "releases" / served / name
            if path.is_file():
                status, source = 200, open(path, "rb")
        size = os.fstat(source.fileno()).st_size if source else 0
        entry = dict(request=number, client=self.client_address[0], path=self.path, status=status,
                     served=served, size=size, rate=rate,
                     agent=self.headers.get("User-Agent", ""))
        record(phase="start", **entry)
        sent, complete, began = 0, False, time.monotonic()
        try:
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(size))
            self.end_headers()
            if source:
                chunk = min(65536, max(1, rate // 20)) if rate else 65536
                while data := source.read(chunk):
                    self.wfile.write(data)
                    sent += len(data)
                    if rate:
                        ahead = sent / rate - (time.monotonic() - began)
                        if ahead > 0:
                            time.sleep(ahead)
                self.wfile.flush()
            complete = sent == size
        except (OSError, ssl.SSLError):
            self.close_connection = True
        finally:
            if source:
                source.close()
            record(phase="end", **entry, sent=sent, complete=complete,
                   seconds=round(time.monotonic() - began, 3))


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        record(phase="error", client=client_address[0])


def main():
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/pki/server.crt", "/pki/server.key")
    server = Server(("0.0.0.0", 8443), Handler)
    # The handshake happens in the request's own thread, not in the accept loop.
    server.socket = context.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    record(phase="listening")
    server.serve_forever()


if __name__ == "__main__":
    main()
