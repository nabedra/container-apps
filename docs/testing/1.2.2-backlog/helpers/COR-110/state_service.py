#!/usr/bin/env python3
"""COR-110 state service (host side, read-only). The driver runs in the client container and cannot open the controllers' databases, so
it asks this service for the webhook tables of the three controllers.

    state_service.py BIND PORT          needs LIVE_PREFIX; GET /state?prefix=c110-s05-  ->  {"m1": {...}, "m2": {...}, "m4": {...}}

Each answer is one `sqlite3 -readonly` query per controller (docker exec into the machine container) of the rows of `webhook_cursor`,
`webhook_claim`, `webhook_delivery`, `webhook_dead_letter` and of the webhook rows of `resource` whose name starts with the prefix,
plus the highest event id. Rows carry no secret: a claim holds a revision, a cursor, an event id and a Raft index.
"""
import http.server
import json
import os
import re
import subprocess
import sys
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

PREFIX = os.environ["LIVE_PREFIX"]
CONTROLLERS = ["m1", "m2", "m4"]
DB = "/var/lib/nca/state.db"


def query(like):
    def rows(cols, table, col, extra=""):
        obj = ", ".join(f"'{c}', {c}" for c in cols)
        return (f"json((SELECT COALESCE(json_group_array(json_object({obj})), '[]') FROM {table} "
                f"WHERE {col} LIKE '{like}%'{extra}))")
    return ("SELECT json_object('head', (SELECT COALESCE(MAX(seq), 0) FROM event), "
            f"'cursor', {rows(['webhook', 'seq'], 'webhook_cursor', 'webhook')}, "
            f"'claim', {rows(['webhook', 'term', 'revision', 'cursor', 'event', 'token'], 'webhook_claim', 'webhook')}, "
            f"'delivery', {rows(['webhook', 'event_seq', 'attempts', 'state', 'last_attempt_at', 'message'], 'webhook_delivery', 'webhook')}, "
            f"'dead', {rows(['webhook', 'seq', 'attempts'], 'webhook_dead_letter', 'webhook')}, "
            f"'resource', {rows(['name', 'version', 'generation'], 'resource', 'name', ' AND kind = ' + chr(39) + 'webhook' + chr(39))});")


def read(machine, like):
    r = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "sqlite3", "-readonly", DB, query(like)],
                       capture_output=True, text=True, timeout=60)
    if r.returncode:
        return {"error": r.stderr.strip()[:200]}
    return json.loads(r.stdout)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        url = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(url.query)
        like = qs.get("prefix", [""])[0]
        if url.path != "/state" or not re.fullmatch(r"[a-z0-9-]{1,40}", like):
            self.send_response(400)
            self.end_headers()
            return
        with ThreadPoolExecutor(3) as ex:
            res = dict(zip(CONTROLLERS, ex.map(lambda m: read(m, like), CONTROLLERS)))
        body = json.dumps(res).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: ANN002
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer((sys.argv[1], int(sys.argv[2])), Handler).serve_forever()
