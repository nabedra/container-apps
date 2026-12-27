"""An app that echoes the request it received, once, with its process identity."""
import collections
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

boot = os.urandom(8).hex()
counts = collections.Counter()
lock = threading.Lock()


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        target = urlsplit(self.path)
        body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        with lock:
            counts[self.path] += 1
            seen = counts[self.path]
        if target.path == "/hold":
            time.sleep(60)
        reply = json.dumps(dict(
            app=os.environ["SERVICE"], boot=boot, seen=seen,
            method=self.command, path=target.path, query=target.query,
            header=self.headers.get("X-Check"), size=len(body),
            digest=hashlib.sha256(body).hexdigest(),
        )).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    do_POST = do_GET


class Server(ThreadingHTTPServer):
    request_queue_size = 64


Server(("0.0.0.0", 8080), Echo).serve_forever()
