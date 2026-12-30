"""Private TLS and TCP endpoints. Credentials stay in memory."""
import http.server
import json
import socketserver
import ssl
import sys
import threading

values = json.loads(sys.stdin.readline())


class Receiver(http.server.BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        host = self.headers["Host"]
        path = self.path
        valid = (
            host == "api.anthropic.com" and path == "/notes"
            and self.headers.get("Authorization") == "Bearer " + values["anthropic"]
        ) or (
            host in {"github.com", "api.github.com", "gist.github.com"} and path == "/user"
            and self.headers.get("Authorization") == "Bearer " + values["github"]
        ) or (host == "registry.npmjs.org" and path == "/wild")
        body = (path[1:] if valid else "denied").encode()
        self.send_response(200 if valid else 403)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


class Port(socketserver.BaseRequestHandler):
    def handle(self):
        self.request.sendall(b"listed\n")


with http.server.ThreadingHTTPServer(("11.55.0.1", 443), Receiver) as server, \
        socketserver.TCPServer(("10.0.5.20", 5432), Port) as tcp, \
        socketserver.TCPServer(("10.0.5.20", 5433), Port) as unlisted:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("origin.crt", "origin.key")
    server.socket = context.wrap_socket(server.socket, server_side=True)
    for port in tcp, unlisted:
        threading.Thread(target=port.serve_forever, daemon=True).start()
    print("ready", flush=True)
    server.serve_forever()
