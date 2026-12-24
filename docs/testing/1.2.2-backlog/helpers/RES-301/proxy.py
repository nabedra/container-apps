#!/usr/bin/env python3
"""The "runtime that delays container removal": a unix-socket proxy between the daemon and the machine's Docker.

The daemon is pointed at ``/run/res301/docker.sock`` (``docker_socket`` of ``/etc/nca/config.json``) and opens one
connection per request. While ``/run/res301/delay`` holds a number of seconds, a ``DELETE .../containers/...`` request
is held that long before it is forwarded to ``/run/docker.sock``. Everything else passes at once. Every held request
is written to ``/var/log/res301-proxy.log`` as ``<epoch seconds> <delay> <method> <path>``.
"""
import os
import socket
import threading
import time

LISTEN, UPSTREAM = "/run/res301/docker.sock", "/run/docker.sock"
DELAY_FILE, LOG = "/run/res301/delay", "/var/log/res301-proxy.log"


def delay_now():
    try:
        with open(DELAY_FILE) as f:
            return float(f.read().strip() or 0)
    except (OSError, ValueError):
        return 0.0


def pump(a, b):
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        try:
            b.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def serve(client):
    head = b""
    while b"\r\n" not in head:
        data = client.recv(65536)
        if not data:
            client.close()
            return
        head += data
    method, path = head.split(b"\r\n", 1)[0].decode(errors="replace").split(" ")[:2]
    if method == "DELETE" and "/containers/" in path:
        delay = delay_now()
        if delay:
            with open(LOG, "a") as f:
                f.write(f"{time.time():.3f} {delay} {method} {path}\n")
            time.sleep(delay)
    upstream = socket.socket(socket.AF_UNIX)
    upstream.connect(UPSTREAM)
    upstream.sendall(head)
    other = threading.Thread(target=pump, args=(client, upstream), daemon=True)
    other.start()
    pump(upstream, client)
    other.join(timeout=60)
    upstream.close()
    client.close()


def main():
    os.makedirs("/run/res301", exist_ok=True)
    if os.path.exists(LISTEN):
        os.unlink(LISTEN)
    server = socket.socket(socket.AF_UNIX)
    server.bind(LISTEN)
    os.chmod(LISTEN, 0o660)
    server.listen(512)
    while True:
        client, _ = server.accept()
        threading.Thread(target=serve, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
