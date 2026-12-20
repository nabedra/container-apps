#!/usr/bin/env python3
"""PYCMP-004: a plain TCP relay (standard library only) for the Windows run.

    relay.py LISTEN_PORT TARGET_HOST TARGET_PORT [--seconds N] [--bind ADDRESS]

Listens on 127.0.0.1:LISTEN_PORT inside WSL (WSL's localhost forwarding makes that port reachable as 127.0.0.1 from
Windows) and copies bytes both ways to TARGET_HOST:TARGET_PORT, one thread pair per connection. It does not look at the
bytes, holds no certificate and no key: the TLS session stays between the SDK and the controller. It prints one line per
closed connection (counts only) and stops by itself after N seconds (default 14400).
"""

import socket
import sys
import threading
import time

port, host, target_port = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
seconds = int(sys.argv[sys.argv.index("--seconds") + 1]) if "--seconds" in sys.argv else 14400
bind = sys.argv[sys.argv.index("--bind") + 1] if "--bind" in sys.argv else "127.0.0.1"
LOCK = threading.Lock()
TOTAL = {"connections": 0, "to_target": 0, "to_client": 0}


def pump(source: socket.socket, sink: socket.socket, key: str, box: list) -> None:
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            sink.sendall(data)
            box.append((key, len(data)))
    except OSError:
        pass
    finally:
        try:
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def serve(client: socket.socket) -> None:
    box: list = []
    try:
        upstream = socket.create_connection((host, target_port), timeout=10)
        upstream.settimeout(None)
    except OSError as error:
        print(f"connect to {host}:{target_port} failed: {error}", flush=True)
        client.close()
        return
    a = threading.Thread(target=pump, args=(client, upstream, "to_target", box), daemon=True)
    b = threading.Thread(target=pump, args=(upstream, client, "to_client", box), daemon=True)
    a.start()
    b.start()
    a.join()
    b.join()
    client.close()
    upstream.close()
    with LOCK:
        TOTAL["connections"] += 1
        for key, n in box:
            TOTAL[key] += n


server = socket.socket()
server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
server.bind((bind, port))
server.listen(128)
server.settimeout(1.0)
print(f"relay {bind}:{port} -> {host}:{target_port} for {seconds} s", flush=True)
end = time.monotonic() + seconds
last = 0.0
while time.monotonic() < end:
    try:
        client, _ = server.accept()
    except socket.timeout:
        client = None
    except OSError:
        break
    if client is not None:
        threading.Thread(target=serve, args=(client,), daemon=True).start()
    if time.monotonic() - last > 30:
        last = time.monotonic()
        with LOCK:
            print("closed connections so far:", dict(TOTAL), flush=True)
with LOCK:
    print("relay stops; closed connections:", dict(TOTAL), flush=True)
