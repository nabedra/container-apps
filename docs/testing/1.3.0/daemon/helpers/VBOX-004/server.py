"""Runs in the source. Page, counter and memory exist only in this process and reach a copy only with its RAM.

python3 server.py MIB. It keeps MIB of random bytes resident, and stays busy by rewriting 1 MiB of 16 every 100 ms."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
import time

counter = 41
lock = threading.Lock()
instance = os.urandom(32).hex()
ballast = [os.urandom(1 << 20) for _ in range(int(sys.argv[1]))]
work = bytearray(16 << 20)
rounds = 0
Path("/marker").write_text("origin")


def busy():
    global rounds
    while True:
        part = rounds % 16 << 20
        work[part:part + (1 << 20)] = os.urandom(1 << 20)
        rounds += 1
        time.sleep(.1)


def resident():
    row, = [line for line in Path("/proc/self/status").read_text().splitlines() if line.startswith("VmRSS")]
    return int(row.split()[1]) << 10


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        global counter
        kind = "application/json"
        if self.path == "/":
            kind, value = "text/html", None
        elif self.path.startswith("/add/"):
            with lock:
                counter += int(self.path.split("/")[-1])
                value = counter
        elif self.path == "/state":
            value = [instance, os.getpid(), counter]
        elif self.path == "/resident":
            value = resident()
        elif self.path == "/memory":  # reads every byte, so all of it is resident afterwards
            digest = hashlib.sha256()
            for block in ballast:
                digest.update(block)
            value = [digest.hexdigest(), resident(), rounds]
        else:
            self.send_error(404)
            return
        data = json.dumps(value).encode()
        if value is None:
            data = b'<!doctype html><title>Fork</title><input id="draft" autocomplete="off">'
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


threading.Thread(target=busy, daemon=True).start()
with ThreadingHTTPServer(("127.0.0.1", 17004), Handler) as server:
    print("ready", flush=True)
    server.serve_forever()
