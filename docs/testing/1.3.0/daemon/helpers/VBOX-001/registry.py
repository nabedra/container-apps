"""Loopback-only Docker Registry v2 fixture with one fresh layer held back for two seconds."""
import gzip
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import time


def digest(body):
    return "sha256:" + hashlib.sha256(body).hexdigest()


def entry(kind, data):
    return {"mediaType": "application/vnd.docker." + kind, "size": len(data), "digest": digest(data)}


source = Path("cold.tar").read_bytes()
blob = gzip.compress(source)
config = json.dumps({
    "architecture": "amd64", "os": "linux", "config": {"Cmd": ["/bin/sh"]},
    "rootfs": {"type": "layers", "diff_ids": [digest(source)]},
    "history": [{"created_by": "fixture"}],
}).encode()
media = "application/vnd.docker.distribution.manifest.v2+json"
manifest = json.dumps({
    "schemaVersion": 2, "mediaType": media,
    "config": entry("container.image.v1+json", config),
    "layers": [entry("image.rootfs.diff.tar.gzip", blob)],
}).encode()


class Registry(BaseHTTPRequestHandler):
    default_request_version = "HTTP/1.0"

    def log_message(self, *_):
        pass

    def serve(self, send):
        with open("requests", "a") as log:
            print(round(time.monotonic(), 6), self.command, self.path, file=log)
        path = self.path.partition("?")[0]
        if path in ("/v2/", "/v2"):
            data, kind = b"{}", "application/json"
        elif path in ("/v2/probe/cold/manifests/first", "/v2/probe/cold/manifests/" + digest(manifest)):
            data, kind = manifest, media
        elif path == "/v2/probe/cold/blobs/" + digest(config):
            data, kind = config, "application/octet-stream"
        elif path == "/v2/probe/cold/blobs/" + digest(blob):
            data, kind = blob, "application/octet-stream"
        else:
            self.send_error(404)
            return
        if data is blob and send:
            start = time.monotonic()
            time.sleep(2)
            Path("fetch").write_text(json.dumps(
                {"layer_get_bytes": len(blob), "start": start, "release": time.monotonic()}))
        self.send_response(200)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Type", kind)
        self.send_header("Docker-Content-Digest", digest(data))
        self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
        self.end_headers()
        if send:
            self.wfile.write(data)

    def do_GET(self):
        self.serve(True)

    def do_HEAD(self):
        self.serve(False)


with ThreadingHTTPServer(("127.0.0.1", 0), Registry) as server:
    Path("control").write_text(f"127.0.0.1:{server.server_port}/probe/cold:first")
    server.serve_forever()
