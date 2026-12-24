#!/usr/bin/env python3
"""CON-013: a proxy on every machine's Docker socket that makes start attempts fail and records them.

    sudo python3 -I proxy.py OUT_DIR PREFIX m1,m2,... REGISTRY_HOST_PORT

One listening socket per machine at /run/nca-c013.sock inside the machine (reached from the host
through /proc/<pid>/root), forwarding to the machine's /run/docker.sock. The daemon is pointed at it
with `docker_socket` in /etc/nca/config.json. Everything is passed through unchanged except, for the
images listed in OUT_DIR/images.json, the first two start attempts of every allocation:

  attempt 1  fails at the first change it asks of Docker: the pull (`POST /images/create`, by digest)
             when the image is not on the machine, else `POST /containers/create`;
  attempt 2  fails at `POST /containers/{id}/start`, so a created, never started container stays.

Before a failure is answered, the tag of that generation's image is moved in the registry to a
manifest that no generation pinned. An allocation is the triple of the labels nca.alloc,
nca.generation and nca.allocated_at. A pull names no allocation: a failed pull counts as attempt 1 of
every allocation of that digest that the machine's own view lists as active at that moment.

OUT_DIR/attempts.jsonl gets one line per pull, create and start (and stop and remove) with the time
the request arrived. For every create that reaches Docker, the new container is inspected before the
answer is passed on, so no created container goes unseen.
"""
import collections
import copy
import hashlib
import http.client
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

OUT, PREFIX, MACHINES, REGISTRY = sys.argv[1], sys.argv[2], sys.argv[3].split(","), sys.argv[4]
SOCKET_NAME = "nca-c013.sock"

lock = threading.Lock()
log_file = open(os.path.join(OUT, "attempts.jsonl"), "a", buffering=1)
images = {"digests": {}, "repos": {}}
images_mtime = 0.0
failures = {}          # (machine, alloc, generation, allocated_at) -> failed attempts so far
pull_failed = set()    # (machine, digest)
held_rounds = set()    # repositories of the directed rounds whose start was held
containers = {}        # (machine, container id) -> the create's facts
moves = {}             # (repo, tag) -> number of moves
current_digest = {}    # (repo, tag) -> digest the registry holds under the tag now
tag_locks = collections.defaultdict(threading.Lock)   # one move of a tag at a time


def log(row):
    with lock:
        log_file.write(json.dumps(row, separators=(",", ":")) + "\n")


def reload_images():
    global images, images_mtime
    path = os.path.join(OUT, "images.json")
    try:
        mtime = os.stat(path).st_mtime_ns
        if mtime != images_mtime:
            with open(path) as f:
                images = json.load(f)
            images_mtime = mtime
    except (OSError, ValueError):
        pass


def image_of(digest):
    if digest not in images["digests"]:
        reload_images()
    return images["digests"].get(digest)


def ident(repository, reference):
    """The pinned digest of the image a request names: by its digest, or by its tag (a product that
    starts by tag is the control; its attempts fail and its tag moves all the same)."""
    if reference.startswith("sha256:"):
        return reference
    name = repository.split("/", 1)[1] if "/" in repository else repository
    key = f"{name}:{reference or 'latest'}"
    if key not in images.get("tags", {}):
        reload_images()
    return images.get("tags", {}).get(key, "")


def split_reference(ref):
    """`repo[:tag][@digest]` -> (repo, digest or "", tag or "")."""
    named, _, digest = ref.partition("@")
    head, _, last = named.rpartition("/")
    name, _, tag = last.partition(":")
    return (f"{head}/{name}" if head else name), digest, tag


def is_directed(digest):
    img = image_of(digest)
    return bool(img and img.get("directed"))


def fail_delay(*key):
    """The seeded time a failed attempt takes to answer: 0 to 2 s."""
    seed = int.from_bytes(hashlib.sha256(repr(key).encode()).digest()[:8], "big")
    time.sleep(random.Random(seed).uniform(0, 2.0))


def hold_wanted(digest):
    """Whether this is the start that the directed round asks to hold."""
    img = image_of(digest)
    try:
        with open(os.path.join(OUT, "hold.json")) as f:
            want = json.load(f)
    except (OSError, ValueError):
        return False
    if not img or img["repo"] != want["repo"] or img["tag"] != want["tag"]:
        return False
    with lock:
        if want["repo"] in held_rounds:
            return False
        held_rounds.add(want["repo"])
    return True


def view_lists(machine, digest, key):
    return key in view_allocations(machine, digest)


# -- the registry ---------------------------------------------------------------------------------

def reg(method, path, body=None, headers=None):
    url = path if path.startswith("http") else f"http://{REGISTRY}{path}"
    req = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.headers, r.read()


def upload_blob(repo, data):
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    headers, _ = reg("POST", f"/v2/{repo}/blobs/uploads/", b"")
    location = headers["Location"]
    sep = "&" if "?" in location else "?"
    reg("PUT", f"{location}{sep}digest={digest}", data, {"Content-Type": "application/octet-stream"})
    return digest


def move_tag(digest):
    """Point the tag of the image with `digest` at a new manifest. Returns the move."""
    img = image_of(digest)
    repo, tag = img["repo"], img["tag"]
    with lock:
        tag_lock = tag_locks[(repo, tag)]
    with tag_lock:
        n = moves[(repo, tag)] = moves.get((repo, tag), 0) + 1
        before = current_digest.get((repo, tag), digest)
        base = images["repos"][repo]
        config = copy.deepcopy(base["config"])
        config.setdefault("config", {})["Labels"] = {"c013": f"{repo}:{tag} move {n}"}
        blob = json.dumps(config, separators=(",", ":")).encode()
        manifest = copy.deepcopy(base["manifest"])
        manifest["config"] = dict(manifest["config"], digest=upload_blob(repo, blob), size=len(blob))
        body = json.dumps(manifest, separators=(",", ":")).encode()
        reg("PUT", f"/v2/{repo}/manifests/{tag}", body, {"Content-Type": manifest["mediaType"]})
        headers, _ = reg("HEAD", f"/v2/{repo}/manifests/{tag}", headers={"Accept": manifest["mediaType"]})
        after = current_digest[(repo, tag)] = headers["Docker-Content-Digest"]
    if after != "sha256:" + hashlib.sha256(body).hexdigest():
        raise RuntimeError(f"{repo}:{tag} does not answer the manifest just pushed")
    return {"repo": repo, "tag": tag, "n": n, "from": before, "to": after}


# -- the machine ----------------------------------------------------------------------------------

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
           json.dumps({"message": f"c013 injected failure at {stage}"}).encode())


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
            repo, reference = query.get("fromImage", ""), query.get("tag", "")
            row = {"t": arrived, "m": machine, "op": "pull", "image": repo, "digest": reference}
            tag = ident(repo, reference)
            if image_of(tag) is None or is_directed(tag):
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
                row.update(injected="pull", waiting=[list(k) for k in keys], move=move_tag(tag))
                fail_delay(machine, "pull", repo, reference)
                row["answered"] = time.time()
                log(row)
                return inject(client, "pull")
            log(row)
            return forward(client, upstream, raw)

        if method == "POST" and path == "/containers/create":
            spec = json.loads(decoded or b"{}")
            labels = spec.get("Labels") or {}
            ref = spec.get("Image", "")
            repository, by, ref_tag = split_reference(ref)
            digest = ident(repository, by or ref_tag)
            if "nca.alloc" not in labels:
                return forward(client, upstream, raw)
            key = (labels["nca.alloc"], int(labels.get("nca.generation", -1)), int(labels.get("nca.allocated_at", -1)))
            row = {"t": arrived, "m": machine, "op": "create", "alloc": key[0], "gen": key[1], "at": key[2],
                   "image": ref, "digest": by, "name": query.get("name"),
                   "runtime": (spec.get("HostConfig") or {}).get("Runtime") or "runc"}
            if image_of(digest) is not None and not is_directed(digest):
                with lock:
                    fail = failures.get((machine, *key), 0) == 0
                    if fail:
                        failures[(machine, *key)] = 1
                if fail:
                    row.update(injected="create", move=move_tag(digest))
                    fail_delay(key, "create")
                    row["answered"] = time.time()
                    log(row)
                    return inject(client, "create")
            status, reason, ctype, answer_body = upstream_call(upstream, raw)
            row["status"] = status
            if status == 201:
                cid = json.loads(answer_body)["Id"]
                code, doc = docker_get(upstream, f"/containers/{cid}/json")
                row.update(cid=cid, inspect_status=code, image_id=doc.get("Image"),
                           config_image=(doc.get("Config") or {}).get("Image"),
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
            if parts[2] == "start" and is_directed(digest) and hold_wanted(digest):
                log(dict(row, op="held"))
                end = time.time() + 30
                dropped = False
                while time.time() < end and not dropped:
                    dropped = not view_lists(machine, digest, key)
                    if not dropped:
                        time.sleep(0.05)
                log(dict(row, op="released", t=time.time(), view_dropped=dropped))
                row.update(injected="start", answered=time.time())
                log(row)
                return inject(client, "start")
            if parts[2] == "start" and image_of(digest) is not None and not is_directed(digest):
                with lock:
                    fail = failures.get((machine, *key), 0) < 2
                    if fail:
                        failures[(machine, *key)] = failures.get((machine, *key), 0) + 1
                if fail:
                    row.update(injected="start", move=move_tag(digest))
                    fail_delay(key, "start")
                    row["answered"] = time.time()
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
