#!/usr/bin/env python3
"""PYFT-007: a gate that workloads of the live cluster poll, so that a condition becomes true at an instant the check chooses.

A pod or a job run fetches ``http://<gateway>:<port>/<name>`` every 0.2 s (busybox ``wget``) and goes on only when it answers 200. The check
opens the gate ``<name>`` at the instant it wants (10.0 s after it started the wait). ``Gate.opened[name]`` is the wall-clock time at which
the gate began to answer 200 and ``Gate.hits[name]`` every request it got (time, address). Standard library only.
"""
from __future__ import annotations

import http.server
import os
import threading
import time


class Gate:
    def __init__(self, host: str = "0.0.0.0") -> None:
        self.open_names: set[str] = set()
        self.opened: dict[str, float] = {}
        self.hits: dict[str, list[tuple[float, str]]] = {}
        self.lock = threading.Lock()
        gate = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                name = self.path.strip("/")
                with gate.lock:
                    gate.hits.setdefault(name, []).append((time.time(), self.client_address[0]))
                    is_open = name in gate.open_names
                body = b"go\n" if is_open else b"wait\n"
                self.send_response(200 if is_open else 404)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        self.server = http.server.ThreadingHTTPServer((host, 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def url(self, name: str) -> str:
        subnet = os.environ["LIVE_SUBNET_PREFIX"]
        return f"http://{subnet}.1:{self.port}/{name}"

    def open(self, name: str) -> float:
        with self.lock:
            self.open_names.add(name)
            now = time.time()
            self.opened[name] = now
        return now

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
