#!/usr/bin/env python3
"""A registry that cannot answer the daemon's own platform lookup. Usage: slowproxy.py UPSTREAM_HOST:PORT

Listens on port 5000 and forwards to the fixture registry. Docker (``User-Agent: docker/...``) is served as usual, so
resolving and pulling work. A request from anything else for a manifest or a blob is never answered: the connection is
held until the caller closes it. ``GET /v2/`` is answered for everyone, and a TLS hello is closed at once (this
registry speaks plain HTTP). Every request and what was done with it is printed.
"""
import http.client
import http.server
import socket
import sys
import time

UPSTREAM = sys.argv[1]


def log(text):
    print(f"{time.time():.3f} {text}", flush=True)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        try:
            first = self.connection.recv(1, socket.MSG_PEEK)
        except OSError:
            first = b""
        if not first or first == b"\x16":
            if first:
                log(f"CLOSED a TLS hello from {self.client_address[0]}")
            self.close_connection = True
            return
        super().handle_one_request()

    def do_GET(self):
        agent = self.headers.get("User-Agent", "")
        who = f"{self.command} {self.path} from {self.client_address[0]} agent {agent[:40]!r}"
        if not agent.startswith(("docker/", "containerd/")) and self.path != "/v2/":
            log(f"HANG {who}")
            started = time.time()
            try:
                self.connection.settimeout(600)
                self.connection.recv(1)
            except OSError:
                pass
            log(f"HANG ended: the caller closed after {time.time() - started:.2f} s")
            self.close_connection = True
            return
        upstream = http.client.HTTPConnection(UPSTREAM, timeout=60)
        upstream.putrequest(self.command, self.path, skip_host=True, skip_accept_encoding=True)
        for k, v in self.headers.items():  # one header line each: Docker sends several Accept lines
            if k.lower() != "connection":
                upstream.putheader(k, v)
        upstream.endheaders()
        answer = upstream.getresponse()
        body = answer.read()
        self.send_response_only(answer.status)
        for k, v in answer.getheaders():
            if k.lower() not in ("transfer-encoding", "connection", "content-length"):
                self.send_header(k, v)
        self.send_header("Content-Length", answer.getheader("Content-Length", "0") if self.command == "HEAD" else str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        upstream.close()
        log(f"PASS {answer.status} {who}")

    do_HEAD = do_GET


http.server.ThreadingHTTPServer(("0.0.0.0", 5000), Handler).serve_forever()
