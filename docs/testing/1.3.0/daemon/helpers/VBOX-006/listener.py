"""Controlled HTTP and HTTPS origins. Emit counts only, including for errors."""
import base64
import http.server
import json
import select
import ssl
import sys

marker = sys.stdin.buffer.readline().strip()
assert marker


class Receiver(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        path = self.path
        allowed = path not in ("/second", "/follow")
        host = "exact.test" if allowed else "second.test"
        tls = path != "/plain"
        assert self.headers["Host"] == host
        assert self.server.server_port == (443 if tls else 80)
        assert getattr(self.connection, "sni", None) == (host if tls else None)
        auth = self.headers["Authorization"].encode("ascii")
        scheme, value = auth.split(b" ", 1)
        if path == "/basic":
            assert scheme == b"Basic"
            user, value = base64.b64decode(value, validate=True).split(b":", 1)
            assert user == b"id"
        else:
            assert scheme == b"Bearer"
        data = self.rfile.read(int(self.headers["Content-Length"]))
        assert data.startswith(b"nca-secret-") or data == marker
        counts = [int(value == marker), data.count(marker), int(value == data)]
        assert path in ("/echo", "/basic", "/plain", "/second", "/redirect", "/follow")
        print(json.dumps([path, counts]), flush=True)
        echo = path == "/echo"
        body = auth if echo else b"ok"
        self.send_response(307 if path == "/redirect" else 200)
        if path == "/redirect":
            self.send_header("Location", "https://second.test/follow")
        if echo:
            self.send_header("X-Echo", auth.decode())
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Server(http.server.HTTPServer):
    def handle_error(self, *_):
        print("origin error", flush=True)


context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain("origin.crt", "origin.key")
context.set_servername_callback(lambda s, name, ctx: setattr(s, "sni", name))
with Server(("11.55.0.1", 80), Receiver) as plain, Server(("11.55.0.1", 443), Receiver) as tls:
    tls.socket = context.wrap_socket(tls.socket, server_side=True)
    print("ready", flush=True)
    while True:
        for server in select.select([plain, tls], [], [])[0]:
            server.handle_request()
