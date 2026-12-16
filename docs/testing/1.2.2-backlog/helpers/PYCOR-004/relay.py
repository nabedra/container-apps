#!/usr/bin/env python3
"""PYCOR-004: a plain TCP relay that can reset every connection it holds (standard library only).

    relay.py TARGET_HOST TARGET_PORT [--delay-ms N]

Listens on a random loopback port and copies bytes both ways to TARGET_HOST:TARGET_PORT, two threads per connection.
It does not look at the bytes and holds no key: the TLS session stays between the client and the daemon. Every chunk
from the target to the client is delayed by --delay-ms (default 0), which only gives the "answer not yet back" window a
width. The first line it prints is JSON: {"listen": PORT, "control": PORT}. The control port (loopback) takes one line
per connection of the control channel and answers one JSON line:

    stats                         counters: connections opened, open now, busy now, resets done
    reset MIN_BUSY MAX_WAIT       wait until at least MIN_BUSY connections wait for an answer (at most MAX_WAIT
                                  seconds), then reset every open connection (SO_LINGER 0, close: a TCP RST on both
                                  sides) and answer what was done: n_reset, busy_at_reset, open_at_reset, waited,
                                  t_reset (time.time() of the first RST), forced (true when it did not wait enough)
    quit

A connection is "busy" while the last bytes it carried went to the target: a request is in flight and no byte of its
answer has been passed to the client. At a reset, a chunk that was read from either side and not yet passed on is
dropped (counted in "dropped_chunks").
"""

import json
import select
import socket
import struct
import sys
import threading
import time

host, port = sys.argv[1], int(sys.argv[2])
delay = float(sys.argv[sys.argv.index("--delay-ms") + 1]) / 1000.0 if "--delay-ms" in sys.argv else 0.0
LOCK = threading.Lock()
CONNS: dict[int, "Conn"] = {}
COUNT = {"opened": 0, "resets": 0, "reset_conns": 0, "dropped": 0}


class Conn:
    """Both sockets are closed by this connection's own thread (serve), never by the thread that resets: closing a
    socket while another thread is blocked in recv on it does not release the connection on Linux, so no RST is sent."""

    def __init__(self, number: int, client: socket.socket, upstream: socket.socket) -> None:
        self.number, self.client, self.upstream = number, client, upstream
        self.last_dir = "none"
        self.last_down = 0.0
        self.kill = threading.Event()
        self.closed = threading.Event()

    def busy(self) -> bool:
        return self.last_dir == "up"


def pump(conn: Conn, source: socket.socket, sink: socket.socket, up: bool) -> None:
    try:
        while not conn.kill.is_set():
            ready, _, _ = select.select([source], [], [], 0.01)
            if not ready:
                continue
            data = source.recv(65536)
            if not data:
                break
            if up:
                if conn.kill.is_set():  # a reset: what was just read is dropped, not passed on
                    COUNT["dropped"] += 1
                    break
                conn.last_dir = "up"
            else:
                if delay:
                    time.sleep(delay)
                if conn.kill.is_set():  # a reset while the answer is held: it is dropped, the client never gets it
                    COUNT["dropped"] += 1
                    break
                conn.last_dir = "down"
                conn.last_down = time.monotonic()
            sink.sendall(data)
    except (OSError, ValueError):
        pass
    finally:
        if not conn.kill.is_set():
            try:
                sink.shutdown(socket.SHUT_WR)
            except OSError:
                pass


def serve(number: int, client: socket.socket) -> None:
    try:
        upstream = socket.create_connection((host, port), timeout=10)
        upstream.settimeout(None)
        upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        client.close()
        return
    conn = Conn(number, client, upstream)
    with LOCK:
        CONNS[number] = conn
    a = threading.Thread(target=pump, args=(conn, client, upstream, True), daemon=True)
    b = threading.Thread(target=pump, args=(conn, upstream, client, False), daemon=True)
    a.start()
    b.start()
    a.join()
    b.join()
    for sock in (client, upstream):
        if conn.kill.is_set():  # a reset: close with SO_LINGER 0, so that the kernel sends an RST and not a FIN
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            except OSError:
                pass
        try:
            sock.close()
        except OSError:
            pass
    with LOCK:
        CONNS.pop(number, None)
    conn.closed.set()


def accept_loop(server: socket.socket) -> None:
    while True:
        try:
            client, _ = server.accept()
        except OSError:
            return
        with LOCK:
            COUNT["opened"] += 1
            number = COUNT["opened"]
        threading.Thread(target=serve, args=(number, client), daemon=True).start()


def snapshot() -> dict:
    with LOCK:
        conns = list(CONNS.values())
    return {"opened": COUNT["opened"], "open": len(conns), "busy": sum(1 for c in conns if c.busy()),
            "resets": COUNT["resets"], "reset_conns": COUNT["reset_conns"], "dropped": COUNT["dropped"]}


def do_reset(min_busy: int, max_wait: float) -> dict:
    start = time.monotonic()
    while True:
        snap = snapshot()
        if snap["busy"] >= min_busy or time.monotonic() - start >= max_wait:
            break
        time.sleep(0.002)
    with LOCK:
        conns = list(CONNS.values())
    busy = sum(1 for c in conns if c.busy())
    t_reset = time.time()
    opened_before, dropped_before = COUNT["opened"], COUNT["dropped"]
    for conn in conns:
        conn.kill.set()
    sent = sum(1 for conn in conns if conn.closed.wait(2.0))
    with LOCK:
        COUNT["resets"] += 1
        COUNT["reset_conns"] += len(conns)
    return {"n_reset": len(conns), "rst_sent": sent, "busy_at_reset": busy, "open_at_reset": len(conns), "opened_before": opened_before,
            "dropped_chunks": COUNT["dropped"] - dropped_before,
            "waited": round(time.monotonic() - start, 3), "t_reset": t_reset, "t_done": time.time(), "forced": busy < min_busy}


def control(sock: socket.socket) -> None:
    stream = sock.makefile("rw", encoding="utf-8", newline="\n")
    for line in stream:
        words = line.split()
        if not words:
            continue
        if words[0] == "stats":
            answer = snapshot()
        elif words[0] == "reset":
            answer = do_reset(int(words[1]), float(words[2]))
        elif words[0] == "quit":
            stream.write(json.dumps({"bye": True}) + "\n")
            stream.flush()
            sock.close()
            threading.Thread(target=lambda: (time.sleep(0.2), sys.stdout.flush(), __import__("os")._exit(0))).start()
            return
        else:
            answer = {"error": "unknown command"}
        stream.write(json.dumps(answer) + "\n")
        stream.flush()


def main() -> None:
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", 0))
    server.listen(256)
    ctl = socket.socket()
    ctl.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    ctl.bind(("127.0.0.1", 0))
    ctl.listen(4)
    print(json.dumps({"listen": server.getsockname()[1], "control": ctl.getsockname()[1]}), flush=True)
    threading.Thread(target=accept_loop, args=(server,), daemon=True).start()
    while True:
        sock, _ = ctl.accept()
        threading.Thread(target=control, args=(sock,), daemon=True).start()


main()
