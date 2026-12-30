"""One receiver on the app network and one in the isolated external network."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sys

size = 10 << 20


class Traffic(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, payload):
        self.send_response(200)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        assert data == b"x" * size
        print("received", len(data))
        self.send(b"ok")

    def do_GET(self):
        self.send(b"y" * size)
        print("sent", size)


with ThreadingHTTPServer((sys.argv[1], 8080), Traffic) as server:
    print("ready", sys.argv[1])
    server.serve_forever()
