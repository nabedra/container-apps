"""The disposable app used in both AWS deployments. All durable writes go to one owner."""
import http.server
import json
import os
import time
import urllib.parse
import urllib.request

ORIGIN = os.environ["MIGRATION_PATH"]
OWNER = os.environ["DATA_ENDPOINT"]


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def do_GET(self):
        # Daemon readiness has a two-second probe budget. The local process can
        # report listening independently of the remote database; every other
        # verification and user request still requires the actual durable owner.
        path = urllib.parse.urlsplit(self.path).path
        if path == "/ready":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        try:
            owner_path = "/health" if path == "/hold" else path
            req = urllib.request.Request(OWNER + owner_path, headers={"X-Migration-Path": ORIGIN})
            with urllib.request.urlopen(req, timeout=4) as reply:
                value = json.load(reply)
            value["path"] = ORIGIN
            value["stamp"] = os.environ["STAMP"]
            data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Migration-Path", ORIGIN)
            self.end_headers()
            if path == "/hold":
                self.wfile.flush()
                time.sleep(8)
            self.wfile.write(data)
        except Exception as error:
            print("writer request failed:", type(error).__name__, flush=True)
            self.send_error(503)


class AppServer(http.server.ThreadingHTTPServer):
    request_queue_size = 128


AppServer(("0.0.0.0", 8080), Handler).serve_forever()
