#!/usr/bin/env python3
"""Asks every control socket of the ingress of one machine container (by its PID on this host) what it answers without
becoming its daemon: the hello and the activity. Prints the frames. Run as root."""
import glob
import json
import socket
import struct
import sys


def read(s):
    def exactly(n):
        data = b""
        while len(data) < n:
            part = s.recv(n - len(data))
            if not part:
                raise EOFError
            data += part
        return data
    return exactly(struct.unpack(">I", exactly(4))[0]).decode()


for path in sorted(glob.glob(f"/proc/{sys.argv[1]}/root/run/nca-ingress/*.sock")):
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(10)
    s.connect(path)
    print(path.rsplit("/", 1)[1], read(s))
    ask = json.dumps({"ask": {"id": 1, "request": "activity"}}).encode()
    s.sendall(struct.pack(">I", len(ask)) + ask)
    print(path.rsplit("/", 1)[1], read(s))
