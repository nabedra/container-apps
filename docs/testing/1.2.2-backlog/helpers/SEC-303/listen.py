#!/usr/bin/env python3
"""The pod of the other tenant (SEC-303): accepts TCP connections on PORT, answers one line and logs
{"t", "peer"} for each accepted connection to stdout."""
import json
import socket
import sys
import threading
import time

port = int(sys.argv[1]) if len(sys.argv) > 1 else 8080
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
srv.bind(("0.0.0.0", port))
srv.listen(64)
print(json.dumps({"listening": port, "t": time.time_ns()}), flush=True)


def serve(c, peer):
    try:
        c.settimeout(2)
        c.sendall(b"sec303-other-tenant\n")
    except OSError:
        pass
    finally:
        c.close()


while True:
    c, peer = srv.accept()
    print(json.dumps({"t": time.time_ns(), "peer": peer[0]}), flush=True)
    threading.Thread(target=serve, args=(c, peer), daemon=True).start()
