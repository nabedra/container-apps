#!/usr/bin/env python3
"""The ear and the hand of VTLS-002 between NCA and Pebble. Standard library only.

  tap.py --listen 0.0.0.0:14100 --cert tap.pem --key tap.key --upstream https://pebble:14000 \
         --upstream-ca pebble.minica.pem --state DIR [--window 0.62,0.72]

It passes every ACME request to Pebble with the Host the client used, so that Pebble writes its addresses
back to this program, and writes one line to DIR/authority.jsonl for each order, finalize, certificate and
renewal window: what Pebble's own log does not say (`replaces`, the window, the time of each).

DIR/control.json, read for each request, changes what it does:
  "ari": false            the directory offers no renewalInfo and asking gives 404 (default true)
  "hold_finalize": true   a finalize of a renewal is not passed on: it waits ...
  "drop": true            ... until this, and is then thrown away, as if the sender had died mid-way

With ARI on, the window Pebble gives is replaced by --window, as fractions of the certificate's lifetime.
Pebble's own window for a certificate of minutes is too wide to tell a client that follows it from one
that does not.
"""
import argparse, base64, datetime, json, os, re, ssl, tempfile, threading, time, urllib.error, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ap = argparse.ArgumentParser()
ap.add_argument("--listen", required=True)
ap.add_argument("--cert", required=True)
ap.add_argument("--key", required=True)
ap.add_argument("--upstream", required=True)
ap.add_argument("--upstream-ca", required=True)
ap.add_argument("--state", required=True)
ap.add_argument("--window", default="0.62,0.72")
a = ap.parse_args()
WINDOW = [float(x) for x in a.window.split(",")]

up = ssl.create_default_context(cafile=a.upstream_ca)
up.check_hostname = False
up.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=up))
lock = threading.Lock()
certs = {}      # certid -> description
finalizes = {}  # finalize path -> order address
renewals = set()  # finalize paths of orders for a domain that already has a certificate


def note(**line):
    line.setdefault("t", time.time())
    with lock, open(os.path.join(a.state, "authority.jsonl"), "a") as f:
        f.write(json.dumps(line) + "\n")


def control():
    try:
        with open(os.path.join(a.state, "control.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def b64(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def unb64(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def described(pem):
    first = pem[: pem.index("-----END CERTIFICATE-----") + 25] + "\n"
    with tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False) as f:
        f.write(first)
    try:
        c = ssl._ssl._test_decode_cert(f.name)
    finally:
        os.unlink(f.name)
    der = ssl.PEM_cert_to_DER_cert(first)
    # authorityKeyIdentifier: OID 2.5.29.35, OCTET STRING, SEQUENCE, [0] the key's identifier.
    at = der.index(b"\x06\x03\x55\x1d\x23") + 5
    at = der.index(b"\x80", at + 2)
    aki = der[at + 2: at + 2 + der[at + 1]]
    serial = int(c["serialNumber"], 16)
    certid = b64(aki) + "." + b64(serial.to_bytes(serial.bit_length() // 8 + 1, "big"))
    return {"certid": certid, "serial": serial,
            "domains": sorted(v for k, v in c.get("subjectAltName", ()) if k == "DNS"),
            "not_before": ssl.cert_time_to_seconds(c["notBefore"]),
            "not_after": ssl.cert_time_to_seconds(c["notAfter"])}


def payload(body):
    try:
        p = json.loads(body)["payload"]
        return json.loads(unb64(p)) if p else {}
    except Exception:
        return {}


def stamp(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Tap(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def answer(self, status, headers, body):
        self.send_response(status)
        for k, v in headers:
            if k.lower() not in ("content-length", "transfer-encoding", "connection", "date", "server"):
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def relay(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        arrived = time.time()
        now = control()
        ari = now.get("ari", True)
        path = self.path.split("?")[0]
        ari_ask = "renewal-info" in path or "renewalInfo" in path
        if ari_ask and not ari:
            note(op="ari_off", certid=path.rsplit("/", 1)[-1])
            return self.answer(404, [("Content-Type", "application/problem+json")],
                               b'{"type":"urn:ietf:params:acme:error:malformed","detail":"no such page"}')
        if path in finalizes and path in renewals and now.get("hold_finalize"):
            note(op="finalize_held", order=finalizes[path], t=arrived)
            deadline = time.time() + 60
            while time.time() < deadline and not control().get("drop") and control().get("hold_finalize"):
                time.sleep(0.05)
            if control().get("drop") or time.time() >= deadline:
                note(op="finalize_dropped", order=finalizes[path])
                self.close_connection = True
                return
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() not in ("connection", "content-length", "accept-encoding")}
        request = urllib.request.Request(a.upstream + self.path, data=body, method=self.command, headers=headers)
        try:
            response = opener.open(request, timeout=40)
        except urllib.error.HTTPError as e:
            response = e
        except Exception as e:
            note(op="upstream", error=type(e).__name__)
            return self.answer(502, [], b"")
        status, reply = response.status, response.read()
        out = list(response.headers.items())
        host = self.headers.get("Host")
        sent = payload(body) if body else {}
        try:
            obj = json.loads(reply)
        except ValueError:
            obj = None

        if isinstance(obj, dict) and "newOrder" in obj:  # the directory
            if not ari:
                obj.pop("renewalInfo", None)
            reply = json.dumps(obj).encode()
        elif "identifiers" in sent:
            names = sorted(i.get("value", "") for i in sent["identifiers"])
            address = response.headers.get("Location")
            if status < 300 and isinstance(obj, dict):
                fin = "/" + obj["finalize"].split("/", 3)[3]
                with lock:
                    finalizes[fin] = address
                    if any(set(names) & set(c["domains"]) for c in certs.values()):
                        renewals.add(fin)
            note(op="order", t=arrived, domains=names, replaces=sent.get("replaces"), profile=sent.get("profile"),
                 status=status, order=address, ari=ari,
                 problem=None if status < 300 else (obj or {}).get("type"))
        elif path in finalizes:
            note(op="finalize", t=arrived, order=finalizes[path], status=status,
                 problem=None if status < 300 else (obj or {}).get("type"))
        elif status == 200 and reply.startswith(b"-----BEGIN CERTIFICATE-----"):
            c = described(reply.decode())
            with lock:
                new = c["certid"] not in certs
                if new:
                    certs[c["certid"]] = c
            if new:
                note(op="cert", ari=ari, **c)
        elif ari_ask and status == 200 and isinstance(obj, dict):
            certid = path.rsplit("/", 1)[-1]
            c = certs.get(certid)
            if c:
                life = c["not_after"] - c["not_before"]
                start, end = (c["not_before"] + f * life for f in WINDOW)
                obj["suggestedWindow"] = {"start": stamp(start), "end": stamp(end)}
                reply = json.dumps(obj).encode()
                note(op="ari", certid=certid, start=int(start), end=int(end))
            else:
                note(op="ari_unknown", certid=certid)
        note(op="request", t=arrived, method=self.command, path=path, status=status, host=host)
        self.answer(status, out, reply)

    do_GET = do_POST = do_HEAD = relay


host, _, port = a.listen.rpartition(":")
server = ThreadingHTTPServer((host, int(port)), Tap)
server.daemon_threads = True
context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
context.load_cert_chain(a.cert, a.key)
server.socket = context.wrap_socket(server.socket, server_side=True)
server.serve_forever()
