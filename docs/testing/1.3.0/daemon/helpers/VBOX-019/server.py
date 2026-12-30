"""Two distinct HTTP services in one guest."""
import http.server
import sys
import threading


class Service(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        body = f"{sys.argv[1]}:{self.server.server_port}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


with http.server.HTTPServer(("", 8111), Service) as first, http.server.HTTPServer(("", 8222), Service) as second:
    threading.Thread(target=first.serve_forever, daemon=True).start()
    print("ready", flush=True)
    second.serve_forever()
