#!/usr/bin/env python3
"""The event receiver of VTLS-003: an HTTPS webhook that writes every delivery, with the time it arrived.

    receiver.py --port 8443 --cert C --key K --secret-file F --out events.jsonl

It records; judge.py decides. Every line is one delivery: `t` (Unix seconds, the clock of the host),
`signature_ok` and the event. A delivery that is repeated keeps its event id, so the judge counts ids.
The secret is read from a file and is never written.
"""
import argparse
import hashlib
import hmac
import http.server
import json
import ssl
import threading
import time


def main():
    parser = argparse.ArgumentParser()
    for name in ("cert", "key", "secret-file", "out"):
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--port", type=int, default=8443)
    args = parser.parse_args()
    secret = open(args.secret_file, "rb").read().strip()
    out = open(args.out, "a")
    lock = threading.Lock()

    def signed(header, body):
        parts = [p.partition("=") for p in (header or "").split(",")]
        at = next((v for k, _, v in parts if k == "t"), None)
        if at is None:
            return False
        want = hmac.new(secret, at.encode() + b"." + body, hashlib.sha256).hexdigest()
        return any(k == "v1" and hmac.compare_digest(v, want) for k, _, v in parts)

    class Receiver(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("content-length", 0)))
            entry = {"t": round(time.time(), 3), "signature_ok": signed(self.headers.get("x-nca-signature"), body)}
            try:
                entry["event"] = json.loads(body)
            except ValueError:
                entry["unreadable"] = len(body)
            with lock:
                out.write(json.dumps(entry) + "\n")
                out.flush()
            self.send_response(200)
            self.send_header("content-length", "0")
            self.end_headers()

        def log_message(self, *ignored):
            pass

    server = http.server.ThreadingHTTPServer(("0.0.0.0", args.port), Receiver)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(args.cert, args.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
