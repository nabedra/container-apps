"""Small independent HTTPS workload and private readiness server for the foreign target."""

import http.server
import ssl
import sys
import threading


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        body = b"foreign-app" if self.server.server_port == 443 else b""
        status = 200 if self.path == ("/" if body else "/ready") else 404
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


ready = http.server.ThreadingHTTPServer((sys.argv[1], 7401), Handler)
threading.Thread(target=ready.serve_forever, daemon=True).start()
app = http.server.ThreadingHTTPServer((sys.argv[1], 443), Handler)
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(sys.argv[2], sys.argv[3])
app.socket = context.wrap_socket(app.socket, server_side=True)
app.serve_forever()
