#!/usr/bin/env python3
"""PYCOR-036: image tags are pinned at deploy and move only on refresh (SDK 1.2.2, admin API v3).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag pn] [--parts x,live]
    python3 check.py --prepare      start the private registry (htpasswd, TLS) of the cluster, once per cluster
    python3 check.py --cleanup      remove it and what it made on the host (exact names)

Parts: x = scripted part (shared/endpoint.py, no cluster), live = the live cluster of ``~/nca123/bin/live`` (3 controllers and a
worker) with a recording proxy in front of m1. $NCA_SDK_SRC selects the SDK under test. The expectations are in expectations.md,
committed before the first run. The admin key and the registry password are read in memory and never printed.
"""

from __future__ import annotations

import argparse
import ast
import base64
import http.client
import json
import os
import re
import secrets as pysecrets
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-036"))
ap.add_argument("--tag", default="pn")
ap.add_argument("--parts", default="x,live")
ap.add_argument("--prepare", action="store_true")
ap.add_argument("--cleanup", action="store_true")
ARGS = ap.parse_args()
PARTS = set(ARGS.parts.split(","))
FULL = "live" in PARTS
TAG = ARGS.tag
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

import endpoint as E  # noqa: E402  (shared/endpoint.py)
import live  # noqa: E402  (shared/live.py: LIVE_PREFIX, LIVE_SUBNET_PREFIX)

nca = E.use_sdk()
App, Job, PrivateImage, Login, Secret = nca.App, nca.Job, nca.PrivateImage, nca.Login, nca.Secret

FAILS: list[str] = []
NEXP = [0]
LOCK = threading.Lock()


def say(text: str) -> None:
    print(text, flush=True)


def expect(cond: bool, what: str) -> bool:
    with LOCK:
        NEXP[0] += 1
        if not cond:
            FAILS.append(what)
    say(("ok   " if cond else "FAIL ") + what)
    return bool(cond)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def cname(exc) -> str:
    return "none" if exc is None else type(exc).__name__


# ══ the scripted part ═══════════════════════════════════════════════════════════════════════════════════════

FORMS = [
    ("F1", "nginx"),
    ("F2", "nginx:1.27"),
    ("F3", "registry.example.com:5000/team/app:v1"),
    ("F4", "ghcr.io/acme/web@sha256:" + "ab" * 32),
]


def err_body(code: str, message: str, rid: str, path: str | None = None) -> dict:
    envelope = {"code": code, "message": message, "request_id": rid}
    if path:
        envelope["path"] = path
    return {"error": envelope}


def mkapp(image, app_id: str = "x2"):
    return App(app_id, image=image)


def given_string(image) -> str:
    return image.ref if isinstance(image, PrivateImage) else image


def sent_image(spec: dict) -> str | None:
    image = spec.get("image")
    return image.get("ref") if isinstance(image, dict) else image


def package_walk():
    """Public names of a Cluster and of the collections it exposes, and of the package, for X1."""
    import importlib
    import inspect
    import pkgutil

    pkg = sys.modules["nabedra_container_apps"]
    with E.Endpoint() as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        top = [n for n in dir(cluster) if not n.startswith("_")]
        collections = {}
        methods = list(top)
        for name in top:
            obj = getattr(cluster, name)
            if callable(obj):
                continue
            sub = [n for n in dir(obj) if not n.startswith("_")]
            collections[name] = sub
            methods += [f"{name}.{n}" for n in sub]
        cluster.close()
    modules = [pkg]
    for info in pkgutil.walk_packages(pkg.__path__, pkg.__name__ + "."):
        modules.append(importlib.import_module(info.name))
    names = []
    for module in modules:
        for name, value in vars(module).items():
            if name.startswith("_"):
                continue
            names.append(f"{module.__name__}.{name}")
            if inspect.isclass(value) and value.__module__.startswith(pkg.__name__):
                names += [f"{module.__name__}.{name}.{n}" for n in vars(value) if not n.startswith("_")]
    return top, collections, methods, sorted(set(names)), Path(pkg.__file__).parent


def x1() -> None:
    say("== X1 introspection: images.resolve is gone ==")
    top, collections, methods, names, root = package_walk()
    # a name with "resolved" is the replacement's own field (Preview.resolved_images, Revision.resolved_images): not counted
    resolve = lambda n: "resolve" in n.lower().replace("resolved", "")  # noqa: E731
    hit = lambda n: "image" in n.lower() or resolve(n)  # noqa: E731
    expect(not [n for n in top if hit(n)], f"X1a no public name of Cluster contains image or resolve ({len(top)} names: {top})")
    bad = {c: [n for n in sub if hit(n)] for c, sub in collections.items() if [n for n in sub if hit(n)]}
    expect(not bad, f"X1b no collection of the Cluster has a public name with image or resolve ({len(collections)} collections, "
                    f"{len(methods)} public names walked; found {bad})")
    bad = [n for n in names if resolve(n)]
    expect(not bad, f"X1c no public name of the package or its public classes contains resolve ({len(names)} names walked; found {bad})")
    code_hits, doc_hits = [], []
    for path in sorted(root.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        tree = ast.parse(text)
        docs = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
                first = node.body[0]
                if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                    docs.add(id(first.value))
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
                if "/v3/images" in node.value or "images:resolve" in node.value:
                    code_hits.append(f"{path.name}:{node.lineno}")
        for number, line in enumerate(text.splitlines(), 1):
            if re.search(r"images[.:]resolve", line):
                doc_hits.append(f"{path.name}:{number}: {line.strip()[:110]}")
    expect(not code_hits, f"X1d no code string constant names /v3/images or images:resolve (found {code_hits})")
    say(f"note X1 lines of the package that still name images.resolve or images:resolve (docstrings or comments): {doc_hits}")


def scripted() -> None:
    say("== scripted part ==")
    x1()
    calls = {
        "deploy": (lambda c, img: c.deploy(mkapp(img)), 0, False),
        "preview": (lambda c, img: c.deploy(mkapp(img), dry_run=True), 0, True),
        "batch": (lambda c, img: c.deploy(Job("x2j", image="busybox", command=["true"]), mkapp(img)), 1, False),
    }
    forms = FORMS + [("P5", PrivateImage("registry.example.com:5000/team/app:v1",
                                         credentials=Login(username="bot", password=Secret("regpw"))))]
    with E.Endpoint(names=["cluster.example.com"]) as ep:
        n = 0
        for call_name, (call, idx, preview) in calls.items():
            for form, image in forms:
                n += 1
                rid, path = f"req_x2_{n}", f"resources[{idx}].image"
                ep.clear()
                ep.on("POST", "/v3/deploy", E.ok(err_body("invalid", "scripted: image refused", rid, path), status=400))
                c = nca.Cluster(ep.url, api_key=ep.api_key)
                _, exc = attempt(lambda: call(c, image))
                c.close()
                posts = [r for r in ep.log if r.path == "/v3/deploy"]
                others = [(r.method, r.path) for r in ep.log if r.path != "/v3/deploy"]
                body = posts[0].json() if posts else {}
                spec = (body.get("resources") or [{}] * (idx + 1))[idx].get("spec", {}) if posts else {}
                ok = (type(exc) is nca.ValidationError and getattr(exc, "path", None) == path
                      and getattr(exc, "request_id", None) == rid and exc.status == 400 and exc.code == "invalid"
                      and len(posts) == 1 and others in ([], [("GET", "/v3/info")])
                      and sent_image(spec) == given_string(image)
                      and body.get("refresh_images") is False and body.get("dry_run") is preview)
                expect(ok, f"X2 {call_name} {form} {given_string(image)!r}: class {cname(exc)}, path {getattr(exc, 'path', None)!r}, "
                           f"request id {getattr(exc, 'request_id', None)!r}, POST /v3/deploy {len(posts)}, other requests {others}, "
                           f"image sent {sent_image(spec)!r}, refresh_images {body.get('refresh_images')}, dry_run {body.get('dry_run')}")
        for call_name, (call, idx, _) in calls.items():
            for status, code, cls in ((404, "not_found", nca.NotFoundError), (401, "unauthenticated", nca.AuthenticationError)):
                n += 1
                rid, path = f"req_x3_{n}", f"resources[{idx}].image"
                ep.clear()
                ep.on("POST", "/v3/deploy", E.ok(err_body(code, "scripted answer", rid, path), status=status))
                c = nca.Cluster(ep.url, api_key=ep.api_key)
                _, exc = attempt(lambda: call(c, "nginx:1.27"))
                c.close()
                posts = [r for r in ep.log if r.path == "/v3/deploy"]
                expect(type(exc) is cls and len(posts) == 1 and getattr(exc, "request_id", None) == rid
                       and getattr(exc, "path", None) == path,
                       f"X3 {call_name} answer {status} {code}: class {cname(exc)} (want {cls.__name__}), POST /v3/deploy {len(posts)}, "
                       f"request id {getattr(exc, 'request_id', None)!r}, path {getattr(exc, 'path', None)!r}")
        ep.clear()
        ep.on("POST", "/v3/deploy", E.ok(err_body("invalid", "scripted", "req_x4", "resources[0].image"), status=400))
        c = nca.Cluster(ep.url, api_key=ep.api_key)
        attempt(lambda: c.deploy(mkapp("nginx")))
        attempt(lambda: c.deploy(mkapp("nginx"), refresh_images=True))
        posts = [r.json() for r in ep.log if r.path == "/v3/deploy"]
        flags = [p.get("refresh_images") for p in posts]
        expect(flags == [False, True], f"X4 refresh_images in the body: default call {flags[:1]}, refresh_images=True call {flags[1:]} (2 requests: {len(posts)})")
        pins = {"app/a": {"nginx:1.27": "nginx@sha256:" + "cd" * 32}}
        ep.clear()
        ep.on("POST", "/v3/deploy", E.ok({"changes": [], "resolved_images": pins, "review_token": "t"}))
        preview, exc = attempt(lambda: c.deploy(mkapp("nginx:1.27", "a"), dry_run=True))
        expect(exc is None and preview.resolved_images == pins,
               f"X4 a scripted preview answer is read as the same resolved_images map: {getattr(preview, 'resolved_images', None)} ({cname(exc)})")
        c.close()


# ══ the live part ═══════════════════════════════════════════════════════════════════════════════════════════

PREFIX, SUBNET = live.PREFIX, live.SUBNET
REG = f"{SUBNET}.29:5000"
PRIV = f"{SUBNET}.28:5000"
DEAD = f"{SUBNET}.29:5999"
NET = f"{PREFIX}-net"
AUTHREG = f"{PREFIX}-authreg"
PRIVDIR = Path(live.WORK) / "priv"
MACHINES = ["m1", "m2", "m3", "m4"]
CTRL = ["m1", "m2", "m4"]
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])


def sh(*cmd, input=None, env=None, check=True, timeout=300) -> str:
    done = subprocess.run(list(cmd), input=input, capture_output=True, text=True, env=env, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


def host_port(container: str) -> str:
    return sh("docker", "port", container, "5000/tcp").splitlines()[0].strip()


def prepare() -> None:
    """The private registry: htpasswd, TLS with its own CA (installed in the machines' Docker), one image pushed."""
    PRIVDIR.mkdir(parents=True, exist_ok=True)
    os.chmod(PRIVDIR, 0o700)

    def ossl(*args):
        sh("openssl", *args)

    ec = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes"]
    os.chdir(PRIVDIR)
    ossl("req", "-x509", *ec, "-days", "2", "-keyout", "ca.key", "-out", "ca.pem", "-subj", "/CN=nca-bl-pycor036-ca",
         "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    ossl("req", *ec, "-keyout", "srv.key", "-out", "srv.csr", "-subj", "/CN=nca-bl-pycor036-authreg")
    (PRIVDIR / "srv.ext").write_text(
        "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n"
        f"subjectAltName=IP:{PRIV.split(':')[0]},IP:127.0.0.1\n")
    ossl("x509", "-req", "-in", "srv.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.pem",
         "-extfile", "srv.ext", "-days", "2")
    user, password = "nca-pn-bot", pysecrets.token_hex(12)
    py312 = shutil.which("python3.12") or os.path.expanduser("~/.local/bin/python3.12")
    digest = sh(py312, "-c", "import crypt,sys;print(crypt.crypt(sys.stdin.read().strip(), crypt.mksalt(crypt.METHOD_BLOWFISH)))",
                input=password).strip()
    (PRIVDIR / "htpasswd").write_text(f"{user}:{digest}\n")
    cred = PRIVDIR / "cred.json"
    cred.write_text(json.dumps({"user": user, "password": password}))
    os.chmod(cred, 0o600)
    sh("docker", "run", "-d", "--name", AUTHREG, "--network", NET, "--ip", PRIV.split(":")[0], "-p", "127.0.0.1::5000",
       "-v", f"{PRIVDIR}:/auth:ro", "-e", "REGISTRY_AUTH=htpasswd", "-e", "REGISTRY_AUTH_HTPASSWD_REALM=nca",
       "-e", "REGISTRY_AUTH_HTPASSWD_PATH=/auth/htpasswd", "-e", "REGISTRY_HTTP_TLS_CERTIFICATE=/auth/srv.pem",
       "-e", "REGISTRY_HTTP_TLS_KEY=/auth/srv.key", "registry:2.8.3")
    port = host_port(AUTHREG)
    unverified = ssl._create_unverified_context()
    end = time.monotonic() + 30
    status = None
    while time.monotonic() < end:
        try:
            urllib.request.urlopen(f"https://{port}/v2/", context=unverified, timeout=3)
        except urllib.error.HTTPError as exc:
            status = exc.code
            break
        except OSError:
            time.sleep(1)
    say(f"private registry {PRIV}: anonymous GET /v2/ answers {status}")
    ca = (PRIVDIR / "ca.pem").read_text()
    for machine in MACHINES:
        live.mx(machine, "sh", "-c", f"mkdir -p /etc/docker/certs.d/{PRIV} && cat > /etc/docker/certs.d/{PRIV}/ca.crt", input=ca)
    cfg = tempfile.mkdtemp(prefix="nca-bl-pycor036-dockercfg-")
    try:
        env = {**os.environ, "DOCKER_CONFIG": cfg}
        ref = f"{port}/priv/app:1"
        sh("docker", "tag", "busybox:stable", ref)
        sh("docker", "login", port, "-u", user, "--password-stdin", input=password, env=env)
        pushed = sh("docker", "push", ref, env=env)
        sh("docker", "logout", port, env=env, check=False)
        say("private image pushed: " + ", ".join(re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed)))
    finally:
        shutil.rmtree(cfg, ignore_errors=True)


def cleanup() -> None:
    port = None
    try:
        port = host_port(AUTHREG)
    except Exception:  # noqa: BLE001
        pass
    sh("docker", "rm", "-fv", AUTHREG, check=False)
    if port:
        sh("docker", "rmi", f"{port}/priv/app:1", check=False)
    shutil.rmtree(PRIVDIR, ignore_errors=True)
    say("private registry removed")


# ── registry reads ───────────────────────────────────────────────────────────────────────────────────────

def registry_get(port: str, repo: str, ref: str, *, method="GET", auth=None, tls=False):
    url = f"{'https' if tls else 'http'}://{port}/v2/{repo}/manifests/{ref}"
    req = urllib.request.Request(url, method=method, headers={"Accept": ACCEPT})
    if auth:
        req.add_header("Authorization", "Basic " + base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode())
    ctx = ssl._create_unverified_context() if tls else None
    with urllib.request.urlopen(req, context=ctx, timeout=20) as resp:
        return resp.headers.get("Docker-Content-Digest"), resp.read()


def config_digest(port: str, repo: str, digest: str, **kw) -> str | None:
    """The config digest of the manifest of ``digest`` (through an index, the linux manifest of this machine's architecture)."""
    _, body = registry_get(port, repo, digest, **kw)
    doc = json.loads(body)
    if "manifests" in doc:
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
        pick = [m for m in doc["manifests"] if m.get("platform", {}).get("os") == "linux"
                and m.get("platform", {}).get("architecture") == arch]
        if not pick:
            return None
        return config_digest(port, repo, pick[0]["digest"], **kw)
    return doc.get("config", {}).get("digest")


# ── the recording proxy (the SDK talks to it, it forwards to m1 with the admin key) ──────────────────────

class Proxy:
    def __init__(self, ca_pem: str, cluster_id: str, host: str, admin_key: str):
        self.host, self.admin_key = host, admin_key
        self.ctx = ssl.create_default_context(cadata=ca_pem)
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.events: list[dict] = []
        self.lock = threading.Lock()

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.admin_key
        conn = http.client.HTTPSConnection(self.host, live.ADMIN_PORT, context=self.ctx, timeout=300)
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders() if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        event = {"method": request.method, "path": request.path, "status": status, "idem": request.header("Idempotency-Key"),
                 "rid_header": next((v for k, v in back.items() if k.lower() == "x-request-id"), None), "t": round(time.time(), 3)}
        if request.method == "POST" and request.path == "/v3/deploy":
            try:
                sent = json.loads(request.body)
                event["refresh_images"] = sent.get("refresh_images")
                event["dry_run"] = sent.get("dry_run")
                event["images"] = [sent_image(r.get("spec", {})) for r in sent.get("resources", [])]
            except ValueError:
                pass
        if status >= 400:
            try:
                envelope = json.loads(body).get("error", {})
                event.update(code=envelope.get("code"), rid_body=envelope.get("request_id"), err_path=envelope.get("path"))
            except ValueError:
                pass
        with self.lock:
            self.events.append(event)
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)

    def since(self, mark: int) -> list[dict]:
        with self.lock:
            return self.events[mark:]


# ── reads of the cluster and of the machines ─────────────────────────────────────────────────────────────

def all_containers(app_id: str, running_only=False) -> list[tuple[str, str, str]]:
    found = []
    for machine in MACHINES:
        args = ["docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"] + ([] if running_only else ["-a"])
        for line in live.mx(machine, *args).splitlines():
            cid, _, name = line.partition(" ")
            if name.startswith(f"nca-{app_id}-"):
                found.append((machine, cid, name))
    return sorted(found)


def snapshot(c, app_id: str) -> dict:
    status = c.apps.status(app_id)
    pods = c.apps.pods(app_id)
    return {"cluster_rev": c.status().revision, "app_rev": status.revision, "generation": status.generation,
            "history": [h.id for h in c.apps.history(app_id)],
            "pods": sorted((p.id, p.generation, p.image) for p in pods),
            "containers": all_containers(app_id)}


def differs(a: dict, b: dict) -> str:
    return ", ".join(f"{k}: {b.get(k)} -> {a.get(k)}" for k in a if a[k] != b.get(k)) or "-"


def events_after(c, cursor: int) -> list[dict]:
    items = c._transport.paginate("/v3/events", query=[("types", "app.*,pod.*"), ("cursor", cursor)])
    return [e for e in items if e["id"] > cursor]


def cursor_now(c) -> int:
    return max([e["id"] for e in events_after(c, 0)], default=0)


def wait_gone(c, app_ids, seconds=90) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        left = 0
        for app_id in app_ids:
            try:
                left += len(c.apps.pods(app_id))
            except nca.NotFoundError:
                pass
        if left == 0:
            return True
        time.sleep(2)
    return False


def proof(machine: str, cid: str) -> dict:
    """What a running container really is: its image id on the machine, that image's repo digests, the marker file in it."""
    image_id = live.mx(machine, "docker", "inspect", "--format", "{{.Image}}", cid).strip()
    digests = json.loads(live.mx(machine, "docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id))
    marker = live.mx(machine, "docker", "exec", cid, "cat", "/marker", check=False).strip()
    return {"machine": machine, "cid": cid[:12], "image_id": image_id, "repo_digests": digests, "marker": marker}


class Images:
    """D1, D2, D3: three images of different content pushed under one tag of one repository, in turn."""

    def __init__(self, tag: str):
        self.port = host_port(f"{PREFIX}-registry")
        self.name = f"live/pin-{tag}"
        self.repo = f"{REG}/{self.name}"
        self.local = f"{self.port}/{self.name}:stable"
        self.d: dict[int, str] = {}
        self.cfg: dict[int, str | None] = {}
        self.local_ids: list[str] = []
        self.push_digest: dict[int, str | None] = {}

    def marker(self, k: int) -> str:
        return f"D{k}-{TAG}"

    def push(self, k: int) -> None:
        dockerfile = f"FROM busybox:stable\nRUN echo {self.marker(k)} > /marker\n"
        self.local_ids.append(sh("docker", "build", "-q", "-t", self.local, "-", input=dockerfile).strip())
        pushed = sh("docker", "push", self.local)
        found = re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed)
        self.push_digest[k] = found[-1] if found else None
        digest, _ = registry_get(self.port, self.name, "stable", method="HEAD")
        self.d[k] = digest
        self.cfg[k] = config_digest(self.port, self.name, digest)
        say(f"images: D{k} pushed under {self.name}:stable, registry digest {digest}, docker push digest {self.push_digest[k]}, "
            f"config digest {self.cfg[k]}")

    def ref(self, k: int) -> str:
        return f"{self.repo}@{self.d[k]}"

    def drop(self) -> None:
        sh("docker", "rmi", self.local, check=False)
        for image_id in dict.fromkeys(self.local_ids):
            sh("docker", "rmi", image_id, check=False)


def live_part() -> None:
    say("== live part ==")
    admin_key = live.api_key()
    meta = json.loads(base64.urlsafe_b64decode(admin_key.split(".")[1] + "=" * (-len(admin_key.split(".")[1]) % 4)))
    direct = {m: nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=admin_key) for m in CTRL}
    admin = direct["m1"]
    proxy = Proxy(live.ca_pem(), meta["cluster_id"], live.ip_of("m1"), admin_key)
    proxy.ep.start()
    sdk = nca.Cluster(proxy.ep.url, api_key=proxy.ep.api_key)
    cred = json.loads((PRIVDIR / "cred.json").read_text())
    imgs = Images(TAG)
    app_id = f"{TAG}-app"
    stages: list[dict] = []
    try:
        info = admin.status()
        expect(info.quorum_available and len(info.voter_ids) == 3 and info.machine_count == 4,
               f"L0 cluster: voters {info.voter_ids}, quorum {info.quorum_available}, machines {info.machine_count}")

        def make(image=None, ident=None):
            return App(ident or app_id, image=image or f"{imgs.repo}:stable", command=["httpd", "-f", "-p", "8080", "-h", "/"],
                       reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", scale=2)

        def settle(dep, what, timeout="3m") -> bool:
            try:
                dep.wait_ready(timeout=timeout)
                return True
            except Exception as exc:  # noqa: BLE001
                say(f"note {what}: wait_ready raised {cname(exc)}: {str(exc)[:200]}")
                return False

        def running_proof(k: int, seconds=60) -> tuple[bool, str]:
            """Exactly 2 running containers of the app, each running image Dk (P, marker, and Q), within ``seconds``."""
            end = time.monotonic() + seconds
            rows: list[dict] = []
            good = False
            while True:
                rows = [proof(m, cid) for m, cid, _ in all_containers(app_id, running_only=True)]
                good = (len(rows) == 2 and all(f"{imgs.repo}@{imgs.d[k]}" in r["repo_digests"] and r["marker"] == imgs.marker(k)
                                               for r in rows))
                if good or time.monotonic() > end:
                    break
                time.sleep(3)
            q = all(r["image_id"] == imgs.cfg[k] for r in rows) and len(rows) == 2
            detail = "; ".join(f"{r['machine']} {r['cid']} image {r['image_id'][:19]} digests {[d.split('@')[1][:15] for d in r['repo_digests']]} "
                               f"marker {r['marker']!r}" for r in rows)
            expect(q, f"Q running image ids equal the config digest {str(imgs.cfg[k])[:19]} of D{k}: {[r['image_id'][:19] for r in rows]}")
            return good, detail

        def pods_images() -> list[tuple[int, str]]:
            return sorted((p.generation, p.image) for p in admin.apps.pods(app_id))

        for _once in (1,):  # stages 1 to 7; the part `refuse` skips them (harness trial of the refusals only)
            if not FULL:
                imgs.push(1)
                break
            # 1 ──────────────────────────────────────────────────────────────────────────────────────────
            imgs.push(1)
            expect(imgs.push_digest[1] == imgs.d[1], f"L1 D1: docker push digest equals the registry's ({imgs.push_digest[1]} / {imgs.d[1]})")
            mark = len(proxy.events)
            dep = sdk.deploy(make())
            expect(dep.action == "created", f"S1 deploy of {imgs.repo}:stable at D1: action {dep.action}")
            expect(settle(dep, "S1"), "S1 ready within 3 minutes")
            rev_first = dep.revision
            time.sleep(8)
            images = pods_images()
            expect(len(images) == 2 and all(img == imgs.ref(1) for _, img in images), f"S1 both Pod.image are REPO@d1: {images}")
            hist = admin.apps.history(app_id)
            expect(len(hist) == 1 and hist[0].resolved_images == {f"{imgs.repo}:stable": imgs.ref(1)},
                   f"S1 history newest resolved_images is the D1 pin: {hist[0].resolved_images if hist else None}")
            good, detail = running_proof(1)
            expect(good, f"S1 the 2 running containers run D1 (RepoDigests and marker): {detail}")
            first_revision = hist[-1].id
            base = snapshot(admin, app_id)
            say(f"base snapshot after S1: cluster_rev {base['cluster_rev']}, app_rev {base['app_rev']}, generation {base['generation']}, "
                f"history {base['history']}, pods {[p[0] for p in base['pods']]}")

            # 2 ──────────────────────────────────────────────────────────────────────────────────────────
            imgs.push(2)
            expect(len({imgs.d[1], imgs.d[2]}) == 2 and imgs.push_digest[2] == imgs.d[2], f"L2 D2 differs from D1 and docker push digest equals the registry's")
            for via in ("m1", "m2", "m4"):
                cursor = cursor_now(admin)
                mark = len(proxy.events)
                target = sdk if via == "m1" else direct[via]
                dep, exc = attempt(lambda: target.deploy(make()))
                snap = snapshot(admin, app_id)
                events = events_after(admin, cursor)
                posts = [e for e in proxy.since(mark) if e["path"] == "/v3/deploy" and e["method"] == "POST"]
                ok = (exc is None and dep.action == "unchanged" and not dep.changes and dep.revision == base["cluster_rev"]
                      and snap == base and not events)
                expect(ok, f"S2 identical redeploy via {via} with the tag at D2: {cname(exc)} action {getattr(dep, 'action', None)}, "
                           f"changes {len(getattr(dep, 'changes', []))}, revision {getattr(dep, 'revision', None)} (base {base['cluster_rev']}), "
                           f"snapshot {'equal' if snap == base else differs(snap, base)}, events {len(events)}")
                if via == "m1":
                    expect(len(posts) == 1 and posts[0]["refresh_images"] is False, f"S2 via m1: {len(posts)} POST /v3/deploy, refresh_images {[p.get('refresh_images') for p in posts]}")
            images = pods_images()
            expect(all(img == imgs.ref(1) for _, img in images), f"S2 Pod.image still REPO@d1: {images}")
            good, detail = running_proof(1, seconds=5)
            expect(good, f"S2 the running containers still run D1: {detail}")

            # 3 ──────────────────────────────────────────────────────────────────────────────────────────
            cursor = cursor_now(admin)
            mark = len(proxy.events)
            dep, exc = attempt(lambda: sdk.deploy(make(), refresh_images=True))
            posts = [e for e in proxy.since(mark) if e["path"] == "/v3/deploy" and e["method"] == "POST"]
            expect(exc is None and dep.action == "updated" and len(dep.changes) >= 1 and dep.revision == base["cluster_rev"] + 1
                   and posts and posts[0]["refresh_images"] is True,
                   f"S3 refresh_images=True: {cname(exc)} action {getattr(dep, 'action', None)}, changes {len(getattr(dep, 'changes', []))}, "
                   f"revision {getattr(dep, 'revision', None)} (before {base['cluster_rev']}), body refresh_images {[p.get('refresh_images') for p in posts]}")
            if dep is not None:
                expect(settle(dep, "S3"), "S3 rollout ready within 3 minutes")
            time.sleep(5)
            status = admin.apps.status(app_id)
            images = pods_images()
            expect(status.generation == base["generation"] + 1 and len(images) == 2
                   and all(g == status.generation and img == imgs.ref(2) for g, img in images),
                   f"S3 generation {status.generation} (before {base['generation']}); pods {images}")
            hist = admin.apps.history(app_id)
            expect(hist[0].resolved_images == {f"{imgs.repo}:stable": imgs.ref(2)}, f"S3 history newest resolved_images {hist[0].resolved_images}")
            good, detail = running_proof(2)
            expect(good, f"S3 the 2 running containers run D2: {detail}")
            time.sleep(10)
            after3 = snapshot(admin, app_id)
            say(f"snapshot after S3: cluster_rev {after3['cluster_rev']}, generation {after3['generation']}, events {len(events_after(admin, cursor))}")

            # 4 ──────────────────────────────────────────────────────────────────────────────────────────
            cursor = cursor_now(admin)
            mark = len(proxy.events)
            dep, exc = attempt(lambda: sdk.deploy(make(), refresh_images=True))
            snap = snapshot(admin, app_id)
            events = events_after(admin, cursor)
            posts = [e for e in proxy.since(mark) if e["path"] == "/v3/deploy" and e["method"] == "POST"]
            expect(exc is None and dep.action == "unchanged" and not dep.changes and dep.revision == after3["cluster_rev"]
                   and snap == after3 and not events and posts and posts[0]["refresh_images"] is True,
                   f"S4 refresh_images=True again (tag still D2): {cname(exc)} action {getattr(dep, 'action', None)}, "
                   f"revision {getattr(dep, 'revision', None)} (before {after3['cluster_rev']}), snapshot {'equal' if snap == after3 else differs(snap, after3)}, events {len(events)}")

            # 5 ──────────────────────────────────────────────────────────────────────────────────────────
            imgs.push(3)
            expect(len({imgs.d[1], imgs.d[2], imgs.d[3]}) == 3 and imgs.push_digest[3] == imgs.d[3], "L3 D3 differs from D1 and D2 and docker push digest equals the registry's")
            cursor = cursor_now(admin)
            dep, exc = attempt(lambda: sdk.deploy(make()))
            snap = snapshot(admin, app_id)
            events = events_after(admin, cursor)
            expect(exc is None and dep.action == "unchanged" and dep.revision == after3["cluster_rev"] and snap == after3 and not events
                   and all(img == imgs.ref(2) for _, img in pods_images()),
                   f"S5 identical redeploy with the tag at D3: {cname(exc)} action {getattr(dep, 'action', None)}, snapshot {'equal' if snap == after3 else differs(snap, after3)}, pods {pods_images()}")

            # 6 ──────────────────────────────────────────────────────────────────────────────────────────
            mark = len(proxy.events)
            dep, exc = attempt(lambda: sdk.apps.rollback(app_id, first_revision))
            expect(exc is None and dep.revision == after3["cluster_rev"] + 1,
                   f"S6 apps.rollback(first revision {first_revision}): {cname(exc)} action {getattr(dep, 'action', None)}, revision {getattr(dep, 'revision', None)} (before {after3['cluster_rev']})")
            if dep is not None:
                expect(settle(dep, "S6"), "S6 rollout ready within 3 minutes")
            time.sleep(5)
            images = pods_images()
            expect(len(images) == 2 and all(img == imgs.ref(1) for _, img in images), f"S6 Pod.image after the rollback is REPO@d1 (the tag is at D3): {images}")
            good, detail = running_proof(1)
            expect(good, f"S6 the 2 running containers run D1 although the tag is at D3: {detail}")
            hist = admin.apps.history(app_id)
            expect(hist[0].resolved_images == {f"{imgs.repo}:stable": imgs.ref(1)} and hist[-1].resolved_images == {f"{imgs.repo}:stable": imgs.ref(1)},
                   f"S6 history newest and first resolved_images: {hist[0].resolved_images} / {hist[-1].resolved_images}")

            # 7 ── the replacement of images.resolve: the preview, after D3 and the rollback ─────────────────
            time.sleep(10)
            s0 = snapshot(admin, app_id)
            cursor = cursor_now(admin)
            rev0 = admin.status().revision
            mark = len(proxy.events)
            t0 = time.monotonic()
            c1, exc1 = attempt(lambda: sdk.deploy(make(), dry_run=True, refresh_images=True))
            c2, exc2 = attempt(lambda: sdk.deploy(make(ident=f"{TAG}-probe"), dry_run=True))
            c3, exc3 = attempt(lambda: sdk.deploy(make(), dry_run=True))
            pins = lambda pv: [v for m in pv.resolved_images.values() for v in m.values()]  # noqa: E731
            expect(exc1 is None and pins(c1) == [imgs.ref(3)], f"C1 preview with refresh_images=True resolves the tag as it is now (D3): {getattr(c1, 'resolved_images', None)} ({cname(exc1)})")
            expect(exc2 is None and pins(c2) == [imgs.ref(3)], f"C2 preview of a new id (nothing stored) resolves D3: {getattr(c2, 'resolved_images', None)} ({cname(exc2)})")
            say(f"note C3 preview of the app without refresh (not judged; expected the stored pin D1 {imgs.ref(1)}): {getattr(c3, 'resolved_images', None)} ({cname(exc3)})")
            say(f"note C1 changes of the preview: {[(ch.action, ch.kind, ch.resource_id, ch.requires_rollout) for ch in getattr(c1, 'changes', [])]}")
            evs = [e for e in proxy.since(mark) if e["path"] == "/v3/deploy" and e["method"] == "POST"]
            others = [(e["method"], e["path"]) for e in proxy.since(mark) if not (e["path"] == "/v3/deploy" and e["method"] == "POST")]
            snap = snapshot(admin, app_id)
            events = events_after(admin, cursor)
            probe_exists = any(a.id == f"{TAG}-probe" for a in admin.apps.list())
            expect(snap == s0 and admin.status().revision == rev0 and not events and not probe_exists,
                   f"C4 the 3 previews commit nothing: snapshot {'equal' if snap == s0 else differs(snap, s0)}, cluster revision {admin.status().revision} (before {rev0}), "
                   f"app and pod events {len(events)}, {TAG}-probe exists {probe_exists}")
            expect(len(evs) == 3 and [e["dry_run"] for e in evs] == [True, True, True] and [e["refresh_images"] for e in evs] == [True, False, False] and not others,
                   f"C4 the proxy saw {len(evs)} POST /v3/deploy with dry_run {[e['dry_run'] for e in evs]}, refresh_images {[e['refresh_images'] for e in evs]}, other requests {others}")
            say(f"note C4 Idempotency-Key on the preview requests (SDK write class, not judged): {[bool(e['idem']) for e in evs]}; took {time.monotonic() - t0:.1f} s, load {os.getloadavg()}")
            _, exc = attempt(lambda: admin._transport.request("POST", "/v3/images:resolve", {"image": f"{imgs.repo}:stable"}))
            expect(type(exc) is nca.NotFoundError, f"X1e POST /v3/images:resolve on the daemon: {cname(exc)} {getattr(exc, 'status', None)} {getattr(exc, 'code', None)}")

        pins = lambda pv: [v for m in pv.resolved_images.values() for v in m.values()]  # noqa: E731
        # 8 ── the three refusals ────────────────────────────────────────────────────────────────────
        def refusal(label: str, image: str, want_class, want_status: int, want_code: str, want_attempts: int, words: tuple):
            for call in ("single", "batch"):
                bad, good_id = f"{TAG}-{label.lower()}-{call[0]}", f"{TAG}-{label.lower()}-ok"
                idx = 0 if call == "single" else 1
                want_path = f"resources[{idx}].image" if want_class is nca.ValidationError else None
                rev0 = admin.status().revision
                mark = len(proxy.events)
                t0, load0 = time.monotonic(), os.getloadavg()
                if call == "single":
                    _, exc = attempt(lambda: sdk.deploy(make(image, bad)))
                else:
                    _, exc = attempt(lambda: sdk.deploy(make(f"{imgs.repo}:stable", good_id), make(image, bad)))
                took = time.monotonic() - t0
                evs = [e for e in proxy.since(mark) if e["path"] == "/v3/deploy" and e["method"] == "POST"]
                last = evs[-1] if evs else {}
                ids = {a.id for a in admin.apps.list()}
                msg = getattr(exc, "message", "")
                ok = (type(exc) is want_class and exc.code == want_code and exc.status == want_status and exc.path == want_path
                      and bool(exc.request_id) and exc.request_id == last.get("rid_body")
                      and len(evs) == want_attempts and len({e["idem"] for e in evs}) == 1
                      and admin.status().revision == rev0 and bad not in ids and good_id not in ids
                      and image in msg and all(w in msg for w in words))
                expect(ok, f"{label} {call}: class {cname(exc)} code {getattr(exc, 'code', None)} status {getattr(exc, 'status', None)} "
                           f"path {getattr(exc, 'path', None)!r} request_id {getattr(exc, 'request_id', None)!r} (answer body {last.get('rid_body')!r}, header {last.get('rid_header')!r}), "
                           f"POST /v3/deploy {len(evs)} (want {want_attempts}), idempotency keys {len({e['idem'] for e in evs})}, "
                           f"revision {admin.status().revision} (before {rev0}), apps created {sorted(ids & {bad, good_id})}, "
                           f"{took:.1f} s at load {load0[0]:.1f}, message {msg!r}")
                if label == "E3":
                    expect(type(exc) is nca.ValidationError and getattr(exc, "path", None) == f"resources[{idx}].image" and len(evs) == 1,
                           f"E3r {call} (the record's words: invalid, the image path, 1 request): class {cname(exc)}, path {getattr(exc, 'path', None)!r}, requests {len(evs)}")

        refusal("E1", f"{imgs.repo}:no-such-tag", nca.ValidationError, 400, "invalid", 1, ("not found",))
        refusal("E2", f"{PRIV}/priv/app:1", nca.ValidationError, 400, "invalid", 1, ("refused access",))
        refusal("E3", f"{DEAD}/live/none:1", nca.UnavailableError, 503, "unavailable", 5, ("unreachable",))
        # the registry of E2 does hold the image, and a login opens it
        _, exc = attempt(lambda: admin.secrets.set(f"{TAG}-regpw", cred["password"]))
        pv, exc = attempt(lambda: sdk.deploy(make(PrivateImage(f"{PRIV}/priv/app:1", credentials=Login(username=cred["user"], password=Secret(f"{TAG}-regpw"))),
                                                  f"{TAG}-priv"), dry_run=True))
        try:
            dpriv, _ = registry_get(host_port(AUTHREG), "priv/app", "1", method="HEAD", auth=(cred["user"], cred["password"]), tls=True)
        except Exception as e:  # noqa: BLE001
            dpriv = f"unreadable: {type(e).__name__}"
        expect(exc is None and pins(pv) == [f"{PRIV}/priv/app@{dpriv}"],
               f"E2c preview of the private image with a login resolves {getattr(pv, 'resolved_images', None)} ({cname(exc)}); registry digest {dpriv}")
        say(f"load average at the end of the live part: {os.getloadavg()}")
    finally:
        try:
            for a in admin.apps.list():
                if a.id.startswith(f"{TAG}-"):
                    admin.apps.remove(a.id)
            wait_gone(admin, [f"{TAG}-app"])
            admin.secrets.remove(f"{TAG}-regpw")
        except Exception as exc:  # noqa: BLE001
            say(f"note cleanup: {cname(exc)}: {str(exc)[:160]}")
        with open(OUT / "proxy.jsonl", "w") as f:
            for event in proxy.events:
                f.write(json.dumps(event, sort_keys=True) + "\n")
        with open(OUT / "digests.json", "w") as f:
            json.dump({"repo": imgs.repo, "digest": imgs.d, "push_digest": imgs.push_digest, "config": imgs.cfg, "local_ids": imgs.local_ids}, f, indent=1)
        imgs.drop()
        proxy.ep.stop()
        sdk.close()
        for c in direct.values():
            c.close()


def main() -> int:
    if ARGS.prepare:
        prepare()
        return 0
    if ARGS.cleanup:
        cleanup()
        return 0
    say(f"PYCOR-036 tag {TAG} parts {sorted(PARTS)} sdk {os.environ.get('NCA_SDK_SRC') or 'sdk/python/src of this clone'}")
    say(f"load average at the start: {os.getloadavg()}")
    if "x" in PARTS:
        scripted()
    if PARTS & {"live", "refuse"}:
        live_part()
    say(f"load average at the end: {os.getloadavg()}")
    if FAILS:
        say(f"FAIL: {len(FAILS)} of {NEXP[0]} expectations failed")
        return 1
    say(f"PASS: 0 failures of {NEXP[0]} expectations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
