# The pod of part 2. Logs each request with the clock of the kernel. While /tmp/unready exists it fails its
# readiness probe and nothing else.
import http.server
import os
import time


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        now = time.time_ns()
        code = 200
        if self.path.startswith("/health"):
            if self.path.endswith("probe=ready"):
                if os.path.exists("/tmp/unready"):
                    code = 503
                print(f"H {now} {code}", flush=True)
        else:
            print(f"R {now} {self.path}", flush=True)
        self.send_response(code)
        self.send_header("Content-Length", "3")
        self.end_headers()
        self.wfile.write(b"ok\n")

    def log_message(self, *args):
        pass


class Server(http.server.ThreadingHTTPServer):
    request_queue_size = 128


Server(("", 8080), Handler).serve_forever()
