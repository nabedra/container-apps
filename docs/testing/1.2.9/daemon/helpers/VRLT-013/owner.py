"""The independent writer. Its exclusive OS lock is held for the life of the database server."""
import fcntl
import http.server
import json
import secrets
import sqlite3
import sys
import time
from pathlib import Path

address, directory = sys.argv[1:]
root = Path(directory)
lock = (root / "writer.lock").open("a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(73)
db = sqlite3.connect(root / "records.sqlite")
db.execute("PRAGMA journal_mode=WAL")
db.execute("PRAGMA synchronous=FULL")
db.execute("CREATE TABLE IF NOT EXISTS authority (owner TEXT PRIMARY KEY, started REAL)")
db.execute("CREATE TABLE IF NOT EXISTS writes (key TEXT PRIMARY KEY, value TEXT, owner TEXT, path TEXT, at REAL)")
writer = secrets.token_hex(16)
with db:
    db.execute("INSERT INTO authority VALUES (?, ?)", (writer, time.time()))
    db.executemany("INSERT INTO writes VALUES (?, ?, ?, ?, ?)", [
        (f"seed-{i}", f"original-{i}", writer, "seed", time.time()) for i in range(10)
    ])


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        origin = self.headers.get("X-Migration-Path")
        if self.path == "/health":
            row = db.execute("SELECT value FROM writes WHERE key='seed-0'").fetchone()
            result = {"owner": writer, "seed": row[0]}
        elif self.path.startswith("/record/") and origin in ("small", "resilient"):
            key = self.path.removeprefix("/record/")
            if not key.isdecimal():
                self.send_error(400)
                return
            value = "record-" + key
            with db:
                db.execute("INSERT INTO writes VALUES (?, ?, ?, ?, ?)", (key, value, writer, origin, time.time()))
            result = {"owner": writer, "key": key, "value": value}
        else:
            self.send_error(404)
            return
        payload = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


# One synchronous process and one connection serialize all durable mutations.
class OwnerServer(http.server.HTTPServer):
    request_queue_size = 128


OwnerServer((address, 18080), Handler).serve_forever()
