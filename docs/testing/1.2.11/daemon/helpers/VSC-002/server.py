"""Use the shared Linux monotonic clock to prove overlap at the backends."""
import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Echo(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        start = time.monotonic()
        ticket = self.headers.get("X-Ticket")
        if ticket:
            time.sleep(46)
        body = json.dumps(dict(app=os.environ["SERVICE"], ticket=ticket,
                               start=start, end=time.monotonic())).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


ThreadingHTTPServer(("0.0.0.0", 8080), Echo).serve_forever()
