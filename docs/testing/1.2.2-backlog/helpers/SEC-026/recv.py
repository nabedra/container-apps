"""HTTPS webhook receiver of SEC-026 (runs in the client container; copied from the receiver of PYCOR-026).

Serves 0.0.0.0:8443 with /tmp/pki/srv.crt (signed by the test CA that the machines trust). Every POST is verified with
`nabedra_container_apps.webhook.verify`; one JSON line per delivery is appended to /tmp/hook.log:
{"at", "verified", "type", "id", "signed", "peer"}. The signing secret is read from /tmp/pki/hook.secret and never logged.
"""
import http.server
import json
import ssl
import time

from nabedra_container_apps import webhook

SECRET = open("/tmp/pki/hook.secret", encoding="utf-8").read()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        row = {"at": round(time.time(), 3), "verified": False, "type": None, "id": None,
               "signed": self.headers.get("X-NCA-Signature") is not None, "peer": self.client_address[0],
               "path": self.path}
        try:
            event = webhook.verify(body, dict(self.headers.items()), secret=SECRET)
            row.update(verified=True, type=event.type, id=event.id)
        except Exception as error:  # noqa: BLE001
            row["error"] = f"{type(error).__name__}"[:80]
        with open("/tmp/hook.log", "a", encoding="utf-8") as log:
            log.write(json.dumps(row) + "\n")
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("/tmp/pki/srv.crt", "/tmp/pki/srv.key")
server = http.server.ThreadingHTTPServer(("0.0.0.0", 8443), Handler)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
