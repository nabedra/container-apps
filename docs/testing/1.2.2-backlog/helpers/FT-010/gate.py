#!/usr/bin/env python3
"""FT-010: the two registries that fail on purpose, in front of the fixture registry.

Port 5000 ("error"): while the file /state/error exists, every request for a repository is answered 500;
otherwise it is passed on to the fixture registry. Port 5001 ("auth"): a request that does not carry the
login ft010 with the password of /state/password is answered 401 with a Basic challenge; a right one is
passed on. Usage: gate.py UPSTREAM_HOST:PORT

One JSON line per request on stdout: the time it arrived (Unix seconds), the gate, the client's address,
method, path, the status answered and, for "auth", whether a login was none, right or wrong. No header and
no password is ever written.
"""

import base64
import http.client
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = sys.argv[1]
STATE = "/state"
PASS_ON = ("Content-Type", "Content-Length", "Docker-Content-Digest", "Docker-Distribution-Api-Version", "Etag")


def handler(gate):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def answer(self, status, headers, body, length=None):
            self.send_response(status)
            for name, value in headers:
                self.send_header(name, value)
            if length is None:
                self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def refuse(self, status, code, message, extra=()):
            body = json.dumps({"errors": [{"code": code, "message": message}]}).encode()
            self.answer(status, [("Content-Type", "application/json"),
                                 ("Docker-Distribution-Api-Version", "registry/2.0"), *extra], body)

        def do_GET(self):
            arrived = time.time()
            login = None
            status = 0
            try:
                if gate == "error" and self.path != "/v2/" and os.path.exists(os.path.join(STATE, "error")):
                    status = 500
                    self.refuse(500, "UNKNOWN", "registry error of the fixture")
                    return
                if gate == "auth":
                    with open(os.path.join(STATE, "password")) as f:
                        right = "Basic " + base64.b64encode(f"ft010:{f.read().strip()}".encode()).decode()
                    given = self.headers.get("Authorization")
                    login = "none" if given is None else "right" if given == right else "wrong"
                    if login != "right":
                        status = 401
                        self.refuse(401, "UNAUTHORIZED", "authentication required",
                                    [("WWW-Authenticate", 'Basic realm="ft010"')])
                        return
                up = http.client.HTTPConnection(UPSTREAM, timeout=30)
                accept = self.headers.get_all("Accept") or []
                up.request(self.command, self.path, headers={"Accept": ", ".join(accept)} if accept else {})
                reply = up.getresponse()
                body = reply.read()
                status = reply.status
                headers = [(k, v) for k in PASS_ON if (v := reply.getheader(k)) is not None]
                has_length = any(k == "Content-Length" for k, _ in headers)
                self.answer(status, headers, body, length=True if has_length else None)
                up.close()
            finally:
                print(json.dumps({"t": round(arrived, 3), "gate": gate, "ip": self.client_address[0], "method": self.command,
                                  "path": self.path[:200], "status": status, "login": login}), flush=True)

        do_HEAD = do_GET

    return Handler


if __name__ == "__main__":
    servers = [ThreadingHTTPServer(("0.0.0.0", port), handler(gate)) for gate, port in (("error", 5000), ("auth", 5001))]
    threading.Thread(target=servers[0].serve_forever, daemon=True).start()
    servers[1].serve_forever()
