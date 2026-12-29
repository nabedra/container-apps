"""Guest-only state copied with the running VM."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import hashlib
import json
import os
from pathlib import Path
import random
import subprocess

# The control is an isolated user-space generator. Deliberately never
# refresh its seed on a copied VM. It does not feed the kernel or the app.
control = random.Random(os.urandom(32))
counter = 41
instance = hashlib.sha256(os.urandom(32)).hexdigest()
Path("/marker").write_text("origin")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        global counter
        if self.path == "/":
            data = b'<!doctype html><title>Fork</title><input id="draft" autocomplete="off">'
            mime = "text/html"
        else:
            mime = "application/json"
            if self.path == "/sample":
                kernel = os.getrandom(32)
                unseeded_copy = control.randbytes(32)
                assert len(kernel) == len(unseeded_copy) == 32
                value = [hashlib.sha256(s).hexdigest() for s in (kernel, unseeded_copy)]
            elif self.path.startswith("/add/"):
                counter += int(self.path.split("/")[-1])
                value = counter
            elif self.path == "/state":
                value = [instance, counter]
            else:
                self.send_error(404)
                return
            data = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


with HTTPServer(("127.0.0.1", 17004), Handler) as server:
    with subprocess.Popen(
        ["chromium", "--headless", "--no-sandbox", "--disable-gpu", "--no-first-run",
         "--disable-dev-shm-usage", "--user-data-dir=/tmp/fork-browser",
         "--remote-debugging-port=9222", "http://127.0.0.1:17004/"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ) as browser:
        print("ready", flush=True)
        server.serve_forever()
