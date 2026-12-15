#!/usr/bin/env python3
"""COR-024: the two transports of one machine, driven with the same `curl` inside the machine's container.

    sock = Transport("sock")   # curl --unix-socket /run/nca/nca.sock http://localhost/...
    tls = Transport("tls")     # curl --cacert ca.pem -H @auth https://<m2 address>:7400/... with the admin API key
    r = sock.request("GET", "/v3/apps?limit=2")      # Answer(status, headers, body, ...)

Run on the WSL host. Standard library only. The admin key is written once to a 0600 file inside the machine
container (``/tmp/cor024-auth.hdr``, a header file for ``curl -H @file``) and never appears in an argument list,
a log or a saved answer. ``redact()`` removes it from anything that is saved.
"""

import base64
import json
import os
import subprocess
import time

PREFIX = os.environ.get("LIVE_PREFIX", "nca-bl-cor024")
SUBNET = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.245")
WORK = os.environ.get("LIVE_WORK", os.path.expanduser(f"~/nca123/live-{PREFIX}"))
MACHINE = os.environ.get("COR024_MACHINE", "m2")
CONTAINER = f"{PREFIX}-{MACHINE}"
ADDRESS = f"{SUBNET}.1{MACHINE[1:]}"
SOCKET = "/run/nca/nca.sock"
CA_FILE = "/tmp/cor024-ca.pem"
AUTH_FILE = "/tmp/cor024-auth.hdr"
BASE = {"sock": "http://localhost", "tls": f"https://{ADDRESS}:7400"}


def api_key():
    with open(os.path.join(WORK, "api_key")) as f:
        return f.read().strip()


def ca_pem():
    meta = api_key().split(".")[1]
    meta = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
    ca = meta["ca_certificate"].strip()
    if ca.startswith("-----BEGIN"):
        return ca + "\n"
    return "-----BEGIN CERTIFICATE-----\n" + base64.encodebytes(base64.b64decode(ca)).decode() + "-----END CERTIFICATE-----\n"


def prepare_container():
    """Put the CA (public) and the Authorization header file (secret, 0600) into the machine container."""
    for path, text in ((CA_FILE, ca_pem()), (AUTH_FILE, f"Authorization: Bearer {api_key()}\n")):
        subprocess.run(["docker", "exec", "-i", CONTAINER, "sh", "-c", f"umask 077; cat > {path}"],
                       input=text.encode(), check=True, capture_output=True)


def redact(data: bytes) -> bytes:
    key = api_key()
    parts = key.split(".")
    for secret in {key, parts[-1], *([parts[1]] if len(parts) > 1 else [])}:
        if secret and len(secret) > 8:
            data = data.replace(secret.encode(), b"redacted")
    return data


class Answer:
    def __init__(self, status, headers, body, raw_head, exit_code, seconds, transport, method, path):
        self.status = status
        self.headers = headers          # list of (lowercase name, value)
        self.body = body                # bytes
        self.raw_head = raw_head
        self.exit_code = exit_code
        self.seconds = seconds
        self.transport = transport
        self.method = method
        self.path = path

    def header(self, name):
        return [v for k, v in self.headers if k == name.lower()]

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    def lines(self):
        return [ln for ln in self.body.decode("utf-8", "replace").split("\n") if ln != ""]


def parse(data: bytes, transport, method, path, exit_code, seconds):
    head, sep, body = data.partition(b"\r\n\r\n")
    while head.startswith(b"HTTP/1.1 100"):          # an interim answer
        head, sep, body = body.partition(b"\r\n\r\n")
    lines = head.split(b"\r\n")
    try:
        status = int(lines[0].split()[1])
    except (IndexError, ValueError):
        return Answer(None, [], data, lines[0] if lines else b"", exit_code, seconds, transport, method, path)
    headers = []
    for ln in lines[1:]:
        name, _, value = ln.partition(b":")
        headers.append((name.decode().strip().lower(), value.decode("utf-8", "replace").strip()))
    return Answer(status, headers, body, head, exit_code, seconds, transport, method, path)


class Transport:
    def __init__(self, kind):
        assert kind in ("sock", "tls")
        self.kind = kind

    def argv(self, method, path, body, headers, version, auth, max_time, extra):
        a = ["docker", "exec", "-i", CONTAINER, "curl", "-sS", "-i", "--http1.1", "-g", "--path-as-is", "-m", str(max_time)]
        if self.kind == "sock":
            a += ["--unix-socket", SOCKET]
        else:
            a += ["--cacert", CA_FILE]
            if auth:
                a += ["-H", f"@{AUTH_FILE}"]
        if "-I" not in (extra or []):
            a += ["-X", method]
        if version is not None:
            a += ["-H", f"X-NCA-API-Version: {version}"]
        if body is not None:
            a += ["-H", "Content-Type: application/json", "--data-binary", "@-"]
        for k, v in (headers or {}).items():
            a += ["-H", f"{k}: {v}"]
        a += list(extra or [])
        a.append(BASE[self.kind] + path)
        return a

    def request(self, method, path, body=None, headers=None, version="3", auth=True, max_time=30, extra=None, stream_stop=None):
        """One request. ``body`` is bytes, str or a JSON-able object. A stream is cut by ``max_time`` (curl exit 28)."""
        data = None
        if body is not None:
            data = body if isinstance(body, bytes) else body.encode() if isinstance(body, str) else json.dumps(body).encode()
        t0 = time.monotonic()
        r = subprocess.run(self.argv(method, path, data, headers, version, auth, max_time, extra), input=data, capture_output=True,
                           timeout=max_time + 30)
        return parse(r.stdout, self.kind, method, path, r.returncode, time.monotonic() - t0)

    def popen(self, method, path, max_time, version="3"):
        """Start a request in the background (a stream); read it with ``finish``."""
        p = subprocess.Popen(self.argv(method, path, None, None, version, True, max_time, None), stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        return (self, method, path, p, time.monotonic())

    @staticmethod
    def finish(handle):
        tr, method, path, p, t0 = handle
        out, err = p.communicate()
        return parse(out, tr.kind, method, path, p.returncode, time.monotonic() - t0)


def both():
    return Transport("sock"), Transport("tls")
