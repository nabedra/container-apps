#!/usr/bin/env python3
"""SEC-040 receiver: HTTPS listeners on chosen addresses that log every TCP connection and every request.

    receiver.py OUTFILE LABEL=IP:PORT [LABEL=IP:PORT ...]      env PKI (default /pki): srv.crt, srv.key

One JSON line per accepted TCP connection (kind "conn", written when the connection is accepted, before
any TLS) and per request (kind "req"). A bind that fails (the port is taken) is logged as kind "bindfail"
and the others continue. `OUTFILE.ready` is written when every bind was tried.

The last segment of the request path chooses the answer: `redir` answers 302 with
`Location: https://127.0.0.1:2019/load` (never followed by a correct sender); anything else answers 200.
Request bodies are parsed for the event ids and types only; the signature header is noted as present or
absent and never written.
"""
import http.server
import json
import os
import ssl
import sys
import threading
import time

OUT = sys.argv[1]
SPECS = [s.split("=", 1) for s in sys.argv[2:]]
PKI = os.environ.get("PKI", "/pki")
LOCK = threading.Lock()


def log(row):
    row["t_ns"] = time.time_ns()
    with LOCK, open(OUT, "a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


CTX = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
CTX.load_cert_chain(os.path.join(PKI, "srv.crt"), os.path.join(PKI, "srv.key"))


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", "0") or 0))
        ids, types = [], []
        try:
            doc = json.loads(body) if body else None
            for ev in doc if isinstance(doc, list) else ([doc] if doc else []):
                ids.append(ev.get("id"))
                types.append(ev.get("type"))
        except ValueError:
            pass
        status = 302 if self.path.rstrip("/").rsplit("/", 1)[-1] == "redir" else 200
        self.send_response(status)
        self.send_header("Content-Length", "0")
        if status == 302:
            self.send_header("Location", "https://127.0.0.1:2019/load")
        self.end_headers()
        log({"kind": "req", "label": self.server.label, "method": self.command, "path": self.path,
             "source": self.client_address[0], "status": status, "event_ids": ids, "event_types": types,
             "signed": bool(self.headers.get("X-NCA-Signature")), "delivery_id": self.headers.get("X-NCA-Delivery-Id"),
             "host": self.headers.get("Host")})

    do_POST = _answer  # noqa: N815
    do_GET = _answer  # noqa: N815

    def log_message(self, *args):  # noqa: ANN002
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    label = ""

    def get_request(self):
        sock, addr = self.socket.accept()  # the raw TCP connection, before any TLS
        log({"kind": "conn", "label": self.label, "peer": addr[0], "peer_port": addr[1]})
        return CTX.wrap_socket(sock, server_side=True, do_handshake_on_connect=False), addr

    def handle_error(self, request, client_address):  # a failed handshake is not an error here
        pass


def main():
    servers = []
    for label, spec in SPECS:
        ip, port = spec.rsplit(":", 1)
        try:
            srv = Server((ip, int(port)), Handler)
        except OSError as e:
            log({"kind": "bindfail", "label": label, "addr": spec, "error": str(e)})
            continue
        srv.label = label
        servers.append(srv)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        log({"kind": "bound", "label": label, "addr": spec})
    open(OUT + ".ready", "w").write("1")
    while True:
        time.sleep(3600)


main()
