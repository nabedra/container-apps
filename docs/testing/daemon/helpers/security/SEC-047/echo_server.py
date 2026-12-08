#!/usr/bin/env python3
"""Ordinary TCP echo server with metadata-only receipt log for the fixture."""
import json
import socket
import time

server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind(("0.0.0.0", 18081))
server.listen(64)
while True:
    conn, _ = server.accept()
    with conn:
        conn.settimeout(2)
        try:
            data = b""
            while b"\n" not in data and len(data) < 4096:
                part = conn.recv(4096 - len(data))
                if not part:
                    break
                data += part
            marker = data.decode("ascii").rstrip("\n")
            if not marker.startswith("SEC047-"):
                continue
            with open("/tmp/sec047-receipts.jsonl", "a", encoding="utf-8") as out:
                out.write(json.dumps({"marker": marker, "monotonic_ns": time.monotonic_ns(),
                                      "utc_ns": time.time_ns()}, separators=(",", ":")) + "\n")
            conn.sendall(data)
        except (OSError, UnicodeDecodeError):
            continue
