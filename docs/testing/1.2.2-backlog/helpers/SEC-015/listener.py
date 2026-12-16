#!/usr/bin/env python3
"""A test UDP listener: ``listener.py PORT LOGFILE [BIND]``. Binds BIND (default 0.0.0.0) and PORT and appends one
JSON line per datagram: time, source address and port, size, and the marker (``SEC015|...;``) if it carries one.
Used in the machine's network namespace (through nsenter) on a port no NCA daemon owns, and in the isolated
reference setup on the port of the real listener. Standard library only."""
import json
import re
import socket
import sys
import time

port, log = int(sys.argv[1]), sys.argv[2]
bind = sys.argv[3] if len(sys.argv) > 3 else "0.0.0.0"
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.bind((bind, port))
print(f"listening {bind}:{port}", flush=True)
mark = re.compile(rb"SEC015\|[^;]*;")
with open(log, "a") as f:
    while True:
        data, src = s.recvfrom(65535)
        m = mark.search(data)
        f.write(json.dumps({"t": time.time(), "src": src[0], "sport": src[1], "size": len(data),
                            "marker": m.group(0).decode("latin-1") if m else None}) + "\n")
        f.flush()
