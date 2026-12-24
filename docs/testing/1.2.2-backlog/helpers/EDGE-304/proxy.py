#!/usr/bin/env python3
"""EDGE-304 registry proxy: a registry whose images resolve and cannot be pulled.

Runs in the client container of the fixture (standard library only):  proxy.py PORT UPSTREAM DIR
It forwards GET and HEAD to the plain-HTTP registry UPSTREAM (host:port). In the repositories under `locked/` a
blob is served only when a forwarded manifest named it as the config of an image: the deploy (which reads the
manifest and the config) is accepted, and the pull of the layers is answered `401 UNAUTHORIZED`. While the file
DIR/unlock exists everything is forwarded. Every request is written to DIR/proxy.log as one JSON line (time, client,
method, path, status); no header is logged.
"""
import http.client
import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, UPSTREAM, DIR = int(sys.argv[1]), sys.argv[2], sys.argv[3]
CONFIGS = set()
LOCK = threading.Lock()


def log(**row):
    with LOCK, open(os.path.join(DIR, "proxy.log"), "a") as f:
        f.write(json.dumps({"at": round(time.time(), 3), **row}) + "\n")


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def answer(self, status, headers, body, head):
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def forward(self):
        head = self.command == "HEAD"
        path = self.path.split("?")[0]
        parts = path.split("/")
        if (path.startswith("/v2/locked/") and len(parts) >= 3 and parts[-2] == "blobs"
                and parts[-1] not in CONFIGS and not os.path.exists(os.path.join(DIR, "unlock"))):
            body = json.dumps({"errors": [{"code": "UNAUTHORIZED", "message": "authentication required"}]}).encode()
            log(client=self.client_address[0], method=self.command, path=path, status=401)
            return self.answer(401, [("Content-Type", "application/json"), ("Content-Length", str(len(body)))], body, head)
        conn = http.client.HTTPConnection(UPSTREAM, timeout=60)
        try:
            conn.putrequest(self.command, self.path, skip_accept_encoding=True)
            # Docker names the manifest types it takes in several Accept lines: every one of them is passed on.
            for k, v in self.headers.items():
                if k.lower() in ("accept", "range", "user-agent"):
                    conn.putheader(k, v)
            conn.endheaders()
            r = conn.getresponse()
            body = r.read()
        finally:
            conn.close()
        if "/manifests/" in path and r.status == 200 and body:
            try:
                doc = json.loads(body)
                if isinstance(doc.get("config"), dict):
                    CONFIGS.add(doc["config"]["digest"])
            except ValueError:
                pass
        keep = [(k, v) for k, v in r.getheaders()
                if k.lower() in ("content-type", "content-length", "docker-content-digest",
                                 "docker-distribution-api-version", "content-range", "etag", "location")]
        if not any(k.lower() == "content-length" for k, _ in keep):
            keep.append(("Content-Length", str(len(body))))
        log(client=self.client_address[0], method=self.command, path=path, status=r.status)
        self.answer(r.status, keep, body, head)

    do_GET = forward
    do_HEAD = forward


ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
