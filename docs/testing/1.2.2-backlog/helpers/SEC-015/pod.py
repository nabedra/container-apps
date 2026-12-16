#!/usr/bin/env python3
"""SEC-015 pod program, delivered into the pod with ``files``. Standard library only.

``pod.py serve``  the container's command: a UDP echo server on 5353 (every datagram is sent back unchanged).
``pod.py send``   reads one JSON list on stdin; each item is {dst, port, marker, count, size, gap}. For each
                  item it sends ``count`` datagrams from an unconnected UDP socket with ``sendto``. Datagram i
                  carries ``<marker>|<i>;`` and is padded with ``.`` to ``size`` bytes (the marker is always at
                  the start of the payload, so the first IP fragment of an oversized datagram carries it).
                  Prints one JSON line per item: how many sendto calls returned, the errors, the local address
                  and port the kernel chose.
``pod.py echo``   reads one JSON list on stdin; each item is {dst, port, marker, count, timeout}. Sends
                  ``count`` datagrams, one at a time, waits ``timeout`` seconds for the same bytes back.
                  Prints one JSON line per item with the number of echoes that came back unchanged.
"""
import json
import socket
import sys
import time


def serve():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("0.0.0.0", 5353))
    while True:
        data, peer = s.recvfrom(65535)
        s.sendto(data, peer)


def payload(marker, i, size):
    body = f"{marker}|{i};".encode()
    if size > len(body):
        body += b"." * (size - len(body))
    return body


def send(items):
    for it in items:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sent, errors = 0, []
        for i in range(1, it["count"] + 1):
            try:
                s.sendto(payload(it["marker"], i, it.get("size", 0)), (it["dst"], it["port"]))
                sent += 1
            except OSError as e:
                errors.append(f"{type(e).__name__}: {e}")
            time.sleep(it.get("gap", 0.1))
        print(json.dumps({"dst": it["dst"], "port": it["port"], "marker": it["marker"], "sent": sent,
                          "errors": errors, "local": list(s.getsockname())}, sort_keys=True), flush=True)
        s.close()


def echo(items):
    for it in items:
        ok, errors = 0, []
        for i in range(1, it["count"] + 1):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(it.get("timeout", 2.0))
            data = payload(it["marker"], i, 0)
            try:
                s.sendto(data, (it["dst"], it["port"]))
                got, peer = s.recvfrom(65535)
                if got == data:
                    ok += 1
                else:
                    errors.append(f"reply differs: {got[:60]!r}")
            except OSError as e:
                errors.append(f"{type(e).__name__}: {e}")
            finally:
                s.close()
        print(json.dumps({"dst": it["dst"], "port": it["port"], "marker": it["marker"], "echoed": ok,
                          "of": it["count"], "errors": errors}, sort_keys=True), flush=True)


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "serve":
        serve()
    elif mode == "send":
        send(json.load(sys.stdin))
    elif mode == "echo":
        echo(json.load(sys.stdin))
    else:
        sys.exit("usage: pod.py serve|send|echo")
