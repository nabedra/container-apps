"""COR-005: an HTTPS webhook receiver, run in the client container (not a machine).

Serves 0.0.0.0:8443 with /tmp/pki/srv.crt (signed by the test CA that the machines trust). Every POST is verified
with `nabedra_container_apps.webhook.verify` and one JSON line per delivery is appended to /tmp/hook.log:
{"verified": bool, "type": ..., "id": ...}. Always answers 200. The secret is read from HOOK_SECRET.
"""

import http.server
import json
import os
import ssl

from nabedra_container_apps import webhook

SECRET = os.environ["HOOK_SECRET"]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        row = {"verified": False, "type": None, "id": None}
        try:
            event = webhook.verify(body, dict(self.headers.items()), secret=SECRET)
            row.update(verified=True, type=event.type, id=event.id)
        except Exception as error:  # noqa: BLE001
            row["error"] = f"{type(error).__name__}: {error}"[:200]
        with open("/tmp/hook.log", "a") as log:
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
