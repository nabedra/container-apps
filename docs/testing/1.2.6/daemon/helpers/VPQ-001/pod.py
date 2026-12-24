"""VPQ-001 (6), inside a pod. `serve`: an echo on port 8080. `send ADDRESS LOG`: one connection, never made
again, a numbered message every 100 ms, a line in LOG for each message sent (s) and come back (r) and for
whatever ends the connection (x). It stops sending when /tmp/stop appears and waits 30 s for what is out."""
import os
import socket
import sys
import threading
import time


def serve():
    listener = socket.create_server(("0.0.0.0", 8080), backlog=64)

    def echo(peer):
        with peer:
            while data := peer.recv(65536):
                peer.sendall(data)

    while True:
        threading.Thread(target=echo, args=(listener.accept()[0],), daemon=True).start()


def send(address, path):
    log = open(path, "w", buffering=1)
    lock = threading.Lock()

    def note(*words):
        with lock:
            log.write(" ".join(map(str, words)) + "\n")

    peer = socket.create_connection((address, 8080), timeout=10)
    peer.settimeout(None)
    note("open", peer.getsockname()[1], round(time.time(), 4))
    state = {"sent": 0, "back": 0, "dead": False}

    def receive():
        rest = b""
        try:
            while data := peer.recv(65536):
                *lines, rest = (rest + data).split(b"\n")
                for line in lines:
                    state["back"] += 1
                    note("r", int(line), round(time.time(), 4))
            note("x", "closed-by-peer", round(time.time(), 4))
        except (OSError, ValueError) as e:
            note("x", type(e).__name__, round(time.time(), 4))
        state["dead"] = True

    threading.Thread(target=receive, daemon=True).start()
    due = time.monotonic()
    while not state["dead"] and not os.path.exists("/tmp/stop"):
        state["sent"] += 1
        note("s", state["sent"], round(time.time(), 4))
        try:
            peer.sendall(b"%d\n" % state["sent"])
        except OSError as e:
            note("x", type(e).__name__, round(time.time(), 4))
            break
        due += 0.1
        time.sleep(max(0.0, due - time.monotonic()))
    deadline = time.monotonic() + 30
    while state["back"] < state["sent"] and not state["dead"] and time.monotonic() < deadline:
        time.sleep(0.1)
    note("end", state["sent"], state["back"], "dead" if state["dead"] else "open", round(time.time(), 4))


if sys.argv[1] == "serve":
    serve()
else:
    send(sys.argv[2], sys.argv[3])
