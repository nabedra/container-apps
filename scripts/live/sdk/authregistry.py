"""authregistry.py UPSTREAM_HOST UPSTREAM_PORT LISTEN_PORT USER PASSWORD: a read-through registry that wants a login.

Runs in the client container (up.sh starts it). Every request to /v2/... needs HTTP Basic credentials
(401 + WWW-Authenticate otherwise, as a private registry answers); with them the request is passed to
the plain registry:2 and its answer is passed back. It lets the live tests use a *private image*
(PYCOR-036: "private image without a login" is refused, with ``registries.set`` it deploys) without a
second registry container. Pull only: pushes go to the plain registry. Standard library only.
"""

import base64
import http.client
import http.server
import sys

UP_HOST, UP_PORT, PORT, USER, PASSWORD = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4], sys.argv[5]
EXPECTED = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
HOP = {"connection", "keep-alive", "transfer-encoding", "te", "trailer", "upgrade", "proxy-authorization", "proxy-authenticate"}


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _pass(self) -> None:
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = self.rfile.read(length) if length else None
        if self.headers.get("Authorization") != EXPECTED:
            data = b'{"errors":[{"code":"UNAUTHORIZED","message":"authentication required"}]}'
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="w2-private"')
            self.send_header("Docker-Distribution-Api-Version", "registry/2.0")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
            return
        connection = http.client.HTTPConnection(UP_HOST, UP_PORT, timeout=60)
        headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() not in ("host", "authorization")}
        connection.request(self.command, self.path, body, headers)
        answer = connection.getresponse()
        data = answer.read()
        self.send_response(answer.status)
        head = self.command == "HEAD"
        for name, value in answer.getheaders():
            if name.lower() not in HOP and (head or name.lower() != "content-length"):
                self.send_header(name, value)
        if not head:
            self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        connection.close()

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = _pass

    def log_message(self, *args) -> None:  # noqa: ANN002
        pass


http.server.ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
