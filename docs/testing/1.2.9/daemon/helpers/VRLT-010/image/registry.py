"""Read-only, loopback-only registry for the single helper built into this AMI."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import shutil

root = Path(__file__).parent
manifest = json.loads((root / "manifest.json").read_bytes())
routes = {}
digest = manifest["helper"].split("@")[1]
path = root / "blobs/sha256" / digest.split(":")[1]
image = json.loads(path.read_bytes())
routes["/v2/nca-aws/manifests/" + digest] = (path, image["mediaType"], digest)
for part in [image["config"], *image["layers"]]:
    digest = part["digest"]
    routes["/v2/nca-aws/blobs/" + digest] = (
        root / "blobs/sha256" / digest.split(":")[1], "application/octet-stream", digest)


class Registry(BaseHTTPRequestHandler):
    def handle(self):
        # Docker probes HTTPS first, even on loopback. BaseHTTPRequestHandler
        # can wait for a newline in a binary ClientHello or return bare HTML.
        # Consume that record and reply with a real HTTP error so Docker can
        # recognize this HTTP-only listener and use its loopback fallback.
        self.connection.settimeout(15)
        if self.rfile.peek(1)[:1] == b"\x16":
            header = self.rfile.read(5)
            self.rfile.read(int.from_bytes(header[3:5], "big"))
            self.wfile.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
            return
        super().handle()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        request = self.path.partition("?")[0]
        if request == "/v2/":
            path, kind, digest = None, "application/json", None
        elif request in routes:
            path, kind, digest = routes[request]
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(path.stat().st_size if path else 2))
        if digest:
            self.send_header("Docker-Content-Digest", digest)
        self.end_headers()
        if self.command == "GET":
            if path:
                with path.open("rb") as stream:
                    shutil.copyfileobj(stream, self.wfile)
            else:
                self.wfile.write(b"{}")

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("127.0.0.1", 39101), Registry).serve_forever()
