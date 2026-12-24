#!/usr/bin/env python3
"""CON-018: CON-013's proxy on every machine's Docker socket, without the tag moves, reading the secret.

    sudo python3 -I proxy.py OUT_DIR PREFIX m1,m2,... REGISTRY_HOST_PORT

One listening socket per machine at /run/nca-c018.sock inside the machine (reached from the host
through /proc/<pid>/root), forwarding to the machine's /run/docker.sock. Everything passes unchanged
except, for the images OUT_DIR/images.json marks `fail`, the first two start attempts of every
allocation: attempt 1 fails at the pull by digest when the image is not on the machine, else at
`POST /containers/create`; attempt 2 fails at `POST /containers/{id}/start`.

For every `POST /containers/create` that reaches Docker, the value of the environment variable
C018_SECRET is hashed from the request and again from `docker inspect` of the new container; only the
two SHA-256 are written. No request body and no value is ever written.
"""
import hashlib
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
import urllib.parse

OUT, PREFIX, MACHINES, REGISTRY = sys.argv[1], sys.argv[2], sys.argv[3].split(","), sys.argv[4]
SOCKET_NAME = "nca-c018.sock"
VARIABLE = "C018_SECRET="

lock = threading.Lock()
log_file = open(os.path.join(OUT, "attempts.jsonl"), "a", buffering=1)
images = {"digests": {}}
images_mtime = 0.0
failures = {}          # (machine, alloc, generation, allocated_at) -> failed attempts so far
pull_failed = set()    # (machine, digest)
containers = {}        # (machine, container id) -> the create's facts


def log(row):
    with lock:
        log_file.write(json.dumps(row, separators=(",", ":")) + "\n")


def image_of(digest):
    global images, images_mtime
    if digest not in images["digests"]:
        path = os.path.join(OUT, "images.json")
        try:
            mtime = os.stat(path).st_mtime
            if mtime != images_mtime:
                with open(path) as f:
                    images = json.load(f)
                images_mtime = mtime
        except (OSError, ValueError):
            pass
    return images["digests"].get(digest)


# -- the machine ----------------------------------------------------------------------------------

def env_sha(env):
    """SHA-256 of the value of C018_SECRET in a list of `NAME=value`; None when it is not there."""
    for entry in env or []:
        if entry.startswith(VARIABLE):
            return hashlib.sha256(entry[len(VARIABLE):].encode()).hexdigest()
    return None


def failing(digest):
    img = image_of(digest)
    return bool(img and img["fail"])


def view_allocations(machine, digest):
    """The active allocations with `digest` in the machine's own view (local.db)."""
    query = ("select json_extract(value,'$.record.instance'), json_extract(value,'$.record.generation'), "
             "json_extract(value,'$.record.allocated_at'), json_extract(value,'$.record.state'), "
             "json_extract(value,'$.record.digest') from view, json_each(view.body,'$.allocations') where view.id=1;")
    r = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "sqlite3", "-readonly", "-cmd", ".timeout 3000",
                        "-separator", "|", "/var/lib/nca/local.db", query], capture_output=True, text=True, timeout=30)
    keys = []
    for line in r.stdout.splitlines():
        instance, generation, at, state, d = line.split("|")
        if d == digest and state == "active":
            keys.append((instance, int(generation), int(at)))
    return keys


class UnixConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("docker", timeout=120)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def docker_get(upstream, path):
    c = UnixConnection(upstream)
    try:
        c.request("GET", path)
        r = c.getresponse()
        return r.status, json.loads(r.read() or b"{}")
    finally:
        c.close()


# -- the proxy ------------------------------------------------------------------------------------

def read_request(client):
    """(head bytes, method, target, headers, body bytes as sent, rest) of the first request."""
    buf = b""
    while b"\r\n\r\n" not in buf:
        data = client.recv(65536)
        if not data:
            return None
        buf += data
    head, rest = buf.split(b"\r\n\r\n", 1)
    lines = head.decode("latin-1").split("\r\n")
    method, target, _ = lines[0].split(" ", 2)
    headers = {k.strip().lower(): v.strip() for k, v in (line.split(":", 1) for line in lines[1:])}

    def more():
        data = client.recv(65536)
        if not data:
            raise ConnectionError("request cut")
        return data

    if "content-length" in headers:
        need = int(headers["content-length"])
        while len(rest) < need:
            rest += more()
        body, rest = rest[:need], rest[need:]
        decoded = body
    elif headers.get("transfer-encoding", "").lower() == "chunked":
        body, decoded = b"", b""
        while True:
            while b"\r\n" not in rest:
                rest += more()
            size_line, rest = rest.split(b"\r\n", 1)
            size = int(size_line.split(b";")[0], 16)
            while len(rest) < size + 2:
                rest += more()
            body += size_line + b"\r\n" + rest[:size + 2]
            decoded += rest[:size]
            rest = rest[size + 2:]
            if size == 0:
                break
    else:
        body = decoded = b""
    return head + b"\r\n\r\n", method, target, headers, body, decoded, rest


def answer(client, status, reason, body, ctype="application/json"):
    client.sendall(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(body)}\r\n"
                   f"Connection: close\r\n\r\n".encode() + body)


def inject(client, stage):
    answer(client, 500, "Internal Server Error",
           json.dumps({"message": f"c018 injected failure at {stage}"}).encode())


def pipe(source, sink):
    try:
        while True:
            data = source.recv(65536)
            if not data:
                break
            sink.sendall(data)
    except OSError:
        pass
    finally:
        try:
            sink.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def forward(client, upstream_path, raw):
    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    up.connect(upstream_path)
    up.sendall(raw)

    def from_client():
        pipe(client, up)
        # A reader that went away (a cancelled pull) closes the Engine connection too.
        try:
            up.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    t = threading.Thread(target=from_client, daemon=True)
    t.start()
    pipe(up, client)
    try:
        client.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    t.join(timeout=5)
    up.close()


def upstream_call(upstream_path, raw):
    """Send one request and read the whole answer."""
    up = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    up.settimeout(120)
    up.connect(upstream_path)
    up.sendall(raw)
    r = http.client.HTTPResponse(up)
    r.begin()
    body = r.read()
    up.close()
    return r.status, r.reason, r.getheader("Content-Type", "application/json"), body


def handle(machine, upstream, client):
    try:
        request = read_request(client)
        if request is None:
            return
        head, method, target, headers, body, decoded, rest = request
        raw = head + body + rest
        arrived = time.time()
        url = urllib.parse.urlsplit(target)
        path = url.path
        if path.startswith("/v1."):
            path = "/" + path.split("/", 2)[2]
        query = dict(urllib.parse.parse_qsl(url.query))
        parts = path.strip("/").split("/")

        if method == "POST" and path == "/images/create":
            repo, tag = query.get("fromImage", ""), query.get("tag", "")
            row = {"t": arrived, "m": machine, "op": "pull", "image": repo, "digest": tag}
            if not failing(tag):
                log(row)
                return forward(client, upstream, raw)
            with lock:
                first = (machine, tag) not in pull_failed
                pull_failed.add((machine, tag))
            if first:
                keys = view_allocations(machine, tag)
                with lock:
                    for k in keys:
                        failures[(machine, *k)] = failures.get((machine, *k), 0) + 1
                row.update(injected="pull", waiting=[list(k) for k in keys], answered=time.time())
                log(row)
                return inject(client, "pull")
            log(row)
            return forward(client, upstream, raw)

        if method == "POST" and path == "/containers/create":
            spec = json.loads(decoded or b"{}")
            labels = spec.get("Labels") or {}
            ref = spec.get("Image", "")
            digest = ref.split("@", 1)[1] if "@" in ref else ""
            if "nca.alloc" not in labels:
                return forward(client, upstream, raw)
            key = (labels["nca.alloc"], int(labels.get("nca.generation", -1)), int(labels.get("nca.allocated_at", -1)))
            row = {"t": arrived, "m": machine, "op": "create", "alloc": key[0], "gen": key[1], "at": key[2],
                   "image": ref, "digest": digest, "name": query.get("name"), "env_sha": env_sha(spec.get("Env"))}
            if failing(digest):
                with lock:
                    fail = failures.get((machine, *key), 0) == 0
                    if fail:
                        failures[(machine, *key)] = 1
                if fail:
                    row.update(injected="create", answered=time.time())
                    log(row)
                    return inject(client, "create")
            status, reason, ctype, answer_body = upstream_call(upstream, raw)
            row["status"] = status
            if status == 201:
                cid = json.loads(answer_body)["Id"]
                code, doc = docker_get(upstream, f"/containers/{cid}/json")
                row.update(cid=cid, inspect_status=code, image_id=doc.get("Image"),
                           config_image=(doc.get("Config") or {}).get("Image"),
                           inspect_sha=env_sha((doc.get("Config") or {}).get("Env")),
                           label_gen=((doc.get("Config") or {}).get("Labels") or {}).get("nca.generation"))
                with lock:
                    containers[(machine, cid)] = {"key": key, "digest": digest}
            row["answered"] = time.time()
            log(row)
            return answer(client, status, reason, answer_body, ctype)

        if len(parts) == 3 and parts[0] == "containers" and method == "POST" and parts[2] in ("start", "stop"):
            cid = parts[1]
            with lock:
                known = containers.get((machine, cid))
            if known is None:
                return forward(client, upstream, raw)
            key, digest = known["key"], known["digest"]
            row = {"t": arrived, "m": machine, "op": parts[2], "alloc": key[0], "gen": key[1], "at": key[2],
                   "cid": cid, "digest": digest}
            if parts[2] == "start" and failing(digest):
                with lock:
                    fail = failures.get((machine, *key), 0) < 2
                    if fail:
                        failures[(machine, *key)] = failures.get((machine, *key), 0) + 1
                if fail:
                    row.update(injected="start", answered=time.time())
                    log(row)
                    return inject(client, "start")
            status, reason, ctype, answer_body = upstream_call(upstream, raw)
            row.update(status=status, answered=time.time())
            log(row)
            return answer(client, status, reason, answer_body, ctype)

        if len(parts) == 2 and parts[0] == "containers" and method == "DELETE":
            with lock:
                known = containers.get((machine, parts[1]))
            if known is not None:
                key = known["key"]
                log({"t": arrived, "m": machine, "op": "remove", "alloc": key[0], "gen": key[1], "at": key[2],
                     "cid": parts[1]})
        return forward(client, upstream, raw)
    except Exception as e:  # a proxy fault is written down and judged: it must be none
        log({"t": time.time(), "m": machine, "op": "proxy-error", "error": f"{type(e).__name__}: {e}"[:300]})
    finally:
        client.close()


def serve(machine):
    pid = subprocess.run(["docker", "inspect", "-f", "{{.State.Pid}}", f"{PREFIX}-{machine}"],
                         capture_output=True, text=True, check=True).stdout.strip()
    listen = f"/proc/{pid}/root/run/{SOCKET_NAME}"
    upstream = f"/proc/{pid}/root/run/docker.sock"
    if os.path.exists(listen):
        os.unlink(listen)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(listen)
    os.chmod(listen, 0o600)
    server.listen(128)

    def loop():
        while True:
            client, _ = server.accept()
            threading.Thread(target=handle, args=(machine, upstream, client), daemon=True).start()

    threading.Thread(target=loop, daemon=True).start()


for name in MACHINES:
    serve(name)
os.chmod(os.path.join(OUT, "attempts.jsonl"), 0o644)
print(f"proxy up for {','.join(MACHINES)}", flush=True)
while True:
    time.sleep(3600)
