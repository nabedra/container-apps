#!/usr/bin/env python3
"""COR-214 on a live cluster: a registry login is chosen by image host and changing it touches nothing running
(1.2.2 reading). Usage: check.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src; LIVE_PREFIX, LIVE_SUBNET_PREFIX set;
fleet.sh up and up.py up done; the machines are idle: this script makes the cluster, so that the worker m3 can join late).

EXPECTATIONS, fixed before the run (names of the checks below are these sentences):

Reading (README table: `registries.set(host, ...)` is `PrivateImage(ref, credentials=Login(user, Secret(name)))` on the
image of an app or job; `/v3/registries` is gone). Not covered by any table, so read as stated here:
  R1 "one login per host, none per app": there is no host key in 1.2.2, the login is declared on the image of each app.
     What stays observable is where a login is sent: only to the host named by the image it is declared on.
  R2 "lookups select docker.io, docker.io, ghcr.io, ghcr.io, reg-a:5000": read as the registry that is contacted (its
     address in the Host header of the registry's log) and the normalized host of the pinned reference, for a preview
     (which resolves the tag exactly as a deploy does) of an image with a login whose password is a secret. The hosts
     ghcr.io and docker.io (Docker Hub's registry-1.docker.io) are stand-ins on this Docker network only.
  R3 "identical set twice leaves updated_at unchanged": read as `secrets.set` of the same password (`SecretInfo.version`
     and `updated_at` unchanged) and as an identical deploy (action `unchanged`, revision and events unchanged).
  R4 "changed password": `secrets.set` of a new value, and a deploy that changes `credentials` (user and secret name).
  R5 "registries.remove": the same declaration of the image without `credentials`, digest-pinned (a tag is refused by an
     authenticated registry before anything is committed); "repeated 3 times": the same deploy 3 times; "a host never
     set": an app on a registry for which no login was ever declared.
  R6 "in-process cluster with a fake registry client": run on the live cluster (INPROCESS.md); the fake client's log is the
     JSON log of each registry:2 (host, method, path, client address, user name, status).

Expectations (each one is a `check(...)` below):
  E1 `cluster` has no `registries`; GET /v3/registries answers 404; GET, PUT and DELETE of /v3/registries/reg-a:5000 and DELETE of
     a never-set host, 3 times each, answer 404 (so the record's calls cannot be made; recorded as not as asked).
  E2 for each of `postgres:16`, `acme/api`, `ghcr.io/acme/x`, `GHCR.IO/acme/x`, `reg-a:5000/x` (order from the seed): the preview with
     the login of that registry succeeds and resolves to the pushed digest; the pinned reference holds the normalized
     `docker.io/library/postgres`, `docker.io/acme/api`, `ghcr.io/acme/x`, `ghcr.io/acme/x`, `reg-a:5000/x`; the expected stand-in logs
     >= 1 request with the right user answered 200 and every request it saw carries the Host header of the expected host;
     the other three stand-ins log 0 requests in that window; the preview commits nothing (revision, events, apps equal).
  E3 xa (reg-a, login a) and xb (reg-b, login b) deployed together, by tag, reach ready; reg-b's log holds 0 requests with user a,
     reg-a's holds 0 with user b, and over the whole run no registry's log holds a request with another registry's user.
  E4 a worker (m3) joins after the login (secret and an app that uses it) is set; the app `late`, a private image on reg-a, is ready
     on m3 within 5 minutes; m3's Docker holds the digest; reg-a's log shows blob GETs answered 200 to m3's address with
     user a; m3's address was in no line of reg-a's log before the join.
  E5 `secrets.set` of the identical password twice more: same version and same updated_at as the first set; an identical deploy of
     `main` returns action `unchanged` with the same revision and no new cluster event.
  E6 a changed password (registry's htpasswd and the secret both changed): 0 start, create, die, kill, stop or destroy events of
     pod containers on any machine in the 25 s after, same pod ids, generations and creation times; a scale-up after it pulls
     on a machine that held no image: reg-a's log shows user a answered 200 for blobs to that machine and no failed login of
     user a from it; the old password is refused by the registry (harness fact).
  E7 a deploy that changes `credentials` (user a2 and secret pw-a2): 0 container events in 25 s, same pods; the next pull (scale-up)
     uses user a2: reg-a's log shows user a2 answered 200 to that machine and no request of user a from it in that window.
  E8 removal (same declaration without credentials): accepted, 0 container events in 25 s, the running pod still ready with the
     same id; a scale-up pull then fails: the new pod is `failed` within 60 s with a refusal in its message, the registry's log shows
     for that machine 0 requests with a user, >= 1 answered 401 and 0 blob GETs answered 200, the image is not on that machine.
  E9 the removal repeated: 2 more identical deploys return `unchanged`, revision constant; an app on a registry never given a login
     (the fixture registry) deploys, and the same declaration again is `unchanged`.
  E10 state: GET /v3/apps through the three controllers is equal at the end (content hash).
  Negative control (a daemon that sends the first login it ever used to every registry): E3 fails (a stand-in sees another
  registry's user).

Every user name, password and key is random (``mkfix.py``, seeded) and kept outside the repository; everything this script
prints or writes passes through ``scrub()``: users are written as <user-a> ... and passwords as ***.
"""
import hashlib
import http.client
import inspect
import json
import os
import random
import re
import ssl
import subprocess
import sys
import time
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402
import restore_lib as R  # noqa: E402

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster, Login, PrivateImage, Secret  # noqa: E402
from nabedra_container_apps._key import ApiKey  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
FX = json.load(open(os.path.join(OUT, "fixture.json")))
CREDS = json.load(open(os.path.join(live.WORK, "cor214", "creds.json")))
SEED = CREDS["seed"]
RNG = random.Random(SEED)
MACHINES = ("m1", "m2", "m3", "m4")
IP = {m: live.ip_of(m) for m in MACHINES}
M_OF_IP = {v: k for k, v in IP.items()}
HOST = FX["hosts"]
USERS = {"a": CREDS["a"]["user"], "a2": CREDS["a"]["user2"], "b": CREDS["b"]["user"],
         "ghcr": CREDS["ghcr"]["user"], "dhub": CREDS["dhub"]["user"]}
OWN = {"a": {"a", "a2"}, "b": {"b"}, "ghcr": {"ghcr"}, "dhub": {"dhub"}}  # users each stand-in knows
LABEL_OF = {v: f"<user-{k}>" for k, v in USERS.items()}
NEEDLES = [CREDS["a"]["pw1"], CREDS["a"]["pw2"], CREDS["a"]["pw_user2"], CREDS["b"]["pw"], CREDS["ghcr"]["pw"],
           CREDS["dhub"]["pw"], CREDS["wrong"]]
COMMAND = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]
SETTLE = 25  # seconds a change is watched for container events
RAW = {"seed": SEED, "steps": [], "rows": {}, "events_windows": []}
CHECKS = []
T0 = time.monotonic()


def scrub(text):
    text = str(text)
    for v in NEEDLES:
        text = text.replace(v, "***")
    for v, label in LABEL_OF.items():
        text = text.replace(v, label)
    return text


def say(text):
    print(f"[{time.monotonic() - T0:7.1f}s] {scrub(text)}", flush=True)


def check(name, ok, **data):
    CHECKS.append({"check": name, "ok": bool(ok), **data})
    print("CHECK " + scrub(json.dumps(CHECKS[-1], sort_keys=True, default=str)), flush=True)


def note(name, **data):
    RAW["steps"].append(json.loads(scrub(json.dumps({"note": name, **data}, default=str))))
    print("NOTE " + scrub(json.dumps({"note": name, **data}, sort_keys=True, default=str)), flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def sh(*cmd, input=None, timeout=300):
    return subprocess.run(list(cmd), input=input, capture_output=True, text=True, timeout=timeout)


# ── registry logs (the "fake registry client": every request, with host, client address, user and status) ──────
def reg_rows(k):
    r = sh("docker", "logs", FX["containers"][k])
    reqs, order = {}, []
    for line in (r.stdout + "\n" + r.stderr).splitlines():
        if not line.startswith("{"):
            continue
        try:
            j = json.loads(line)
        except ValueError:
            continue
        rid = j.get("http.request.id")
        if not rid:
            continue
        q = reqs.setdefault(rid, {"user": None, "status": None})
        for src, dst in (("http.request.host", "host"), ("http.request.method", "method"), ("http.request.uri", "uri"),
                         ("http.request.remoteaddr", "client")):
            if src in j:
                q[dst] = j[src]
        if "auth.user.name" in j:
            q["user"] = j["auth.user.name"]
        m = re.match(r'error authenticating user "(.*)": ', j.get("msg", ""))
        if m:
            q["user"] = m[1]
        if j.get("msg") == "response completed":
            q["status"], q["time"] = j.get("http.response.status"), j.get("time")
            if rid not in order:
                order.append(rid)
        elif j.get("msg", "").startswith("error authorizing context"):
            # a refused request (401) has no `response completed` line in this registry's JSON log; its refusal is logged here
            q["status"], q["time"] = 401, j.get("time")
            if rid not in order:
                order.append(rid)
    rows = []
    for rid in order:
        q = reqs[rid]
        ip = (q.get("client") or "").rsplit(":", 1)[0]
        rows.append({"time": q["time"], "host": q.get("host"), "method": q.get("method"), "uri": q.get("uri"), "status": q["status"],
                     "machine": M_OF_IP.get(ip, ip), "user": LABEL_OF.get(q["user"], q["user"] and "<other>")})
    return rows


def marks():
    time.sleep(1.5)
    return {k: len(reg_rows(k)) for k in HOST}


def window(before, tag):
    time.sleep(1.5)
    out = {k: reg_rows(k)[before[k]:] for k in HOST}
    for k, rows in out.items():
        RAW["rows"].setdefault(tag, {})[k] = rows
    return out


def is_blob_ok(r):
    return r["method"] == "GET" and "/blobs/" in (r["uri"] or "") and (r["status"] or 0) < 400


def users_in(rows):
    return Counter(r["user"] for r in rows if r["user"])


# ── docker events of the pods' containers, on every machine ──────────────────────────────────────────────────
class Watch:
    def __init__(self):
        self.procs, self.files = {}, {}

    def start(self, m):
        path = os.path.join(OUT, f"docker-events-{m}.jsonl")
        self.files[m] = path
        f = open(path, "w")
        self.procs[m] = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--format", "{{json .}}",
                                          "--filter", "type=container"], stdout=f, stderr=subprocess.DEVNULL)

    def stop(self):
        for p in self.procs.values():
            p.terminate()

    def counts(self, t0_ns, t1_ns=None):
        """Counts of container events of pods (label nca.alloc) per action, summed over the machines, and per machine."""
        t1_ns = t1_ns or time.time_ns()
        total, per = Counter(), {}
        for m, path in self.files.items():
            c = Counter()
            for line in open(path):
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if t0_ns <= e.get("timeNano", 0) <= t1_ns and "nca.alloc" in e.get("Actor", {}).get("Attributes", {}):
                    c[e["Action"].split(":")[0]] += 1
            per[m] = dict(c)
            total.update(c)
        return dict(total), per


WATCH = Watch()
TOUCH = ("create", "start", "die", "kill", "stop", "destroy", "restart", "oom")


def touched(counts):
    return sum(v for k, v in counts.items() if k in TOUCH)


# ── the cluster ─────────────────────────────────────────────────────────────────────────────────────────────
KEYSTR = None
cluster = None


def api(m, method, path, body=None):
    key = ApiKey.parse(KEYSTR)
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=key.tls_context(), timeout=30)
    headers = {"Authorization": f"Bearer {key.bearer()}", "X-NCA-API-Version": "3"}
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    conn.request(method, path, body=data, headers=headers)
    resp = conn.getresponse()
    text = resp.read().decode()
    conn.close()
    return resp.status, text


def events():
    items, cursor = [], 0
    while True:
        status, body = api("m2", "GET", "/v3/events?limit=1000" + (f"&cursor={cursor}" if cursor else ""))
        page = json.loads(body)["items"]
        items += page
        if len(page) < 1000:
            return items
        cursor = page[-1]["id"]


def state():
    return {"revision": cluster.status().revision, "events": [(e["id"], e["type"]) for e in events()],
            "apps": sorted(a.id for a in cluster.apps.list())}


def attempt(*resources, dry_run=False):
    try:
        return cluster.deploy(*resources, dry_run=dry_run), None
    except nca.ContainerAppsError as exc:
        return None, exc


def describe(exc):
    return {"class": type(exc).__name__, "code": getattr(exc, "code", None), "status": getattr(exc, "status", None),
            "path": getattr(exc, "path", None), "message": getattr(exc, "message", str(exc))}


MACHINE_NAME = {}


def machine_of(pod):
    """The name (m1..m4) of the pod's machine. Machine ids are given in the order of joining, and m4 joins before m3 here,
    so the name is read from the machine's address."""
    if not pod.machine_id:
        return None
    if pod.machine_id not in MACHINE_NAME:
        for m in cluster.machines.list():
            MACHINE_NAME[m.id] = M_OF_IP.get(m.address.rsplit(":", 1)[0], m.address)
    return MACHINE_NAME[pod.machine_id]


def pods_of(app_id):
    return [{"id": p.id, "machine": machine_of(p), "generation": p.generation, "created": p.created_at.isoformat(),
             "state": p.state, "ready": p.ready, "message": p.message} for p in cluster.apps.pods(app_id)]


def listing(m):
    return live.mx(m, "docker", "images", "--digests", "--no-trunc", "--format", "{{.Repository}}:{{.Tag}} {{.Digest}}")


def holders(digest):
    return [m for m in MACHINES if m in WATCH.files and digest in listing(m)]


def app(app_id, image, scale=1, **kw):
    return App(app_id, image=image, command=COMMAND, port=None, reserved_cpu=0.1, reserved_memory="64Mi", scale=scale, **kw)


def priv(ref, who, secret):
    return PrivateImage(ref, credentials=Login(username=USERS[who], password=Secret(secret)))


def img(key):
    return FX["images"][key]


def run(name, fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        check(f"{name}: stage ran to its end", False, error=scrub(f"{type(exc).__name__}: {exc}"))


# ── stages ──────────────────────────────────────────────────────────────────────────────────────────────────
def stage_bootstrap():
    global KEYSTR, cluster
    KEYSTR = R.init_cluster("m1", "cor214")
    rc2, _, _ = R.join("m2", "m1", role="controller")
    rc4, _, _ = R.join("m4", "m1", role="controller")
    ok = R.wait_until("3 controllers active", lambda: R.machines_active(R.Api(R.ip("m1"), KEYSTR), 3), 180, every=3, log=say)
    cluster = Cluster(f"https://{live.ip_of('m2')}:{live.ADMIN_PORT}", api_key=KEYSTR)
    ms = cluster.machines.list()
    check("a cluster of 3 controllers (m1, m2, m4) is active and m3 has not joined", bool(ok) and rc2 == 0 and rc4 == 0 and len(ms) == 3,
          machines=[m.address for m in ms], leader=cluster.status().leader_id)
    for m in ("m1", "m2", "m4"):
        WATCH.start(m)
    cluster.secrets.set("pw-a", CREDS["a"]["pw1"])
    cluster.secrets.set("pw-a2", CREDS["a"]["pw_user2"])
    cluster.secrets.set("pw-b", CREDS["b"]["pw"])
    cluster.secrets.set("pw-ghcr", CREDS["ghcr"]["pw"])
    cluster.secrets.set("pw-dhub", CREDS["dhub"]["pw"])
    RAW["secret_pw_a_first"] = {"version": cluster.secrets.get("pw-a").version, "updated_at": cluster.secrets.get("pw-a").updated_at.isoformat()}
    note("secrets set before any worker joined", names=[s.id for s in cluster.secrets.list()], uptime=uptime())


def stage_static():
    status, _ = api("m2", "GET", "/v3/registries")
    codes = {"GET /v3/registries": [status]}
    for method in ("GET", "PUT", "DELETE"):
        codes[f"{method} /v3/registries/reg-a:5000"] = [api("m2", method, "/v3/registries/reg-a:5000",
                                                          {"username": "x", "password": "y"} if method == "PUT" else None)[0]
                                                      for _ in range(3)]
    codes["DELETE /v3/registries/never-set.example:5000"] = [api("m2", "DELETE", "/v3/registries/never-set.example:5000")[0] for _ in range(3)]
    check("E1 the registries collection is gone: no `cluster.registries`, and every method on /v3/registries answers 404",
          not hasattr(cluster, "registries") and all(c == 404 for v in codes.values() for c in v), statuses=codes,
          has_attribute=hasattr(cluster, "registries"))
    params = {cls.__name__: [p for p in inspect.signature(cls.__init__).parameters if p != "self"] for cls in (App, nca.Job)}
    carriers = {cls: [p for p in ps if re.search(r"regist|login|credential|auth", p, re.I)] for cls, ps in params.items()}
    check("E1 no field of App or Job but `image` carries a login, and PrivateImage holds `ref` and `credentials` only",
          not any(carriers.values()) and [p for p in inspect.signature(PrivateImage.__init__).parameters if p != "self"] == ["ref", "credentials"],
          carriers=carriers)


CASES = [("postgres:16", "dhub", "dhub:library/postgres:16", "docker.io/library/postgres", "registry-1.docker.io"),
         ("acme/api", "dhub", "dhub:acme/api:latest", "docker.io/acme/api", "registry-1.docker.io"),
         ("ghcr.io/acme/x", "ghcr", "ghcr:acme/x:latest", "ghcr.io/acme/x", "ghcr.io"),
         ("GHCR.IO/acme/x", "ghcr", "ghcr:acme/x:latest", "ghcr.io/acme/x", "ghcr.io"),
         ("reg-a:5000/x", "a", "a:x:latest", "reg-a:5000/x", "reg-a:5000")]
SECRET_OF = {"a": "pw-a", "b": "pw-b", "ghcr": "pw-ghcr", "dhub": "pw-dhub"}
USER_OF = {"a": "a", "b": "b", "ghcr": "ghcr", "dhub": "dhub"}


def stage_lookups():
    order = list(CASES)
    RNG.shuffle(order)
    note("order of the 5 lookup cases (seed)", seed=SEED, order=[c[0] for c in order])
    for ref, reg, fixture_key, normalized, expected_host in order:
        who = USER_OF[reg]
        digest = img(fixture_key)["digest"]
        before_state, before = state(), marks()
        result, exc = attempt(app("probe", priv(ref, who, SECRET_OF[reg])), dry_run=True)
        after_state, win = state(), window(before, f"lookup {ref}")
        expected = win[reg]
        others = {k: len(rows) for k, rows in win.items() if k != reg}
        s = json.dumps(result.resolved_images) if result else ""
        label = f"E2 `{ref}`"
        check(f"{label}: the preview with the login resolves the tag to the pushed digest, on the pinned reference {normalized}",
              result is not None and digest in s and normalized in s, error=describe(exc) if exc else None,
              resolved=result.resolved_images if result else None)
        check(f"{label}: the registry for `{expected_host}` logged >= 1 request of its own user answered 200, all with Host `{expected_host}`",
              any(r["user"] == f"<user-{who}>" and r["status"] == 200 for r in expected) and all(r["host"] == expected_host for r in expected),
              requests=len(expected), users=dict(users_in(expected)), hosts=sorted({r["host"] for r in expected}))
        check(f"{label}: the other three registries logged 0 requests in that window", sum(others.values()) == 0, others=others)
        check(f"{label}: that preview commits nothing (revision, events and apps equal)", before_state == after_state,
              revision=(before_state["revision"], after_state["revision"]), events=(len(before_state["events"]), len(after_state["events"])))


def stage_cross_host():
    before = marks()
    dep, exc = attempt(app("xa", priv(img("a:live/app:5")["ref"], "a", "pw-a")), app("xb", priv(img("b:live/app:1")["ref"], "b", "pw-b")))
    ok_ready = False
    if exc is None:
        st = dep.wait_ready(timeout="5m")
        ok_ready = st.state == "ready"
    win = window(before, "cross-host xa xb")
    ua, ub = users_in(win["a"]), users_in(win["b"])
    check("E3 xa (reg-a) and xb (reg-b) deployed together reach ready", ok_ready, error=describe(exc) if exc else None,
          pods={a: pods_of(a) for a in ("xa", "xb")} if exc is None else None)
    check("E3 the log of reg-b holds 0 requests with the login of reg-a, and the log of reg-a 0 with the login of reg-b (window of that deploy)",
          ua.get("<user-b>", 0) == 0 and ub.get("<user-a>", 0) == 0 and ub.get("<user-a2>", 0) == 0, reg_a_users=dict(ua), reg_b_users=dict(ub))
    check("E3 each of the two logs holds its own login answered 200 for blobs (the images were pulled with them)",
          any(is_blob_ok(r) and r["user"] == "<user-a>" for r in win["a"]) and any(is_blob_ok(r) and r["user"] == "<user-b>" for r in win["b"]),
          reg_a_blob_ok=sum(is_blob_ok(r) for r in win["a"]), reg_b_blob_ok=sum(is_blob_ok(r) for r in win["b"]))


X1 = {}


def stage_main():
    d = img("a:live/app:1")
    before = marks()
    dep, exc = attempt(app("main", priv(d["digest_ref"], "a", "pw-a")))
    st = dep.wait_ready(timeout="5m") if exc is None else None
    win = window(before, "main first pod")
    pods = pods_of("main") if exc is None else []
    X1["machine"] = pods[0]["machine"] if pods else None
    check("E4 the login is set (secret, app `main` ready on a controller) before m3 joins",
          exc is None and st.state == "ready" and len(pods) == 1 and pods[0]["state"] == "ready" and len(cluster.machines.list()) == 3,
          error=describe(exc) if exc else None, pods=pods)
    check("E4 the first pull of `main` is by user a answered 200 for blobs to the machine that runs it",
          any(is_blob_ok(r) and r["user"] == "<user-a>" and r["machine"] == X1["machine"] for r in win["a"]), machine=X1["machine"])


def stage_late():
    before_join = [r for r in reg_rows("a") if r["machine"] == "m3"]
    rc, body, took = R.join("m3", "m1", role="worker", labels={"late": "yes"})
    ok = R.wait_until("4 machines active", lambda: R.machines_active(R.Api(R.ip("m1"), KEYSTR), 4), 180, every=3, log=say)
    WATCH.start("m3")
    d = img("a:live/app:2")
    held_before = holders(d["digest"])
    before = marks()
    dep, exc = attempt(app("late", priv(d["ref"], "a", "pw-a"), requires={"late": "yes"}))
    st = dep.wait_ready(timeout="5m") if exc is None else None
    win = window(before, "late worker")
    pods = pods_of("late") if exc is None else []
    check("E4 m3 joined as a worker after the login was set, and the cluster has 4 active machines", rc == 0 and bool(ok), join_seconds=round(took, 1))
    check("E4 m3's address was in no line of reg-a's log before the join", len(before_join) == 0, lines=len(before_join))
    check("E4 the private image `late` on reg-a is ready on m3 (the late-joined worker)",
          exc is None and st.state == "ready" and len(pods) == 1 and pods[0]["machine"] == "m3" and pods[0]["ready"],
          error=describe(exc) if exc else None, pods=pods, uptime=uptime())
    check("E4 m3 pulled the image itself: its Docker holds the digest (held nowhere before) and reg-a answered m3's blob GETs 200 to user a",
          held_before == [] and "m3" in holders(d["digest"]) and any(is_blob_ok(r) and r["user"] == "<user-a>" and r["machine"] == "m3" for r in win["a"]),
          held_before=held_before, holders=holders(d["digest"]), blob_ok_to_m3=sum(is_blob_ok(r) and r["machine"] == "m3" for r in win["a"]))


def stage_identical():
    first = RAW["secret_pw_a_first"]
    for _ in range(2):
        cluster.secrets.set("pw-a", CREDS["a"]["pw1"])
    si = cluster.secrets.get("pw-a")
    check("E5 `secrets.set` of the identical password twice more keeps `version` and `updated_at`",
          si.version == first["version"] and si.updated_at.isoformat() == first["updated_at"],
          first=first, now={"version": si.version, "updated_at": si.updated_at.isoformat()})
    before = state()
    dep, exc = attempt(app("main", priv(img("a:live/app:1")["digest_ref"], "a", "pw-a")))
    after = state()
    check("E5 an identical deploy of `main` is a no-op: action `unchanged`, revision and events equal",
          exc is None and dep.action == "unchanged" and before["revision"] == after["revision"] and before["events"] == after["events"],
          action=dep.action if dep else None, error=describe(exc) if exc else None, revision=(before["revision"], after["revision"]))


def new_pod_machines(app_id, known):
    return [p for p in pods_of(app_id) if p["id"] not in known]


def scale_until_pull(app_id, declare, digest, tag, max_scale=4):
    """Scales app_id up one pod at a time until a pod lands on a machine whose Docker held no image of `digest`
    (its pull). Returns dict(machine, scale, landed, window) or None."""
    landed = []
    for n in range(2, max_scale + 1):
        known = {p["id"] for p in pods_of(app_id)}
        held = holders(digest)
        before = marks()
        t0 = time.time_ns()
        dep, exc = attempt(declare(n))
        if exc is not None:
            return {"error": describe(exc), "landed": landed}
        dep.wait_ready(timeout="5m")
        new = new_pod_machines(app_id, known)
        win = window(before, f"{tag} scale {n}")
        landed.append({"scale": n, "new_pods": [(p["machine"], p["state"]) for p in new], "held_before": held})
        if any(p["machine"] not in held for p in new):
            return {"machine": [p["machine"] for p in new if p["machine"] not in held][0], "scale": n, "landed": landed, "window": win,
                    "t0": t0, "new": new}
    return {"machine": None, "landed": landed}


def snapshot_same(before, after):
    key = lambda ps: sorted((p["id"], p["machine"], p["generation"], p["created"]) for p in ps)  # noqa: E731
    return key(before) == key([p for p in after if p["id"] in {b["id"] for b in before}])


def stage_password():
    d = img("a:live/app:1")
    pods_before = pods_of("main")
    # the registry's own password is changed in place (htpasswd is re-read on change); then the secret
    path = os.path.join(live.WORK, "cor214", "htpasswd-a")
    with open(path, "wb") as f:  # same inode: the container's bind mount sees it
        f.write(open(os.path.join(live.WORK, "cor214", "htpasswd-a-2"), "rb").read())
    time.sleep(2)
    probe = lambda pw: registry_status("a", USERS["a"], pw)  # noqa: E731
    old, new = probe(CREDS["a"]["pw1"]), probe(CREDS["a"]["pw2"])
    note("registry a after its password changed (harness)", old_password_status=old, new_password_status=new)
    if not (old == 401 and new == 200):
        sh("docker", "restart", FX["containers"]["a"])
        time.sleep(4)
        old, new = probe(CREDS["a"]["pw1"]), probe(CREDS["a"]["pw2"])
        note("registry a restarted because its htpasswd was not re-read (harness)", old_password_status=old, new_password_status=new)
    check("E6 (harness) the registry refuses the old password and accepts the new one", old == 401 and new == 200, old=old, new=new)
    before_state = state()
    t0 = time.time_ns()
    cluster.secrets.set("pw-a", CREDS["a"]["pw2"])
    time.sleep(SETTLE)
    counts, per = WATCH.counts(t0)
    pods_after = pods_of("main")
    after_state = state()
    RAW["events_windows"].append({"step": "password changed", "counts": counts, "per_machine": per})
    check(f"E6 a changed password restarts 0 pods: 0 start/create/die/kill/stop/destroy events of pod containers on any machine in the {SETTLE} s after, same pods",
          touched(counts) == 0 and snapshot_same(pods_before, pods_after), counts=counts, per_machine=per, pods_before=pods_before, pods_after=pods_after,
          revision=(before_state["revision"], after_state["revision"]),
          new_cluster_events=[e for e in after_state["events"] if e not in before_state["events"]])
    res = scale_until_pull("main", lambda n: app("main", priv(d["digest_ref"], "a", "pw-a"), scale=n), d["digest"], "password")
    ok = res.get("machine") is not None
    mach = res.get("machine")
    rows = [r for r in res.get("window", {}).get("a", []) if r["machine"] == mach] if ok else []
    check("E6 the next pull uses the new password: a scale-up pod on a machine without the image is ready, its pull is answered 200 for user a, and user a had no failed login from that machine",
          ok and any(is_blob_ok(r) and r["user"] == "<user-a>" for r in rows) and not any(r["user"] == "<user-a>" and r["status"] == 401 for r in rows)
          and mach in holders(d["digest"]), landed=res.get("landed"), machine=mach, error=res.get("error"),
          rows_from_machine=dict(Counter(f"{r['method']} {r['status']} {r['user']}" for r in rows)))


def registry_status(k, user, pw):
    import base64
    import urllib.error
    import urllib.request
    port = sh("docker", "port", FX["containers"][k], "5000/tcp").stdout.splitlines()[0]
    ctx = ssl.create_default_context()
    ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
    req = urllib.request.Request(f"https://{port}/v2/")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{user}:{pw}".encode()).decode())
    try:
        return urllib.request.urlopen(req, context=ctx, timeout=10).status
    except urllib.error.HTTPError as e:
        return e.code


def first_pull(app_id, declare, digest, tag):
    before = marks()
    dep, exc = attempt(declare(1))
    if exc is None:
        dep.wait_ready(timeout="5m")
    window(before, f"{tag} first pod")
    return exc


def stage_credentials_change():
    d = img("a:live/app:3")
    declare = lambda who, secret: (lambda n: app("ch", priv(d["digest_ref"], who, secret), scale=n))  # noqa: E731
    exc = first_pull("ch", declare("a", "pw-a"), d["digest"], "ch")
    pods_before = pods_of("ch")
    check("E7 (setup) app `ch` with login a (now the changed password) is ready", exc is None and len(pods_before) == 1 and pods_before[0]["ready"],
          error=describe(exc) if exc else None, pods=pods_before)
    before_state = state()
    t0 = time.time_ns()
    dep, exc = attempt(declare("a2", "pw-a2")(1))
    time.sleep(SETTLE)
    counts, per = WATCH.counts(t0)
    pods_after = pods_of("ch")
    after_state = state()
    RAW["events_windows"].append({"step": "credentials changed by deploy", "counts": counts, "per_machine": per})
    check(f"E7 a deploy that changes only `credentials` (user and secret) restarts 0 pods and rolls nothing out: 0 container events in {SETTLE} s, same pods",
          exc is None and touched(counts) == 0 and snapshot_same(pods_before, pods_after), counts=counts, per_machine=per, action=dep.action if dep else None,
          error=describe(exc) if exc else None, pods_after=pods_after, revision=(before_state["revision"], after_state["revision"]))
    res = scale_until_pull("ch", lambda n: declare("a2", "pw-a2")(n), d["digest"], "ch-change")
    mach = res.get("machine")
    rows = [r for r in res.get("window", {}).get("a", []) if r["machine"] == mach] if mach else []
    check("E7 the next pull uses the changed login: a scale-up pod pulled on a machine without the image with user a2 (answered 200), and no request of user a came from it",
          mach is not None and any(is_blob_ok(r) and r["user"] == "<user-a2>" for r in rows) and not any(r["user"] == "<user-a>" for r in rows)
          and mach in holders(d["digest"]), landed=res.get("landed"), machine=mach, error=res.get("error"),
          users_from_machine=dict(users_in(rows)))


def stage_remove():
    d = img("a:live/app:4")
    ref = d["digest_ref"]
    exc = first_pull("rm", lambda n: app("rm", priv(ref, "a", "pw-a"), scale=n), d["digest"], "rm")
    pods_before = pods_of("rm")
    check("E8 (setup) app `rm` with login a is ready", exc is None and len(pods_before) == 1 and pods_before[0]["ready"], error=describe(exc) if exc else None,
          pods=pods_before)
    before_state = state()
    t0 = time.time_ns()
    dep1, exc1 = attempt(app("rm", ref, scale=1))
    time.sleep(SETTLE)
    counts, per = WATCH.counts(t0)
    pods_after = pods_of("rm")
    RAW["events_windows"].append({"step": "login removed", "counts": counts, "per_machine": per})
    after_state = state()
    check(f"E8 removing the login (same image, no credentials) is accepted and leaves the running pod running: 0 container events in {SETTLE} s, same pod, still ready",
          exc1 is None and touched(counts) == 0 and snapshot_same(pods_before, pods_after) and all(p["ready"] for p in pods_after), counts=counts, per_machine=per,
          action=dep1.action if dep1 else None, error=describe(exc1) if exc1 else None, pods_after=pods_after,
          revision=(before_state["revision"], after_state["revision"]))
    # repeated removal: two more identical deploys
    rep = []
    for i in range(2):
        s0 = state()
        dep, exc = attempt(app("rm", ref, scale=1))
        s1 = state()
        rep.append({"error": describe(exc) if exc else None, "action": dep.action if dep else None, "revision": (s0["revision"], s1["revision"]),
                    "events_equal": s0["events"] == s1["events"]})
    check("E9 the removal repeated twice more (3 in all) succeeds as a no-op: action `unchanged`, revision and events constant",
          all(r["error"] is None and r["action"] == "unchanged" and r["revision"][0] == r["revision"][1] and r["events_equal"] for r in rep), repeats=rep)
    # a scale-up pull from now on is anonymous
    held = holders(d["digest"])
    before = marks()
    dep, exc = attempt(app("rm", ref, scale=2))
    t_dep = time.monotonic()
    seen, first_failed, new_pod = [], None, None
    while time.monotonic() - t_dep < 60:
        ps = pods_of("rm")
        failed = [p for p in ps if p["state"] == "failed"]
        if failed and first_failed is None:
            first_failed, new_pod = round(time.monotonic() - t_dep, 1), failed[0]
        if first_failed is not None and time.monotonic() - t_dep > first_failed + 5:
            break
        time.sleep(1.0)
    win = window(before, "rm scale-up")
    mach = new_pod["machine"] if new_pod else None
    rows = [r for r in win["a"] if r["machine"] == mach] if mach else []
    check("E8 a scale-up pull after the removal fails authentication: the new pod is `failed` within 60 s with a refusal in its message",
          exc is None and new_pod is not None and bool(re.search(r"refus|declare|credential|unauthori", new_pod["message"] or "", re.I)),
          error=describe(exc) if exc else None, first_failed_seconds=first_failed, new_pod=new_pod, landed_on_holder=(mach in held))
    check("E8 for that machine the registry logged 0 requests with a user, >= 1 answered 401 and 0 blob GETs answered 200; the image is not on it",
          mach is not None and not any(r["user"] for r in rows) and any(r["status"] == 401 for r in rows) and not any(is_blob_ok(r) for r in rows)
          and mach not in holders(d["digest"]), machine=mach, rows=dict(Counter(f"{r['method']} {r['status']} {r['user']}" for r in rows)))
    ready = [p for p in pods_of("rm") if p["id"] == pods_before[0]["id"]]
    check("E8 the pod that was running before is still the same pod and still ready after the failed pull", len(ready) == 1 and ready[0]["ready"], pod=ready)
    # a host never set
    d1, e1 = attempt(app("anon", f"{live.SUBNET}.29:5000/live/busybox:stable"))
    if e1 is None:
        d1.wait_ready(timeout="5m")
    s0 = state()
    d2, e2 = attempt(app("anon", f"{live.SUBNET}.29:5000/live/busybox:stable"))
    s1 = state()
    check("E9 an app on a registry that never had a login deploys, and the same declaration again is `unchanged` (revision constant)",
          e1 is None and e2 is None and d2.action == "unchanged" and s0["revision"] == s1["revision"],
          first=d1.action if d1 else describe(e1), second=d2.action if d2 else describe(e2))


def stage_final():
    hashes = {}
    for m in ("m1", "m2", "m4"):
        status, body = api(m, "GET", "/v3/apps?limit=1000")
        items = json.loads(body)["items"]
        hashes[m] = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:16]
    check("E10 GET /v3/apps through the three controllers (m1, m2, m4) is equal", len(set(hashes.values())) == 1, hashes=hashes)
    foreign = {}
    totals = {}
    for k in HOST:
        rows = reg_rows(k)
        RAW["rows"].setdefault("all", {})[k] = len(rows)
        totals[k] = dict(users_in(rows))
        foreign[k] = sum(1 for r in rows if r["user"] and r["user"] not in {f"<user-{u}>" for u in OWN[k]})
    check("E3 over the whole run no registry's log holds a request with the login of another registry", sum(foreign.values()) == 0,
          foreign_requests=foreign, users_seen=totals)


def main():
    RAW["uptime_start"] = uptime()
    say("start " + RAW["uptime_start"])
    RAW["binary_sha256_m1"] = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    for name, fn in (("bootstrap", stage_bootstrap), ("static", stage_static), ("lookups", stage_lookups), ("cross-host", stage_cross_host),
                     ("main", stage_main), ("late", stage_late), ("identical", stage_identical), ("password", stage_password),
                     ("credentials", stage_credentials_change), ("remove", stage_remove), ("final", stage_final)):
        say(f"== {name}")
        run(name, fn)
    WATCH.stop()
    RAW["uptime_end"] = uptime()
    RAW["checks"] = CHECKS
    with open(os.path.join(OUT, "raw.json"), "w") as f:
        f.write(scrub(json.dumps(RAW, indent=1, default=str)))
    bad = [c["check"] for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS)} checks, {len(bad)} false; " + RAW["uptime_end"])
    for b in bad:
        print("FALSE " + scrub(b))
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
