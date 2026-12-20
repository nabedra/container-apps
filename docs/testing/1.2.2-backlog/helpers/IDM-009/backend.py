#!/usr/bin/env python3
"""IDM-009 backend, standard library only (runs in python:3.11-alpine, nothing installed).

Port 8080.
  /__nca_health       200 "ok" (the pod's readiness check).
  /stream             an upgraded connection: the pod answers 101 with the WebSocket handshake headers, then
                      treats the connection as raw bytes in both directions. For every line "c<N>\\n" the
                      client sends it answers "e<N> <pod>\\n"; and once a second, with no request, it sends
                      "s<M> <pod>\\n". The proxy sees an Upgrade request and tunnels the bytes both ways.
  everything else     200 with one JSON line: the app, the pod and the Host header.
"""
import base64
import hashlib
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP = os.environ.get("APP_NAME", "?")
POD = socket.gethostname()
GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def do_GET(self):
        if self.path == "/__nca_health":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path == "/stream" and self.headers.get("Upgrade", "").lower() == "websocket":
            return self.stream()
        body = (json.dumps({"app": APP, "pod": POD, "host": self.headers.get("Host")}) + "\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream(self):
        key = self.headers.get("Sec-WebSocket-Key", "")
        accept = base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        conn = self.connection
        lock = threading.Lock()
        stop = threading.Event()

        def pusher():
            m = 0
            while not stop.wait(1.0):
                m += 1
                try:
                    with lock:
                        conn.sendall(f"s{m} {POD}\n".encode())
                except OSError:
                    return

        threading.Thread(target=pusher, daemon=True).start()
        try:
            while True:
                line = self.rfile.readline()
                if not line:
                    break
                n = line.strip()[1:].decode(errors="replace")
                with lock:
                    conn.sendall(f"e{n} {POD}\n".encode())
        except OSError:
            pass
        finally:
            stop.set()
            self.close_connection = True


if __name__ == "__main__":
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
