#!/usr/bin/env python3
"""PYCOR-037: a deploy only upserts and a removal deletes only what it names (SDK 1.2.2, admin API v3, live cluster).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--sdk DIR] [--out DIR] [--until S1]

Needs a cluster of ``live prepare`` + ``live enroll`` (controllers m1, m2, m4, worker m3). Runs on the WSL host; the key is read in
memory from the live work directory and never printed. Exit 0 when every expectation holds.
The expectations, the reading of the record and the step names (P*, S*, R*, X*) are in ``expectations.md``, fixed before the first run.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
parser = argparse.ArgumentParser()
parser.add_argument("--sdk", default=None)
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-037" / "run"))
parser.add_argument("--until", default=None, help="stop after this step (the control stops after S1)")
ARGS = parser.parse_args()
if ARGS.sdk:
    os.environ["NCA_SDK_SRC"] = str(Path(ARGS.sdk).resolve())

import endpoint as E  # noqa: E402
import live  # noqa: E402  (shared/live.py: LIVE_PREFIX and LIVE_SUBNET_PREFIX)

nca = E.use_sdk()
errors = nca.errors
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
REGISTRY = f"{live.SUBNET}.29:5000"
IMAGE = f"{REGISTRY}/live/busybox:stable"
KW = dict(image=IMAGE, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")
HOSTS = {"p37a": "p37a.example.test", "p37b": "p37b.example.test"}
INGRESS = [live.ip_of("m1"), live.ip_of("m2")]
TEXT = {"keep": "p37a-keep-data", "drop": "p37a-drop-data", "bdata": "p37b-data", "cdata": "p37c-data"}
SHA = {k: hashlib.sha256((v + "\n").encode()).hexdigest() for k, v in TEXT.items()}

FAILURES: list[str] = []
CHECKS = [0]
LOCK = threading.Lock()
STEPS: list[dict] = []
SNAPS: dict[str, dict] = {}
INFRA: dict[str, list[str]] = {}
STATE: dict = {}


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def check(name, cond, detail=""):
    CHECKS[0] += 1
    say("CHECK", name=name, ok=bool(cond), detail=str(detail)[:600])
    if not cond:
        with LOCK:
            FAILURES.append(f"{name}: {str(detail)[:300]}")
    return bool(cond)


def pre(name, cond, detail=""):
    """A precondition: a failure is a fault of the setup, and the run ends."""
    if not check("PRE " + name, cond, detail):
        say("ABORT", reason=f"precondition {name} failed")
        finish(2)


def jdump(x):
    return json.dumps(x, sort_keys=True, default=str, separators=(",", ":"))


def cluster_at(machine):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def mnum(machine_id):
    return f"m{int(machine_id)}" if machine_id else "-"


# ------------------------------------------------------------------------------------------------------------ snapshot
_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def probe(ip, host):
    try:
        req = urllib.request.Request(f"http://{ip}/", headers={"Host": host})
        with _NO_PROXY.open(req, timeout=4) as r:
            return f"{r.status}:{r.read(16)!r}"
    except urllib.error.HTTPError as e:
        return f"{e.code}:"
    except Exception as e:  # noqa: BLE001
        return f"err:{type(e).__name__}"


def machine_view(machine, S):
    out = live.mx(machine, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}}|{{.Names}}|{{.Image}}|{{.State}}", check=False)
    for line in out.splitlines():
        cid, name, image, state = (line.split("|") + ["", "", ""])[:4]
        S[f"container/{machine}/{name}"] = f"{cid}|{image}|{state}"
    vols = live.mx(machine, "docker", "volume", "ls", "--format", "{{.Name}}", check=False).split()
    S[f"dockervol/{machine}"] = jdump(sorted(vols))
    files = live.mx(machine, "sh", "-c",
                    "cd /var/lib/nca/volumes 2>/dev/null && find . -type f -not -path './_*' -exec sha256sum {} + 2>/dev/null | sort -k2; true",
                    check=False)
    for line in files.splitlines():
        sha, _, path = line.partition("  ")
        if path:
            S[f"file/{machine}/{path.removeprefix('./')}"] = sha
    dirs = live.mx(machine, "sh", "-c",
                   "cd /var/lib/nca/volumes 2>/dev/null && find . -mindepth 2 -maxdepth 2 -type d -not -path './_*' | sort; true",
                   check=False)
    for line in dirs.splitlines():
        if line.strip():
            S[f"dir/{machine}/{line.strip().removeprefix('./')}"] = "dir"


def snapshot(c):
    for attempt in range(3):
        try:
            return _snapshot(c)
        except (errors.ContainerAppsError, RuntimeError, subprocess.SubprocessError) as e:
            say("SNAPSHOT-RETRY", attempt=attempt, error=f"{type(e).__name__}: {str(e)[:120]}")
            time.sleep(3)
    return _snapshot(c)


def _snapshot(c):
    S: dict[str, str] = {}
    S["status/revision"] = str(c.status().revision)
    for a in c.apps.list():
        part: dict[str, str] = {}
        try:
            part[f"apps/{a.id}"] = jdump({"spec": a.to_dict(), "version": a.version})
            st = c.apps.status(a.id)
            part[f"app_status/{a.id}"] = jdump(dict(generation=st.generation, state=st.state, desired=st.desired_pods, ready=st.ready_pods,
                                                    running=st.running_pods, pending=st.pending_pods, stopped=st.stopped))
            part[f"pods/{a.id}"] = jdump(sorted((p.id, p.slot, p.generation, p.machine_id, p.state) for p in c.apps.pods(a.id)))
            part[f"sources/{a.id}"] = jdump(sorted((s.kind, s.id, s.protocol) for s in c.apps.sources(a.id)))
        except errors.NotFoundError:
            continue  # the app was removed while it was read: the settle loop reads again
        S.update(part)
    for j in c.jobs.list():
        S[f"jobs/{j.id}"] = jdump({"spec": j.to_dict(), "version": j.version, "paused": j.paused, "incarnation": j.incarnation})
        S[f"runs/{j.id}"] = str(len(c.jobs.runs.list(job_id=j.id)))
    for w in c.webhooks.list():
        S[f"webhooks/{w.id}"] = jdump({"spec": w.to_dict(), "version": w.version})
    for s in c.secrets.list():
        S[f"secrets/{s.id}"] = str(s.version)
    for v in c.volumes.list():
        S[f"volumes/{v.app_id}/{v.name}/{v.slot}"] = jdump(dict(id=v.id, state=v.state, machine=v.machine_id, backing=v.backing,
                                                                size=v.size_bytes, message=v.message))
    try:
        p = c.prices.get()
        S["prices"] = jdump({"spec": p.to_dict(), "version": p.version})
    except errors.NotFoundError:
        S["prices"] = "none"
    try:
        m = c.machine_scale.get()
        S["machine_scale"] = jdump(dict(min=m.min, max=m.max, workers=m.workers, joining=m.joining, version=m.version))
    except errors.NotFoundError:
        S["machine_scale"] = "none"
    for cert in c.certificates.list():
        S[f"certificates/{cert.id}"] = jdump(dict(domains=cert.domains, expires=cert.expires_at, routes=cert.routes))
    for m in ("m1", "m2", "m3", "m4"):
        machine_view(m, S)
    for app, host in HOSTS.items():
        for ip in INGRESS:
            S[f"route/{app}/{ip}"] = probe(ip, host)
    return S


_CONTAINER = re.compile(r"^nca-(p37[a-e])-")


def owner(key):
    k = key.split("/")
    head = k[0]
    if head in ("apps", "app_status", "pods", "sources", "route", "volumes", "jobs", "runs", "webhooks"):
        return k[1]
    if head == "secrets":
        return "secret:" + k[1]
    if head == "certificates":
        return "cert:" + k[1]
    if head in ("prices", "machine_scale"):
        return head
    if head == "status":
        return "revision"
    if head in ("file", "dir"):
        return k[2]
    if head == "container":
        m = _CONTAINER.match(k[2])
        return m.group(1) if m else "infra"
    return "infra"


def changed(before, after):
    return sorted(k for k in set(before) | set(after) if before.get(k) != after.get(k))


def settled(c, tag, limit=150):
    """The first of two snapshots 6 s apart that are equal (at most ``limit`` seconds)."""
    t0 = time.monotonic()
    prev = snapshot(c)
    while True:
        time.sleep(6)
        cur = snapshot(c)
        if cur == prev:
            return cur
        if time.monotonic() - t0 > limit:
            check(f"{tag}: the cluster settles within {limit} s", False, f"keys still changing: {changed(prev, cur)[:8]}")
            return cur
        prev = cur


def version(snap, key):
    try:
        return json.loads(snap[key])["version"]
    except (KeyError, ValueError, TypeError):
        return None


def revision(snap):
    return int(snap["status/revision"])


def only(step, before, after, owners, extra_keys=(), what=""):
    """Every changed key belongs to one of ``owners`` (or is one of ``extra_keys``). ``infra`` keys are judged apart (X2)."""
    ch = changed(before, after)
    infra = [k for k in ch if owner(k) == "infra"]
    INFRA[step] = infra
    bad = [k for k in ch if owner(k) not in ("infra", "revision") and owner(k) not in owners and k not in extra_keys]
    check(f"{step}: {what or 'no key of another owner changed'}", not bad, f"changed keys of other owners: {bad[:10]}")
    return ch


def record_step(step, call, before, after, ch, **extra):
    STEPS.append(dict(step=step, call=call, revision_before=before["status/revision"], revision_after=after["status/revision"],
                      keys_changed=len(ch), changed_owners=sorted({owner(k) for k in ch}), load=os.getloadavg()[0], **extra))
    SNAPS[step] = {"before": before, "after": after, "changed": ch}
    say("STEP", **STEPS[-1])


# --------------------------------------------------------------------------------------------------------- the recorder
class Recorder:
    """A TLS proxy in front of one controller, with its own CA and key for the SDK, that logs every request it relays."""

    def __init__(self, ca_pem, cluster_id, admin_key, upstream):
        self.ctx = ssl.create_default_context(cadata=ca_pem)
        self.admin_key, self.upstream = admin_key, upstream
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.events: list[tuple] = []
        self.lock = threading.Lock()

    def start(self):
        self.ep.start()
        return self

    def clear(self):
        with self.lock:
            self.events = []

    def requests(self):
        with self.lock:
            return [e for e in self.events if e[1] != "/v3/info"]

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.admin_key
        conn = http.client.HTTPSConnection(self.upstream, live.ADMIN_PORT, context=self.ctx, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            back = {k: v for k, v in resp.getheaders() if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
            status = resp.status
        finally:
            conn.close()
        with self.lock:
            self.events.append((request.method, request.path, status))
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)


# ------------------------------------------------------------------------------------------------------- declarations
def serve(*writes):
    parts = [f"test -f {p}/data.txt || echo {text} > {p}/data.txt" for p, text in writes]
    parts += ["mkdir -p /www", "echo ok > /www/index.html", "exec httpd -f -p 8080 -h /www"]
    return ["sh", "-c", "; ".join(parts)]


def mkA(gen):
    return nca.App("p37a", port=8080, health="/", command=serve(("/keep", TEXT["keep"]), ("/drop", TEXT["drop"])), env={"GEN": gen},
                   routes=[nca.Route(HOSTS["p37a"], https=False)],
                   volumes={"/keep": nca.Volume("keep", type="local", size="64Mi", retain=True),
                            "/drop": nca.Volume("drop", type="local", size="64Mi", retain=False)}, **KW)


def mkB(grants):
    return nca.App("p37b", port=8080, health="/", command=serve(("/bdata", TEXT["bdata"])), connects_to=grants,
                   routes=[nca.Route(HOSTS["p37b"], https=False)],
                   volumes={"/bdata": nca.Volume("bdata", type="local", size="64Mi", retain=True)}, **KW)


def mkC():
    return nca.App("p37c", port=8080, health="/", command=serve(("/cdata", TEXT["cdata"])), env={"TOKEN": nca.Secret("pycor037-key")},
                   volumes={"/cdata": nca.Volume("cdata", type="local", size="64Mi", retain=False)}, **KW)


def mkPlain(name):
    return nca.App(name, port=8080, health="/", command=serve(), **KW)


def mkJ(cmd, grants):
    return nca.Job("p37j", schedule="0 3 29 2 *", command=["sh", "-c", cmd], connects_to=grants, **KW)


def mkW(events):
    return nca.Webhook("p37w", url="https://hooks.example.test/p37", events=events, secret=nca.Secret("pycor037-key"))


def mkPS(rate):
    return nca.PriceSheet(rules=[nca.Price(cpu_core_hour=rate, memory_gib_hour="0.001", disk_gib_month="0.1")])


def cluster_ok(c):
    ms = c.machines.list()
    st = c.status()
    return len(ms) == 4 and all(m.state == "active" for m in ms) and len(st.voter_ids) == 3 and st.leader_id is not None and st.quorum_available


def finish(code=None):
    with gzip.open(OUT / "snapshots.json.gz", "wt", encoding="utf-8") as f:
        json.dump(SNAPS, f, sort_keys=True)
    if STEPS:
        keys = list(STEPS[0])
        with open(OUT / "steps.tsv", "w", encoding="utf-8") as f:
            f.write("\t".join(keys) + "\n")
            for r in STEPS:
                f.write("\t".join(str(r.get(k, "")) for k in keys) + "\n")
    say("END", uptime=os.popen("uptime").read().strip(), checks=CHECKS[0], failures=len(FAILURES))
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures of {CHECKS[0]} expectations", flush=True)
    for f in FAILURES:
        print("  ", f)
    sys.exit(code if code is not None else (1 if FAILURES else 0))


def done_after(step):
    if ARGS.until == step:
        say("STOP", after=step)
        finish()


def timed(fn):
    t0 = time.monotonic()
    try:
        return fn(), None, round(time.monotonic() - t0, 2)
    except Exception as e:  # noqa: BLE001
        return None, e, round(time.monotonic() - t0, 2)


# -------------------------------------------------------------------------------------------------------------- steps
def deploy_step(c, step, call, resources, owners, extra_keys=(), expect_rev=1, wait=False, must_change=None):
    before = STATE["snap"]
    dep, exc, secs = timed(lambda: c.deploy(*resources))
    check(f"{step}: the deploy call returns", exc is None, repr(exc))
    if exc is None and wait:
        _, exc2, _ = timed(lambda: dep.wait_ready(timeout="4m"))
        check(f"{step}: the deployment becomes ready", exc2 is None, repr(exc2))
    after = settled(c, step)
    ch = only(step, before, after, owners, extra_keys)
    if expect_rev is not None:
        check(f"{step} X1: status/revision rises by {expect_rev}", revision(after) - revision(before) == expect_rev,
              f"{revision(before)} -> {revision(after)}")
    for key in must_change or []:
        check(f"{step}: the named resource changed ({key})", before.get(key) != after.get(key))
        vb, va = version(before, key), version(after, key)
        if key in before:
            check(f"{step}: its version rose ({key})", vb is not None and va is not None and va > vb, f"{vb} -> {va}")
        else:
            check(f"{step}: it was created, with a version ({key})", va is not None, f"{vb} -> {va}")
    record_step(step, call, before, after, ch, seconds=secs)
    STATE["snap"] = after
    return before, after, ch


def removal_step(c, rc, rec, step, call, app, owners, extra_keys=(), disconnect=False, expect=None, expect_rev=None):
    """``expect``: ``"conflict"`` or ``"ok"``. The removal goes through the recording proxy ``rec`` (client ``rc``)."""
    before = STATE["snap"]
    rec.clear()
    kw = {"disconnect": True} if disconnect else {}
    val, exc, secs = timed(lambda: rc.apps.remove(app, **kw))
    reqs = rec.requests()
    imm = snapshot(c)
    after = settled(c, step)
    ch = only(step, before, after, owners, extra_keys)
    want_path = f"/v3/apps/{app}"
    check(f"{step}: exactly 1 request, DELETE {want_path}", len(reqs) == 1 and reqs[0][0] == "DELETE" and reqs[0][1] == want_path, reqs)
    if expect == "conflict":
        check(f"{step}: raises exactly ConflictError (status 409, code conflict)",
              exc is not None and type(exc) is errors.ConflictError and getattr(exc, "status", None) == 409
              and getattr(exc, "code", None) == "conflict", f"{type(exc).__name__ if exc else 'no error'}: {getattr(exc, 'message', val)}")
        check(f"{step}: the request answered 409", len(reqs) == 1 and reqs[0][2] == 409, reqs)
        check(f"{step}: nothing changed (snapshot right after the call equals the one before, every key)", not changed(before, imm),
              changed(before, imm)[:10])
        check(f"{step}: nothing changed (settled snapshot equals the one before, every key)", not changed(before, after),
              changed(before, after)[:10])
    else:
        check(f"{step}: no exception", exc is None, repr(exc))
        check(f"{step}: the request answered 200", len(reqs) == 1 and reqs[0][2] == 200, reqs)
        check(f"{step}: returns a list", isinstance(val, list), type(val).__name__)
    if expect_rev is not None:
        check(f"{step}: status/revision rises by {expect_rev}", revision(after) - revision(before) == expect_rev,
              f"{revision(before)} -> {revision(after)}")
    record_step(step, call, before, after, ch, seconds=secs, requests=reqs)
    STATE["snap"] = after
    msg = getattr(exc, "message", "") or ""
    return before, after, ch, val, exc, msg


def main():
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    say("START", sdk=nca.__version__, sdk_path_is_copy=bool(ARGS.sdk), tree_sha256=h.hexdigest(), python=sys.version.split()[0],
        uptime=os.popen("uptime").read().strip(), prefix=live.PREFIX, subnet=live.SUBNET, until=ARGS.until)
    say("BINARY", sha256=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0], version=live.mx("m1", "nca", "--version").strip())

    c = cluster_at("m1")
    live.wait_until("settled cluster", lambda: cluster_ok(c), 180, 3)
    st = c.status()
    pre("P1 4 active machines, 3 voters, a leader, quorum", cluster_ok(c))

    # ---- setup: one batch names every resource, so even a pruning deploy removes nothing here
    key_pem = cert_pem = None
    tmp = tempfile.mkdtemp(prefix="nca-bl-pycor037-")
    try:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes",
                        "-keyout", f"{tmp}/k.pem", "-out", f"{tmp}/c.pem", "-subj", "/CN=p37.example.test", "-days", "2",
                        "-addext", "subjectAltName=DNS:p37.example.test"], check=True, capture_output=True)
        key_pem, cert_pem = Path(f"{tmp}/k.pem").read_bytes(), Path(f"{tmp}/c.pem").read_bytes()
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    cert = c.certificates.add(cert_pem, key_pem)
    key_pem = None
    c.secrets.set("pycor037-key", "placeholder-value-for-the-check")
    dep = c.deploy(mkA("1"), mkB(["p37a", "p37d"]), mkC(), mkPlain("p37d"), mkJ("echo job", ["p37d"]),
                   mkW(["machine.lost"]), mkPS("0.01"), nca.MachineScale(min=0, max=4))
    dep.wait_ready(timeout="5m")
    snap = settled(c, "setup", 240)
    STATE["snap"] = snap
    SNAPS["setup"] = {"after": snap}
    states = {a.id: c.apps.status(a.id).state for a in c.apps.list()}
    pre("P2 the setup batch committed and every app is ready", set(states) == {"p37a", "p37b", "p37c", "p37d"} and all(s == "ready" for s in states.values()), states)
    sha_on_disk = {name: [v for k, v in snap.items() if k.startswith("file/") and f"/{name}/" in k and k.endswith("/data.txt")]
                   for name in TEXT}
    pre("P3 each of the four files holds the text written (sha256 of the text)", all(sha_on_disk[n] == [SHA[n]] for n in TEXT), sha_on_disk)
    pre("P4 sources(p37a) == [p37b] and sources(p37d) == [p37b, p37j]",
        json.loads(snap["sources/p37a"]) == [["app", "p37b", "tcp"]] and json.loads(snap["sources/p37d"]) == [["app", "p37b", "tcp"], ["job", "p37j", "tcp"]],
        (snap["sources/p37a"], snap["sources/p37d"]))
    m2 = live.ip_of("m2")
    ROUTES = all(snap[f"route/{a}/{m2}"].startswith("200:") for a in HOSTS)
    check("P5 both routes answer 200 on m2 (the route sentence is not observed otherwise)", ROUTES,
          {a: snap[f"route/{a}/{m2}"] for a in HOSTS})
    say("SETUP", certificate=cert.id, a_machine=snap["pods/p37a"], volumes=[k for k in snap if k.startswith("volumes/")])

    # ---- S: a deploy of a subset changes only what it names
    before, after, _ = deploy_step(c, "S1", "cluster.deploy(p37a with one env value changed)", [mkA("2")], {"p37a"}, wait=True,
                                   must_change=["apps/p37a"])
    # the record's own list: apps.get of B and C, the grants, the secrets, unchanged
    for app in ("p37b", "p37c", "p37d"):
        check(f"S1: apps.get({app}) unchanged (spec and version)", before.get(f"apps/{app}") == after.get(f"apps/{app}") and f"apps/{app}" in after,
              f"before {before.get(f'apps/{app}', 'absent')[:80]} after {after.get(f'apps/{app}', 'absent')[:80]}")
    check("S1: the grants (sources of every app and connects_to of every declaration) unchanged",
          {k: v for k, v in before.items() if k.startswith("sources/")} == {k: v for k, v in after.items() if k.startswith("sources/")}
          and "sources/p37b" in after)
    check("S1: secrets.list unchanged", {k: v for k, v in before.items() if k.startswith("secrets/")} == {k: v for k, v in after.items() if k.startswith("secrets/")})
    check("S1: the pod and the container of p37a are new (a new generation)", before["pods/p37a"] != after["pods/p37a"]
          and [k for k in before if k.startswith("container/") and "/nca-p37a-" in k] != [k for k in after if k.startswith("container/") and "/nca-p37a-" in k])
    check("S1: the data of keep and drop is the same (volume rows and files unchanged)",
          all(before.get(k) == after.get(k) for k in set(before) | set(after) if owner(k) == "p37a" and k.split("/")[0] in ("volumes", "file", "dir")))
    done_after("S1")

    deploy_step(c, "S2", "cluster.deploy(p37e), a new app", [mkPlain("p37e")], {"p37e"}, wait=True, must_change=["apps/p37e"])
    deploy_step(c, "S3", "cluster.deploy(p37j with its command changed)", [mkJ("echo job2", ["p37d"])], {"p37j"}, must_change=["jobs/p37j"])
    deploy_step(c, "S4", "cluster.deploy(p37w with its events changed)", [mkW(["machine.lost", "machine.suspected"])], {"p37w"},
                must_change=["webhooks/p37w"])
    deploy_step(c, "S5", "cluster.deploy(PriceSheet with another rate)", [mkPS("0.02")], {"prices"}, must_change=["prices"])
    deploy_step(c, "S6", "cluster.deploy(MachineScale(min=0, max=5))", [nca.MachineScale(min=0, max=5)], {"machine_scale"},
                must_change=["machine_scale"])
    deploy_step(c, "S7", "cluster.deploy(p37a again, unchanged)", [mkA("2")], set(), expect_rev=0, wait=True)

    # ---- the recording client for the removals
    import base64
    part = live.api_key().split(".")[1]
    cluster_id = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))["cluster_id"]
    rec = Recorder(live.ca_pem(), cluster_id, live.api_key(), live.ip_of("m1")).start()
    rc = nca.Cluster(rec.ep.url, api_key=rec.ep.api_key)

    # ---- R1: remove p37c
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R1", "apps.remove(p37c)", "p37c", {"p37c"}, expect="ok", expect_rev=1)
    check("R1: the list of changes is empty (no incoming grant)", val == [], val)
    check("R1: p37c is gone, with its pod and container", "apps/p37c" not in a and "pods/p37c" not in a
          and not [k for k in a if k.startswith("container/") and "/nca-p37c-" in k])
    check("R1: its retain=False volume cdata is gone from volumes.list and from the disk",
          not [k for k in a if k.startswith("volumes/p37c/")] and not [k for k in a if k.split("/")[0] in ("file", "dir") and owner(k) == "p37c"],
          [k for k in a if owner(k) == "p37c"])
    check("R1: the secret and the volumes keep, drop and bdata (rows and files) are unchanged",
          all(b.get(k) == a.get(k) for k in set(b) | set(a) if k.startswith("secrets/") or (owner(k) in ("p37a", "p37b") and k.split("/")[0] in ("volumes", "file", "dir"))))

    # ---- R2: a target that a grant still names
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R2a", "apps.remove(p37a) while p37b grants it", "p37a", set(), expect="conflict")
    check("R2a: the message names p37b", "p37b" in msg, msg)
    deploy_step(c, "R2b-deploy", "cluster.deploy(p37j now also granting p37a)", [mkJ("echo job2", ["p37a", "p37d"])], {"p37j"},
                extra_keys=("sources/p37a",), must_change=["jobs/p37j"])
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R2b", "apps.remove(p37a) while p37b and p37j grant it", "p37a", set(), expect="conflict")
    check("R2b: the message names p37j", "p37j" in msg, msg)
    b0 = STATE["snap"]
    deploy_step(c, "R2c-deploy", "cluster.deploy(p37b without its grant to p37a)", [mkB(["p37d"])], {"p37b"},
                extra_keys=("sources/p37a",), must_change=["apps/p37b"])
    snap = STATE["snap"]
    check("R2c X1b: p37b keeps its container and its generation (a list of grants is not a rollout)",
          b0["pods/p37b"] == snap["pods/p37b"] and b0["app_status/p37b"] == snap["app_status/p37b"]
          and [v for k, v in b0.items() if k.startswith("container/") and "/nca-p37b-" in k] == [v for k, v in snap.items() if k.startswith("container/") and "/nca-p37b-" in k])
    check("R2c: only the job still names p37a", json.loads(snap["sources/p37a"]) == [["job", "p37j", "tcp"]], snap["sources/p37a"])
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R2c", "apps.remove(p37a) while only the job p37j grants it", "p37a", set(), expect="conflict")
    check("R2c: the message names p37j and not p37b", "p37j" in msg and "p37b" not in msg, msg)
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R2d", "apps.remove(p37d) while p37b and p37j grant it", "p37d", set(), expect="conflict")
    check("R2d: the message names p37b and p37j", "p37b" in msg and "p37j" in msg, msg)

    # ---- R3: remove with disconnect
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R3", "apps.remove(p37d, disconnect=True)", "p37d",
                                           {"p37d", "p37b", "p37j"}, extra_keys=("sources/p37d",), disconnect=True, expect="ok", expect_rev=1)
    got = sorted((x.action, x.kind, x.resource_id) for x in (val or []))
    check("R3: returns exactly 2 changes: update app p37b and update job p37j", got == [("update", "app", "p37b"), ("update", "job", "p37j")], got)
    for x in val or []:
        d = x.diff.get("connects_to", {}) if isinstance(x.diff, dict) else {}
        check(f"R3: the change of {x.resource_id} drops p37d from connects_to and needs no rollout",
              "p37d" in (d.get("before") or []) and "p37d" not in (d.get("after") or []) and x.requires_rollout is False, d)
    check("R3: p37d is gone, p37b has no grant left and p37j keeps p37a",
          "apps/p37d" not in a and json.loads(a["apps/p37b"])["spec"]["connects_to"] == [] and json.loads(a["jobs/p37j"])["spec"]["connects_to"] == ["p37a"],
          (json.loads(a["apps/p37b"])["spec"]["connects_to"], json.loads(a["jobs/p37j"])["spec"]["connects_to"]))
    check("R3: each of the two sources' version rose by 1", version(a, "apps/p37b") == version(b, "apps/p37b") + 1
          and version(a, "jobs/p37j") == version(b, "jobs/p37j") + 1,
          (version(b, "apps/p37b"), version(a, "apps/p37b"), version(b, "jobs/p37j"), version(a, "jobs/p37j")))
    check("R3: no container, pod or generation of p37b changed (no source generation is changed)",
          all(b.get(k) == a.get(k) for k in set(b) | set(a) if owner(k) == "p37b" and k.split("/")[0] in ("pods", "app_status", "container", "volumes", "file", "route")))

    # ---- R4: the job leaves its grant
    deploy_step(c, "R4", "cluster.deploy(p37j with no grant)", [mkJ("echo job2", [])], {"p37j"}, extra_keys=("sources/p37a",), must_change=["jobs/p37j"])
    check("R4: apps.sources(p37a) == []", json.loads(STATE["snap"]["sources/p37a"]) == [], STATE["snap"]["sources/p37a"])

    # ---- R5: remove the app with the two volumes
    before_r5 = STATE["snap"]
    b, a, ch, val, exc, msg = removal_step(c, rc, rec, "R5", "apps.remove(p37a)", "p37a", {"p37a"}, expect="ok", expect_rev=1)
    check("R5: the list of changes is empty (no grant to revoke)", val == [], val)
    check("R5: p37a, its pods and its container are gone", "apps/p37a" not in a and "pods/p37a" not in a
          and not [k for k in a if k.startswith("container/") and "/nca-p37a-" in k])
    left = {k: json.loads(v) for k, v in a.items() if k.startswith("volumes/p37a/")}
    keep_rows = [v for k, v in left.items() if k.startswith("volumes/p37a/keep/")]
    check("R5v: volumes.list shows exactly one row of p37a, keep, state retained", list(left) and len(left) == 1 and len(keep_rows) == 1
          and keep_rows[0]["state"] == "retained", {k: v["state"] for k, v in left.items()})
    check("R5v: volumes.list holds no row named drop (any state)", not [k for k in a if k.startswith("volumes/") and "/drop/" in k],
          [k for k in a if "/drop/" in k])
    if keep_rows:
        mach = mnum(keep_rows[0]["machine"])
        kept = [(k, v) for k, v in a.items() if k.startswith(f"file/{mach}/p37a/keep/") and k.endswith("/data.txt")]
        check(f"R5v: on the disk of {mach} the keep file is present with the text written (sha256 of the text)",
              len(kept) == 1 and kept[0][1] == SHA["keep"], kept)
        check("R5v: that is the same file, same bytes, as before the removal",
              [(k, v) for k, v in before_r5.items() if k.startswith(f"file/{mach}/p37a/keep/")] == [(k, v) for k, v in a.items() if k.startswith(f"file/{mach}/p37a/keep/")])
    check("R5v: nowhere on any machine is there a drop directory or file of p37a",
          not [k for k in a if k.split("/")[0] in ("file", "dir") and k.split("/")[2:4] == ["p37a", "drop"]],
          [k for k in a if k.split("/")[0] in ("file", "dir") and "p37a" in k])
    check("R5v: p37b's volume bdata, rows and files, unchanged",
          all(b.get(k) == a.get(k) for k in set(b) | set(a) if owner(k) == "p37b" and k.split("/")[0] in ("volumes", "file", "dir"))
          and any(k.startswith("file/") and "/p37b/bdata/" in k for k in a))
    if ROUTES:
        check("R5v: the route of p37a no longer answers 200 (m1 and m2) and the route of p37b still does on m2",
              all(not a[f"route/p37a/{ip}"].startswith("200:") for ip in INGRESS) and a[f"route/p37b/{m2}"].startswith("200:"),
              {k: v for k, v in a.items() if k.startswith("route/")})
    check("R5: p37b, p37e, p37j, p37w, the secret, prices, machine scale and the certificate are unchanged",
          all(b.get(k) == a.get(k) for k in set(b) | set(a) if owner(k) in ("p37b", "p37e", "p37j", "p37w", "prices", "machine_scale") or owner(k).startswith(("secret:", "cert:"))))

    # ---- R6: idempotent
    for step, name in (("R6a", "p37a"), ("R6b", "p37zz")):
        b, a, ch, val, exc, msg = removal_step(c, rc, rec, step, f"apps.remove({name}), a missing app", name, set(), expect="ok", expect_rev=0)
        check(f"{step}: returns an empty list, raises nothing (no NotFoundError)", exc is None and val == [], (val, repr(exc)))
        check(f"{step}: nothing changed (settled snapshot equals the one before, every key, revision included)", not changed(b, a), changed(b, a)[:10])

    # ---- extras: the other removals delete only themselves
    def simple(step, call, fn, owners, extra=()):
        before = STATE["snap"]
        _, exc, secs = timed(fn)
        check(f"{step}: the call returns", exc is None, repr(exc))
        after = settled(c, step)
        ch = only(step, before, after, owners, extra)
        record_step(step, call, before, after, ch, seconds=secs)
        STATE["snap"] = after
        return before, after

    simple("X3", "jobs.remove(p37j)", lambda: c.jobs.remove("p37j"), {"p37j"})
    simple("X4", "webhooks.remove(p37w)", lambda: c.webhooks.remove("p37w"), {"p37w"})
    simple("X5", "prices.remove()", lambda: c.prices.remove(), {"prices"})
    simple("X6", "machine_scale.remove()", lambda: c.machine_scale.remove(), {"machine_scale"})
    check("X3 to X6: each removed resource is gone and p37b, p37e, the secret and the certificate remain",
          all(x not in STATE["snap"] for x in ("jobs/p37j", "webhooks/p37w")) and STATE["snap"]["prices"] == "none" and STATE["snap"]["machine_scale"] == "none"
          and "apps/p37b" in STATE["snap"] and "apps/p37e" in STATE["snap"] and "secrets/pycor037-key" in STATE["snap"])
    bad_infra = {s: k for s, k in INFRA.items() if k}
    check("X2: no infra container is recreated and no docker volume changes in any step", not bad_infra, bad_infra)
    rc.close()
    rec.ep.stop()
    c.close()
    finish()


if __name__ == "__main__":
    main()
