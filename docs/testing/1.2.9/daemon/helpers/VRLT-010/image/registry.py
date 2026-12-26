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
