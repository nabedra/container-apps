#!/usr/bin/env python3
"""Ordinary TCP, UDP, HTTP, WebSocket and event-stream endpoints for the live fixture."""

import base64
import hashlib
import http.server
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import threading
import time


PORTS = (5432, 6379, 40000, 9099)
BLOCKED = Path("/tmp/fixture-not-ready")
MARKER = os.environ.get("FIXTURE_MARKER", "outside")


def callback(source):
    with socket.create_connection((source, 9099), timeout=1.5) as conn:
        conn.sendall(b"hello\n")
        return json.loads(conn.makefile("rb").readline())["ack"]


def address(peer, message):
    return {"peer": peer, "callback": callback(peer) if message == b"callback\n" else None, "ack": True}


class Echo(socketserver.StreamRequestHandler):
    def handle(self):
        self.request.settimeout(8)
        line = self.rfile.readline(512)
        if line.startswith(b"hash "):
            expected = int(line.split()[1])
            assert 0 < expected <= 256 * 1024**2
            checksum = hashlib.sha256()
            remaining = expected
            while remaining:
                data = self.rfile.read(min(remaining, 1024 * 1024))
                if not data:
                    return
                checksum.update(data)
                remaining -= len(data)
            self.wfile.write(json.dumps({"bytes": expected, "sha256": checksum.hexdigest()}).encode() + b"\n")
        else:
            peer = self.client_address[0]
            self.wfile.write(json.dumps(address(peer, line)).encode() + b"\n")


class UDP(socketserver.BaseRequestHandler):
    def handle(self):
        message, sock = self.request
        if message in (b"hello\n", b"callback\n"):
            message = json.dumps(address(self.client_address[0], message)).encode()
        sock.sendto(message, self.client_address)


class TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class UDPServer(socketserver.ThreadingUDPServer):
    allow_reuse_address = True
    daemon_threads = True


def read_ws_frame(stream):
    head = stream.read(2)
    if not head:
        return None
    opcode, field = head
    size = field & 127
    if size == 126:
        size = struct.unpack("!H", stream.read(2))[0]
    if size > 65535:
        return None
    key = stream.read(4) if field & 128 else None
    payload = stream.read(size)
    if key:
        payload = bytes(byte ^ key[i % 4] for i, byte in enumerate(payload))
    return opcode & 15, payload


def write_ws_frame(stream, opcode, payload, mask=None):
    field = len(payload)
    prefix = bytes([0x80 | opcode])
    masked = 128 if mask else 0
    if field < 126:
        prefix += bytes([masked | field])
    else:
        prefix += bytes([masked | 126]) + struct.pack("!H", field)
    if mask:
        prefix += mask
        payload = bytes(byte ^ mask[i % 4] for i, byte in enumerate(payload))
    stream.write(prefix + payload)
    stream.flush()


class HTTP(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        if self.path == "/ws" and self.headers.get("Upgrade", "").lower() == "websocket":
            self.websocket()
        elif self.path == "/sse":
            self.events()
        else:
            report = {"backend": MARKER, "hostname": socket.gethostname(), "path": self.path,
                      "peer": self.client_address[0], "forwarded_for": self.headers.get("X-Forwarded-For"),
                      "forwarded_proto": self.headers.get("X-Forwarded-Proto")}
            payload = json.dumps(report).encode()
            self.send_response(503 if self.path == "/ready" and BLOCKED.exists() else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    def websocket(self):
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        accept = base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.close_connection = True
        while frame := read_ws_frame(self.rfile):
            opcode, payload = frame
            if opcode == 8:
                return
            write_ws_frame(self.wfile, opcode, payload)

    def events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        for sequence in range(60):
            data = json.dumps({"sequence": sequence, "written_ns": time.time_ns()})
            self.wfile.write(f"data: {data}\n\n".encode())
            self.wfile.flush()
            time.sleep(1)


def run():
    if os.environ.get("FIXTURE_UNREADY") == "1":
        BLOCKED.touch()
    servers = [TCPServer(("0.0.0.0", port), Echo) for port in PORTS]
    servers.append(UDPServer(("0.0.0.0", 5353), UDP))
    servers.extend(http.server.ThreadingHTTPServer(("0.0.0.0", port), HTTP) for port in (80, 8080))
    for service in servers:
        threading.Thread(target=service.serve_forever, daemon=True).start()
    print("fixture server listening", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    run()
