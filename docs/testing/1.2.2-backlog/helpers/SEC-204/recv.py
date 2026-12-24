"""HTTPS webhook receiver of SEC-204 (runs in the client container; after the receiver of SEC-026).

Serves 0.0.0.0:8443 with /tmp/pki/srv.crt (signed by the test CA that the machines trust). Every request is kept whole, as the
bytes the daemon sent (request line, every header line, empty line, body), in /tmp/hooks/<n>.req, and one JSON line per request
is appended to /tmp/hook.log: {"n", "at", "method", "path", "verified", "type", "id", "signed", "peer", "bytes"}. A POST is
verified with `nabedra_container_apps.webhook.verify`; the signing secret is read from /tmp/pki/hook.secret and never logged.
"""
import http.server
import json
import os
import ssl
import threading
import time

from nabedra_container_apps import webhook

SECRET = open("/tmp/pki/hook.secret", encoding="utf-8").read()
os.makedirs("/tmp/hooks", exist_ok=True)
LOCK = threading.Lock()
COUNT = [0]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _take(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else b""
        lines = "".join(f"{k}: {v}\r\n" for k, v in self.headers.items())
        head = self.requestline.encode("latin-1") + b"\r\n" + lines.encode("utf-8", "replace") + b"\r\n"
        raw = head + body
        with LOCK:
            COUNT[0] += 1
            n = COUNT[0]
        with open(f"/tmp/hooks/{n}.req", "wb") as f:
            f.write(raw)
        row = {"n": n, "at": round(time.time(), 3), "method": self.command, "path": self.path.split("?")[0][:60],
               "verified": False, "type": None, "id": None, "signed": self.headers.get("X-NCA-Signature") is not None,
               "peer": self.client_address[0], "bytes": len(raw), "query": "?" in self.path}
        if self.command == "POST":
            try:
                event = webhook.verify(body, dict(self.headers.items()), secret=SECRET)
                row.update(verified=True, type=event.type, id=event.id)
            except Exception as error:  # noqa: BLE001
                row["error"] = f"{type(error).__name__}"[:80]
        with LOCK, open("/tmp/hook.log", "a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET = do_PUT = _take  # noqa: N815

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
