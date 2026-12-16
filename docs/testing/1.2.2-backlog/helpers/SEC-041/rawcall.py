#!/usr/bin/env python3
"""Runs inside a machine container as root: POST /v3/local/backup straight to the daemon's socket,
without the CLI, so that the daemon's own refusal of an existing target is seen.

    rawcall.py PATH
"""
import json
import socket
import sys

body = json.dumps({"path": sys.argv[1]})
s = socket.socket(socket.AF_UNIX)
s.connect("/run/nca/nca.sock")
s.sendall(("POST /v3/local/backup HTTP/1.1\r\nHost: x\r\nX-NCA-API-Version: 3\r\nContent-Type: application/json\r\n"
           f"Connection: close\r\nContent-Length: {len(body)}\r\n\r\n{body}").encode())
data = b""
while True:
    c = s.recv(65536)
    if not c:
        break
    data += c
head, _, rest = data.partition(b"\r\n\r\n")
print(head.split(b"\r\n")[0].decode(), rest[:200].decode(errors="replace"))
