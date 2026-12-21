#!/usr/bin/env python3
"""A small Docker registry token server (the ``WWW-Authenticate: Bearer realm=...`` flow), for COR-061.

Runs in a ``python:3.11`` container (needs the ``openssl`` command line for RS256 signatures) with
/cfg/tokencfg.json, /cfg/sign.key, /cfg/server.crt and /cfg/server.key mounted; listens with TLS on :5003.

``GET /token?service=S&scope=repository:NAME:ACTIONS`` with HTTP Basic credentials (a user name and an
access token as the password) answers a signed JWT that grants the requested ``pull`` and ``push``
actions. Without credentials it answers a token that grants nothing (as the public registries do: the
registry then refuses with ``401 UNAUTHORIZED``). With wrong credentials it answers 401 and a JSON error.

The log has one line per request: time, client address, method, path with its service and scope, status and whether
Basic credentials were present. It never records a user name, a password or a token.
"""
import base64
import hashlib
import hmac
import http.server
import json
import ssl
import subprocess
import sys
import time
import urllib.parse
import uuid

CFG = json.load(open("/cfg/tokencfg.json"))


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(claims):
    header = {"typ": "JWT", "alg": "RS256", "kid": CFG["kid"]}
    signing_input = b64(json.dumps(header).encode()) + "." + b64(json.dumps(claims).encode())
    sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", "/cfg/sign.key"], input=signing_input.encode(),
                         capture_output=True, check=True).stdout
    return signing_input + "." + b64(sig)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def logged_path(self):
        """The path with only ``service`` and ``scope`` of the query: Docker adds the user name as ``account``."""
        url = urllib.parse.urlsplit(self.path)
        query = [(k, v) for k, v in urllib.parse.parse_qsl(url.query) if k in ("service", "scope")]
        return url.path + ("?" + urllib.parse.urlencode(query) if query else "")

    def reply(self, status, body, had_basic):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        print(json.dumps({"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "client": self.client_address[0],
                          "method": self.command, "path": self.logged_path(), "status": status, "basic": had_basic}), flush=True)

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        if url.path != "/token":
            return self.reply(404, {"errors": [{"code": "NOT_FOUND"}]}, False)
        query = urllib.parse.parse_qs(url.query)
        service = query.get("service", [""])[0]
        header = self.headers.get("Authorization", "")
        user = None
        if header:
            ok = False
            if header.startswith("Basic "):
                try:
                    name, _, secret = base64.b64decode(header[6:]).decode().partition(":")
                    want = CFG["users"].get(name)
                    ok = want is not None and hmac.compare_digest(hashlib.sha256(secret.encode()).hexdigest(), want)
                    user = name if ok else None
                except Exception:
                    ok = False
            if not ok:
                return self.reply(401, {"errors": [{"code": "UNAUTHORIZED", "message": "incorrect username or password"}]},
                                  True)
        access = []
        for scope in query.get("scope", []):
            kind, _, rest = scope.partition(":")
            repo, _, actions = rest.rpartition(":")
            if kind != "repository" or user is None:
                continue
            granted = [a for a in actions.split(",") if a in ("pull", "push")]
            if granted:
                access.append({"type": "repository", "name": repo, "actions": granted})
        now = int(time.time())
        token = sign({"iss": CFG["issuer"], "sub": user or "", "aud": service, "exp": now + 300, "nbf": now - 5,
                      "iat": now, "jti": uuid.uuid4().hex, "access": access})
        self.reply(200, {"token": token, "access_token": token, "expires_in": 300,
                         "issued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now))}, bool(header))


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True


if __name__ == "__main__":
    server = Server(("0.0.0.0", 5003), Handler)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain("/cfg/server.crt", "/cfg/server.key")
    server.socket = ctx.wrap_socket(server.socket, server_side=True)
    print("token server up", flush=True)
    server.serve_forever()
