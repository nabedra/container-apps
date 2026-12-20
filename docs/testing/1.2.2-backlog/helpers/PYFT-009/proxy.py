#!/usr/bin/env python3
"""A byte-for-byte TCP forwarder with a connection log and cuts on command (PYFT-009, live part).

    fwd = Forwarder("m1", ("172.31.246.11", 7400)).start()      # listens on 127.0.0.1:<fwd.port>
    fwd.cut_all("reset")        # TCP RST on every open connection (SO_LINGER 0)      ("fin": an orderly FIN, no TLS close)
    fwd.idle_cut = 8.0          # cut (FIN) a connection when the upstream sent nothing for 8 s; None: never
    fwd.conns                   # one dict per accepted connection (see below)

It does not read TLS: the client's TLS session runs through it to the controller, so the client still verifies the controller's own
certificate. The client is pointed at it inside the process by the address redirect of live_watch.py. Standard library only.

Log of a connection: id, t_open, t_close, up (bytes from the client), down (bytes from the upstream), t_first_down, t_last_down,
ended_by: "client_close", "upstream_close" (FIN), "upstream_reset", "proxy_reset", "proxy_fin", "proxy_idle", "upstream_unreachable".
A connection whose upstream cannot be reached is reset toward the client at once (the SDK sees what it sees for a refused
connection: a failed attempt before any answer).
"""

from __future__ import annotations

import socket
import struct
import threading
import time


class Forwarder:
    def __init__(self, name: str, upstream: tuple[str, int]):
        self.name, self.upstream = name, upstream
        self.idle_cut: float | None = None
        self.conns: list[dict] = []
        self._live: dict[int, tuple[socket.socket, socket.socket | None, dict]] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._l = socket.socket()
        self._l.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._l.bind(("127.0.0.1", 0))
        self._l.listen(128)
        self.port = self._l.getsockname()[1]

    def start(self) -> "Forwarder":
        threading.Thread(target=self._accept, daemon=True, name=f"fwd-{self.name}").start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._l.close()
        except OSError:
            pass
        self.cut_all("fin", reason="proxy_stop")

    def _accept(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._l.accept()
            except OSError:
                return
            with self._lock:
                rec = {"id": len(self.conns) + 1, "t_open": time.time(), "t_close": None, "up": 0, "down": 0, "t_first_down": None,
                       "t_last_down": None, "ended_by": None}
                self.conns.append(rec)
            threading.Thread(target=self._handle, args=(client, rec), daemon=True).start()

    @staticmethod
    def _reset(sock: socket.socket) -> None:
        # SO_LINGER 0 makes close() send an RST. A thread blocked in recv() on the socket holds the connection open past close(),
        # so shutdown(SHUT_RD) (sends nothing on TCP) wakes it first.
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass
        try:
            sock.shutdown(socket.SHUT_RD)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def _end(self, rec: dict, why: str) -> bool:
        """First reason wins; True when this call set it."""
        with self._lock:
            if rec["ended_by"] is None:
                rec["ended_by"], rec["t_close"] = why, time.time()
                return True
            return False

    def _handle(self, client: socket.socket, rec: dict) -> None:
        try:
            upstream = socket.create_connection(self.upstream, timeout=5)
        except OSError as exc:
            self._end(rec, "upstream_unreachable")
            rec["error"] = type(exc).__name__
            self._reset(client)
            return
        upstream.settimeout(None)
        upstream.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        with self._lock:
            self._live[rec["id"]] = (client, upstream, rec)

        def close_both(how: str) -> None:
            for s in (client, upstream):
                if how == "reset" and s is client:
                    self._reset(s)
                    continue
                try:
                    s.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    s.close()
                except OSError:
                    pass
            with self._lock:
                self._live.pop(rec["id"], None)

        def up_pipe() -> None:  # client -> upstream
            try:
                while True:
                    data = client.recv(65536)
                    if not data:
                        if self._end(rec, "client_close"):
                            close_both("fin")
                        return
                    rec["up"] += len(data)
                    upstream.sendall(data)
            except OSError:
                if self._end(rec, "client_close"):
                    close_both("fin")

        threading.Thread(target=up_pipe, daemon=True).start()
        upstream.settimeout(0.25)
        try:
            while True:
                try:
                    data = upstream.recv(65536)
                except socket.timeout:
                    last = rec["t_last_down"] or rec["t_open"]
                    idle = self.idle_cut
                    if idle is not None and time.time() - last >= idle:
                        if self._end(rec, "proxy_idle"):
                            close_both("fin")
                        return
                    if rec["ended_by"] is not None:
                        return
                    continue
                if not data:
                    if self._end(rec, "upstream_close"):
                        close_both("fin")
                    return
                now = time.time()
                rec["down"] += len(data)
                rec["t_first_down"] = rec["t_first_down"] or now
                rec["t_last_down"] = now
                client.sendall(data)
        except OSError as exc:
            reset = isinstance(exc, ConnectionResetError)
            if self._end(rec, "upstream_reset" if reset else "client_close"):
                close_both("reset" if reset else "fin")

    def cut_all(self, how: str, reason: str | None = None) -> int:
        """Cut every open connection: how = "reset" (RST toward the client) or "fin". Returns how many."""
        with self._lock:
            items = list(self._live.values())
        n = 0
        for client, upstream, rec in items:
            if self._end(rec, reason or f"proxy_{how}"):
                n += 1
                for s in (client, upstream):
                    if how == "reset" and s is client:
                        self._reset(s)
                        continue
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    try:
                        s.close()
                    except OSError:
                        pass
                with self._lock:
                    self._live.pop(rec["id"], None)
        return n

    def open_connections(self) -> int:
        with self._lock:
            return len(self._live)
