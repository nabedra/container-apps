#!/usr/bin/env python3
"""COR-204: rollback redeploys the historical digest as a new revision (admin API v3, live cluster of ~/nca123/bin/live).

    LIVE_PREFIX=nca-bl-cor204 LIVE_SUBNET_PREFIX=172.31.252 python3 check.py OUT_DIR [--seed N] [--parts a,b,auto] [--tag c204]

Parts: a = the tag-moved part of the record (the "in-process" sentences, run live), b = the live part with web at r1/r2,
auto = the autoscaled app (inside part b of the record). The expectations are in expectations.md, committed before the first
run. The admin key is read from the cluster work folder and never printed. Product tree is never touched: a control is the same
check on another daemon binary.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Autoscale, Metric = nca.App, nca.Autoscale, nca.Metric

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--seed", type=int, default=204001)
ap.add_argument("--parts", default="a,b,auto")
ap.add_argument("--tag", default="c204")
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
PARTS = set(ARGS.parts.split(","))
TAG = ARGS.tag
RNG = random.Random(ARGS.seed)

KEY = live.api_key()
CTX = ssl.create_default_context(cadata=live.ca_pem())
PREFIX, SUBNET = live.PREFIX, live.SUBNET
REG = f"{SUBNET}.29:5000"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
LOOP = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
SMALL = dict(reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="2s", port=None, command=LOOP)
VOLATILE = re.compile(r"cpu|memory|usage|last_seen|uptime", re.I)

T0 = time.monotonic()
LOG = open(OUT / "check.log", "w")
FAILS: list[str] = []
TAGS: dict[str, list[int]] = {}
LOCK = threading.Lock()


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(text: str) -> None:
    line = f"[{time.monotonic() - T0:7.1f}s load {load()}] " + text.replace(KEY, "<key>")
    with LOCK:
        print(line, flush=True)
        LOG.write(line + "\n")
        LOG.flush()


def expect(tag: str, cond: bool, what: str, detail: str = "") -> bool:
    with LOCK:
        TAGS.setdefault(tag, [0, 0])[0 if cond else 1] += 1
        if not cond:
            FAILS.append(f"{tag} {what}")
    say(("ok   " if cond else "FAIL ") + f"[{tag}] {what}" + (f"  [{detail}]" if detail else ""))
    return bool(cond)


def info(what: str) -> None:
    say("info " + what)


def sha(text) -> str:
    return hashlib.sha256(text.encode() if isinstance(text, str) else text).hexdigest()


def sh(*cmd, input=None, env=None, check=True, timeout=300) -> str:
    done = subprocess.run(list(cmd), input=input, capture_output=True, text=True, env=env, timeout=timeout)
    if check and done.returncode:
        raise RuntimeError(f"{' '.join(cmd[:4])} exited {done.returncode}: {done.stderr.strip()[:300]}")
    return done.stdout


# ── raw HTTPS ────────────────────────────────────────────────────────────────────────────────────────────

def raw(m: str, method: str, path: str, timeout: float = 30.0) -> dict:
    hdr = {"Authorization": f"Bearer {KEY}", "Accept": "application/json", "X-NCA-API-Version": "3", "X-Request-Id": "req_" + uuid.uuid4().hex}
    conn = http.client.HTTPSConnection(live.ip_of(m), live.ADMIN_PORT, context=CTX, timeout=timeout)
    try:
        conn.request(method, path, headers=hdr)
        r = conn.getresponse()
        return {"status": r.status, "text": r.read().decode("utf-8", "replace")}
    finally:
        conn.close()


def get_json(m: str, path: str):
    r = raw(m, "GET", path)
    if r["status"] != 200:
        raise RuntimeError(f"GET {path} on {m}: {r['status']} {r['text'][:160]}")
    return json.loads(r["text"])


def pages(m: str, path: str) -> list:
    items, token = [], None
    while True:
        q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={token}" if token else "")
        d = get_json(m, q)
        items += d["items"]
        token = d.get("next_page_token")
        if not token:
            return items


def raw_items(text: str) -> dict[int, tuple[dict, str]]:
    """The items of a history answer: id -> (parsed, exact text of the item in the body)."""
    dec = json.JSONDecoder()
    i = text.index('"items"')
    j = text.index("[", i) + 1
    out = {}
    while True:
        while text[j] in " \n\r\t,":
            j += 1
        if text[j] == "]":
            return out
        obj, end = dec.raw_decode(text, j)
        out[obj["id"]] = (obj, text[j:end])
        j = end


def history_raw(app: str, m: str = "m1") -> dict[int, tuple[dict, str]]:
    r = raw(m, "GET", f"/v3/apps/{app}/history?limit=100")
    assert r["status"] == 200, r
    return raw_items(r["text"])


def app_get(app: str, m: str = "m1") -> dict:
    d = get_json(m, f"/v3/apps/{app}")
    return d


def without_version(d: dict) -> dict:
    return {k: v for k, v in d.items() if k != "version"}


# ── the SDK clients ──────────────────────────────────────────────────────────────────────────────────────

def client(m: str):
    return nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY)


CL = {m: client(m) for m in CTRL}
ADMIN = CL["m1"]


def leader() -> str:
    return f"m{int(live.cli('m1', 'cluster', 'status')['leader_id'])}"


def pick() -> str:
    return RNG.choice(CTRL)


# ── Docker side ──────────────────────────────────────────────────────────────────────────────────────────

class Events:
    """Container events of the inner Docker of every machine, from now on (`docker events`), kept in memory."""

    def __init__(self):
        self.rows: list[dict] = []
        self.procs = []
        for m in MACHINES:
            p = subprocess.Popen(["docker", "exec", live.container(m), "timeout", "7000", "docker", "events", "--filter", "type=container",
                                  "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            at = (e.get("Actor", {}).get("Attributes", {}) or {})
            self.rows.append({"m": m, "t": e.get("timeNano", 0) / 1e9, "action": e.get("Action", "").split(":")[0],
                              "id": e.get("id", "")[:12], "name": at.get("name"),
                              "gen": at.get("nca.generation"), "attrs": {k: v for k, v in at.items() if k.startswith("nca.")}})

    def of(self, app: str, t_from: float, t_to: float | None = None, actions=None) -> list[dict]:
        t_to = t_to or time.time() + 1
        return sorted((r for r in list(self.rows) if (r["name"] or "").startswith(f"nca-{app}-") and t_from <= r["t"] <= t_to
                       and (actions is None or r["action"] in actions)), key=lambda r: r["t"])

    def stop(self):
        for p in self.procs:
            p.terminate()


def containers(app: str, running_only: bool = False) -> list[dict]:
    out = []
    for m in MACHINES:
        args = ["docker", "ps", "--no-trunc", "--format", '{{.ID}}|{{.Names}}|{{.State}}|{{.Label "nca.generation"}}'] + ([] if running_only else ["-a"])
        for line in live.mx(m, *args).splitlines():
            cid, name, state, gen = (line.split("|") + ["", "", "", ""])[:4]
            if name.startswith(f"nca-{app}-"):
                out.append({"m": m, "id": cid, "name": name, "state": state, "gen": int(gen) if gen.isdigit() else None})
    return sorted(out, key=lambda c: (c["m"], c["name"]))


def proof(c: dict) -> dict:
    """What a running container really is: image id, that image's repo digests, /marker and the MODE variable."""
    m, cid = c["m"], c["id"]
    line = live.mx(m, "docker", "inspect", "--format", "{{.Image}}|{{json .Config.Env}}", cid).strip()
    image_id, _, env = line.partition("|")
    digests = json.loads(live.mx(m, "docker", "image", "inspect", "--format", "{{json .RepoDigests}}", image_id))
    marker = live.mx(m, "docker", "exec", cid, "cat", "/marker", check=False).strip()
    mode = next((e.split("=", 1)[1] for e in json.loads(env) if e.startswith("MODE=")), None)
    return {"m": m, "cid": cid[:12], "image_id": image_id, "repo_digests": digests, "marker": marker, "mode": mode, "gen": c.get("gen")}


def registry_get(port: str, repo: str, ref: str, method="GET"):
    import urllib.request
    req = urllib.request.Request(f"http://{port}/v2/{repo}/manifests/{ref}", method=method, headers={"Accept": ACCEPT})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.headers.get("Docker-Content-Digest"), resp.read()


def config_digest(port: str, repo: str, digest: str):
    _, body = registry_get(port, repo, digest)
    doc = json.loads(body)
    if "manifests" in doc:
        import os
        arch = {"x86_64": "amd64", "aarch64": "arm64"}.get(os.uname().machine, os.uname().machine)
        pick_ = [x for x in doc["manifests"] if x.get("platform", {}).get("os") == "linux" and x.get("platform", {}).get("architecture") == arch]
        return config_digest(port, repo, pick_[0]["digest"]) if pick_ else None
    return doc.get("config", {}).get("digest")


class Images:
    """Images of one repository of the fixture registry: build `FROM busybox:stable` + a marker, push, read the digests."""

    def __init__(self, name: str):
        self.port = sh("docker", "port", f"{PREFIX}-registry", "5000/tcp").splitlines()[0].strip()
        self.name = f"live/{name}"
        self.repo = f"{REG}/{self.name}"
        self.local_ids: list[str] = []
        self.local_tags: list[str] = []
        self.d: dict[str, str] = {}
        self.cfg: dict[str, str | None] = {}

    def push(self, tag: str, marker: str, key: str) -> None:
        local = f"{self.port}/{self.name}:{tag}"
        self.local_ids.append(sh("docker", "build", "-q", "-t", local, "-", input=f"FROM busybox:stable\nRUN echo {marker} > /marker\n").strip())
        self.local_tags.append(local)
        pushed = sh("docker", "push", local)
        found = re.findall(r"digest: (sha256:[0-9a-f]{64})", pushed)
        digest, _ = registry_get(self.port, self.name, tag, method="HEAD")
        self.d[key] = digest
        self.cfg[key] = config_digest(self.port, self.name, digest)
        info(f"image {self.name}:{tag} marker {marker} ({key}): registry digest {digest}, docker push digest {found[-1] if found else None}, config digest {self.cfg[key]}")
        expect("SETUP", bool(found) and found[-1] == digest, f"{self.name}:{tag} the digest of docker push equals the registry's")

    def tag_digest(self, tag: str) -> str:
        return registry_get(self.port, self.name, tag, method="HEAD")[0]

    def ref(self, key: str) -> str:
        return f"{self.repo}@{self.d[key]}"

    def drop(self) -> None:
        for t in dict.fromkeys(self.local_tags):
            sh("docker", "rmi", t, check=False)
        for i in dict.fromkeys(self.local_ids):
            sh("docker", "rmi", i, check=False)


# ── samplers ─────────────────────────────────────────────────────────────────────────────────────────────

class Sampler(threading.Thread):
    """status + pods of one app every 0.5 s, through the three controllers in turn (own SDK clients)."""

    def __init__(self, app: str):
        super().__init__(daemon=True)
        self.app = app
        self.clients = [client(m) for m in CTRL]
        self.rows: list[dict] = []
        self.halt = threading.Event()

    def run(self):
        i = 0
        while not self.halt.is_set():
            c, m = self.clients[i % 3], CTRL[i % 3]
            i += 1
            t0 = time.time()
            try:
                st = c.apps.status(self.app)
                pods = c.apps.pods(self.app)
                row = {"t": t0, "t1": time.time(), "via": m, "state": st.state, "gen": st.generation, "rev": st.revision, "desired": st.desired_pods,
                       "ready": st.ready_pods, "stopped": st.stopped, "n": len(pods),
                       "pods": [(p.id, p.generation, p.ready, p.image) for p in pods]}
            except Exception as exc:  # noqa: BLE001
                row = {"t": t0, "t1": time.time(), "via": m, "err": f"{type(exc).__name__}: {str(exc)[:100]}"}
            self.rows.append(row)
            self.halt.wait(max(0.0, 0.5 - (time.time() - t0)))

    def end(self):
        self.halt.set()
        self.join(5)
        for c in self.clients:
            c.close()

    def window(self, t_from: float, t_to: float) -> list[dict]:
        return [r for r in list(self.rows) if t_from <= r["t"] <= t_to]

    def max_gen(self, t_to: float | None = None) -> int:
        g = 0
        for r in list(self.rows):
            if "err" in r or (t_to is not None and r["t"] > t_to):
                continue
            g = max([g, r["gen"]] + [p[1] for p in r["pods"]])
        return g


EV: Events
SAMPLERS: dict[str, Sampler] = {}


def gen_seen(app: str, t_to: float | None = None) -> int:
    """Highest generation the app has had so far: samples and Docker's container labels."""
    g = SAMPLERS[app].max_gen(t_to)
    for r in EV.of(app, 0, t_to):
        if (r["gen"] or "").isdigit():
            g = max(g, int(r["gen"]))
    return g


# ── snapshots of controllers ─────────────────────────────────────────────────────────────────────────────

def strip(o):
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if not VOLATILE.search(k)}
    if isinstance(o, list):
        return [strip(v) for v in o]
    return o


def api_snapshot(m: str, app: str) -> dict:
    s: dict = {}
    g = raw(m, "GET", f"/v3/apps/{app}")
    s["get"] = [g["status"], sha(g["text"])]
    s["version"] = json.loads(g["text"]).get("version") if g["status"] == 200 else None
    h = raw(m, "GET", f"/v3/apps/{app}/history?limit=100")
    s["hist_sha"] = sha(h["text"])
    s["hist_ids"] = [i["id"] for i in json.loads(h["text"])["items"]] if h["status"] == 200 else None
    st = raw(m, "GET", "/v3/cluster/status")
    s["revision"] = json.loads(st["text"]).get("revision") if st["status"] == 200 else None
    ev = pages(m, "/v3/events")
    ids = [e.get("id", e.get("seq")) for e in ev]
    s["events"] = [len(ev), max(ids) if ids else 0]
    p = get_json(m, f"/v3/apps/{app}/pods")
    s["pods"] = sorted((strip(i) for i in p["items"]), key=lambda i: json.dumps(i, sort_keys=True))
    return s


def db_dump(m: str) -> str:
    sql = (
        "select 'meta', key, value from state_meta where key in ('cluster_revision','deployment_seq','incarnation_seq') order by key;"
        "select 'app_decl', * from app_decl order by app;"
        "select 'revision_v2', * from revision_v2 order by kind, resource_id, revision;"
        "select 'resource', * from resource where kind in ('app','route','volume','pod') order by app, kind, name;"
        "select 'deployment', count(*), ifnull(max(seq),0) from deployment;"
        "select 'event', count(*), ifnull(max(seq),0) from event;"
    )
    r = subprocess.run(["docker", "exec", live.container(m), "sqlite3", "-readonly", "-cmd", ".mode quote", "/var/lib/nca/state.db", sql],
                       capture_output=True, text=True, timeout=60)
    return f"ERROR {r.returncode} {r.stderr.strip()[:200]}" if r.returncode else r.stdout


def snap_all(app: str) -> dict:
    return {m: {"api": api_snapshot(m, app), "db": db_dump(m)} for m in CTRL}


def diff_snap(a: dict, b: dict) -> list[str]:
    out = []
    for m in CTRL:
        if a[m]["db"] != b[m]["db"]:
            out.append(f"{m}:db")
        for k in a[m]["api"]:
            if a[m]["api"][k] != b[m]["api"][k]:
                out.append(f"{m}:{k}")
    return out


def across(s: dict) -> list[str]:
    out = []
    first = CTRL[0]
    for m in CTRL[1:]:
        if s[m]["db"] != s[first]["db"]:
            out.append(f"{m}:db")
        for k in ("get", "hist_sha", "hist_ids", "revision", "events", "version"):
            if s[m]["api"][k] != s[first]["api"][k]:
                out.append(f"{m}:{k}")
    return out


def quiet(app: str, limit: float = 90.0, gap: float = 3.0) -> tuple[dict, float, bool]:
    t0 = time.monotonic()
    while True:
        a = snap_all(app)
        time.sleep(gap)
        b = snap_all(app)
        if not diff_snap(a, b) and not across(b):
            return b, time.monotonic() - t0, True
        if time.monotonic() - t0 > limit:
            return b, time.monotonic() - t0, False


# ── helpers of the cases ─────────────────────────────────────────────────────────────────────────────────

def mkapp(app_id: str, image: str, scale, mode: str | None = None):
    kw = dict(SMALL)
    if mode is not None:
        kw["env"] = {"MODE": mode}
    return App(app_id, image=image, scale=scale, **kw)


def deploy_ready(app, via: str | None = None, refresh: bool = False, timeout="4m"):
    c = CL[via or pick()]
    t0 = time.time()
    dep = c.deploy(app, refresh_images=refresh) if refresh else c.deploy(app)
    dep.wait_ready(timeout=timeout)
    return dep, time.time() - t0


def wait_rollout(app: str, desired: int, gen_above: int, want_ref: str, timeout: float, stopped_ok: bool = False) -> dict:
    """Until apps.pods lists exactly `desired` pods, all ready, of one generation above `gen_above`, all on `want_ref`, and exactly
    `desired` containers run (running list of the 4 machines)."""
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        st = ADMIN.apps.status(app)
        pods = ADMIN.apps.pods(app)
        cs = containers(app, running_only=True)
        ok = (len(pods) == desired and all(p.ready and p.generation == st.generation and p.image == want_ref for p in pods)
              and st.generation > gen_above and len(cs) == desired and st.ready_pods == desired)
        last = (st.generation, len(pods), [(p.generation, p.ready, p.image.split("@")[-1][:15]) for p in pods], len(cs))
        if ok:
            return {"ok": True, "seconds": time.time() - t0, "gen": st.generation, "pods": pods, "containers": cs, "t_end": time.time()}
        time.sleep(1.0)
    return {"ok": False, "seconds": time.time() - t0, "last": last, "t_end": time.time()}


def check_running(tag: str, what: str, cs: list[dict], img: Images, key: str, marker: str, mode: str | None, gen: int | None = None) -> None:
    rows = [proof(c) for c in cs]
    good = all(f"{img.repo}@{img.d[key]}" in r["repo_digests"] and r["image_id"] == img.cfg[key] and r["marker"] == marker
               and (mode is None or r["mode"] == mode) and (gen is None or r["gen"] == gen) for r in rows)
    expect(tag, bool(rows) and good, f"{what}: {len(rows)} running containers, each image id = config digest of {key}, RepoDigests has {key}, marker {marker!r}"
           + (f", MODE {mode!r}" if mode else ""),
           "; ".join(f"{r['m']} {r['cid']} gen {r['gen']} {r['image_id'][:19]} marker {r['marker']!r} mode {r['mode']!r}" for r in rows))


def surge_check(tag: str, what: str, app: str, desired: int, t_call: float, t_end: float, running_before: list[dict], new_gen: int) -> None:
    """Surge-then-retire from the Docker events: running count in [desired, desired + 1]; an old container dies only after a
    replacement of the new generation started; ready pods of the samples never below `desired`."""
    ev = EV.of(app, t_call - 0.5, t_end + 3, actions={"start", "die"})
    running = {c["id"][:12] for c in running_before}
    count = len(running)
    lo = hi = count
    new_starts = old_dies = 0
    bad = []
    for e in ev:
        if e["action"] == "start":
            running.add(e["id"])
            if (e["gen"] or "").isdigit() and int(e["gen"]) == new_gen:
                new_starts += 1
        elif e["action"] == "die":
            if e["id"] in running:
                running.discard(e["id"])
                old = not ((e["gen"] or "").isdigit() and int(e["gen"]) == new_gen)
                if old:
                    old_dies += 1
                    if old_dies > new_starts:
                        bad.append(f"old container {e['id']} died at +{e['t'] - t_call:.1f}s with {new_starts} replacement(s) started")
        count = len(running)
        lo, hi = min(lo, count), max(hi, count)
    expect(tag, lo >= desired and hi <= desired + 1 and not bad,
           f"{what}: from the Docker events the running containers of {app} stay within {desired} to {desired + 1} (min {lo}, max {hi}); new starts {new_starts}, old deaths {old_dies}; "
           f"every old container dies after a replacement started" + (f" (violations {bad[:3]})" if bad else ""))
    smp = SAMPLERS[app].window(t_call, t_end)
    good = [r for r in smp if "err" not in r]
    ready = [sum(1 for p in r["pods"] if p[2]) for r in good]
    gaps = [b["t"] - a["t"] for a, b in zip(smp, smp[1:])]
    errs = len(smp) - len(good)
    expect(tag, bool(ready) and min(ready) >= desired and errs == 0,
           f"{what}: ready pods in {len(good)} samples from the call to the end never below {desired} (min {min(ready) if ready else None}, max {max(ready) if ready else None}, read errors {errs})",
           f"largest gap between samples {max(gaps) if gaps else 0:.2f}s, gaps over 1s: {sum(1 for g in gaps if g > 1.0)}, load {load()}")


def same_entry(a: dict, b: dict) -> bool:
    return all(a[k] == b[k] for k in ("kind", "resource_id", "spec", "resolved_images"))


def rollback_case(tag: str, label: str, app: str, target_id: int, target_entry: dict, expect_app_doc: dict, desired: int, img: Images, key: str,
                  marker: str, mode: str | None, ref_key: str, timeout: float) -> dict:
    """One counted rollback: the call, the revision arithmetic, the new history entry, and the rollout until `desired` ready pods."""
    via = pick()
    rev_before = ADMIN.status().revision
    hist_before = [h.id for h in ADMIN.apps.history(app)]
    raw_before = history_raw(app)
    gen_before = gen_seen(app)
    running_before = containers(app, running_only=True)
    t_call = time.time()
    dep = CL[via].apps.rollback(app, target_id)
    t_ret = time.time()
    rev_after = ADMIN.status().revision
    hist_after = ADMIN.apps.history(app)
    raw_after = history_raw(app)
    new = hist_after[0] if hist_after else None
    expect(tag, dep.revision == rev_before + 1 and rev_after == rev_before + 1,
           f"{label}: rollback to {target_id} through {via} returns revision {dep.revision}, cluster revision {rev_before} -> {rev_after} (+1)",
           f"action {dep.action}, returned in {t_ret - t_call:.2f}s")
    expect(tag, [h.id for h in hist_after][1:] == hist_before and len(hist_after) == len(hist_before) + 1 and new.id == rev_after,
           f"{label}: history gains exactly one entry (ids {hist_before} -> {[h.id for h in hist_after]}); the new id is the new cluster revision")
    nd = raw_after[new.id][0]
    expect(tag, same_entry(nd, target_entry),
           f"{label}: the new entry {new.id} equals entry {target_id} in kind, resource_id, spec and resolved_images; resolved_images {nd['resolved_images']}")
    expect(tag, nd["resolved_images"] == target_entry["resolved_images"] and list(nd["resolved_images"].values()) == [img.ref(ref_key)],
           f"{label}: resolved_images of the new entry is the pin of {ref_key} ({img.ref(ref_key)})")
    same = all(raw_after[i][1] == raw_before[i][1] for i in raw_before)
    expect(tag, same and set(raw_before) <= set(raw_after), f"{label}: the raw text of each of the {len(raw_before)} earlier history entries is byte-identical after the rollback")
    expect(tag, without_version(app_get(app)) == expect_app_doc, f"{label}: GET /v3/apps/{app} (without version) equals the declaration read when entry {target_id} was current")
    res = wait_rollout(app, desired, gen_before, img.ref(ref_key), timeout)
    expect(tag, res["ok"], f"{label}: within {timeout:.0f}s exactly {desired} pods are ready at one generation above every earlier one ({gen_before}), all on {img.ref(ref_key)}",
           f"{res['seconds']:.1f}s after the call, generation {res.get('gen')}, last {res.get('last')}, load {load()}")
    if res["ok"]:
        check_running(tag, f"{label}: running containers", res["containers"], img, key, marker, mode, gen=res["gen"])
        surge_check(tag, f"{label}: rollout", app, desired, t_call, res["t_end"], running_before, res["gen"])
        late = [c for c in containers(app, running_only=True) if c["gen"] != res["gen"]]
        expect(tag, not late, f"{label}: no container of an older generation is left running at the end ({len(late)})")
    return {"res": res, "new": new.id, "t_call": t_call, "gen_before": gen_before, "gen_after": res.get("gen")}


# ── the run ──────────────────────────────────────────────────────────────────────────────────────────────

def stopped_case(tag: str, label: str, app: str, target_id: int, target_entry: dict, desired: int, img: Images, key: str, marker: str, mode: str | None,
                 ref_key: str) -> None:
    ADMIN.apps.stop(app)
    t0 = time.time()
    while time.time() - t0 < 120:
        st = ADMIN.apps.status(app)
        if st.stopped and not ADMIN.apps.pods(app) and not containers(app, running_only=True):
            break
        time.sleep(1.0)
    st = ADMIN.apps.status(app)
    expect(tag, st.stopped and not ADMIN.apps.pods(app) and not containers(app, running_only=True),
           f"{label}: after apps.stop the app is stopped with 0 pods and 0 running containers ({time.time() - t0:.1f}s)", f"state {st.state}")
    rev_before = ADMIN.status().revision
    gen_before = gen_seen(app)
    hist_before = len(ADMIN.apps.history(app))
    via = pick()
    t_call = time.time()
    dep = CL[via].apps.rollback(app, target_id)
    t_ret = time.time()
    expect(tag, dep.revision == rev_before + 1 and ADMIN.status().revision == rev_before + 1 and len(ADMIN.apps.history(app)) == hist_before + 1,
           f"{label}: rollback to {target_id} of the stopped app through {via} commits revision {dep.revision} (+1) and one history entry", f"action {dep.action}")
    newest = history_raw(app)
    top = newest[max(newest)][0]
    expect(tag, same_entry(top, target_entry), f"{label}: the new entry equals entry {target_id}")
    polls = []
    while time.time() - t_ret < 40:
        st = ADMIN.apps.status(app)
        polls.append((st.stopped, st.state, len(ADMIN.apps.pods(app)), len(containers(app, running_only=True))))
        time.sleep(1.0)
    bad = [p for p in polls if not (p[0] and p[2] == 0 and p[3] == 0)]
    created = EV.of(app, t_call, time.time(), actions={"create", "start"})
    expect(tag, not bad and not created and len(polls) >= 20,
           f"{label}: the app stays stopped: {len(polls)} polls in 40s after the rollback, 0 pods and 0 containers in each ({len(bad)} violations), {len(created)} create or start container events",
           f"first states {polls[:2]}")
    ADMIN.apps.start(app)
    res = wait_rollout(app, desired, gen_before, img.ref(ref_key), 180)
    expect(tag, res["ok"], f"{label}: after apps.start, within 180s {desired} pods are ready on the rolled-back declaration ({img.ref(ref_key)}) at a generation above every earlier one ({gen_before})",
           f"{res['seconds']:.1f}s, generation {res.get('gen')}, last {res.get('last')}")
    if res["ok"]:
        check_running(tag, f"{label}: containers after start", res["containers"], img, key, marker, mode, gen=res["gen"])


def part_a(other_ids):
    pin = f"{TAG}-pin"
    img = Images(f"pin-{TAG}")
    img.push("stable", "A", "A")
    scale = 3
    dep, secs = deploy_ready(mkapp(pin, f"{img.repo}:stable", scale))
    expect("A1", dep.action == "created", f"deploy v1 (digest A): action {dep.action}, revision {dep.revision}, ready in {secs:.1f}s")
    h = history_raw(pin)
    r1 = min(h)
    r1_entry = h[r1][0]
    r1_doc = without_version(app_get(pin))
    expect("A1", list(r1_entry["resolved_images"].values()) == [img.ref("A")], f"r1 = {r1} has resolved_images {r1_entry['resolved_images']}")
    time.sleep(6)
    res = wait_rollout(pin, scale, 0, img.ref("A"), 60)
    expect("A1", res["ok"], f"3 pods ready on digest A", f"{res.get('last')}")
    img.push("stable", "B", "B")
    dep, secs = deploy_ready(mkapp(pin, f"{img.repo}:stable", scale), refresh=True)
    expect("A1", dep.action == "updated", f"redeploy with refresh_images=True after the tag moved to B: action {dep.action}, revision {dep.revision}, ready in {secs:.1f}s")
    h = history_raw(pin)
    r2 = max(h)
    r2_entry = h[r2][0]
    expect("A1", list(r2_entry["resolved_images"].values()) == [img.ref("B")] and r2 > r1, f"r2 = {r2} has resolved_images {r2_entry['resolved_images']}")
    res = wait_rollout(pin, scale, 0, img.ref("B"), 120)
    expect("A1", res["ok"], "3 pods ready on digest B", f"{res.get('last')}")
    expect("A1", img.tag_digest("stable") == img.d["B"], f"the tag now serves B in the registry ({img.tag_digest('stable')})")
    time.sleep(8)
    snap0, q, qok = quiet(pin)
    expect("A1", qok, f"quiet before the rollback: two snapshots 3s apart equal on every controller, and equal across ({q:.1f}s)")
    before_other = {o: [c["id"] for c in containers(o)] for o in other_ids}
    t_a = time.time()
    # A2/A3
    out = rollback_case("A2", "A2 rollback pin to r1", pin, r1, r1_entry, r1_doc, scale, img, "A", "A", None, "A", 120)
    expect("A2", img.tag_digest("stable") == img.d["B"], "at the end of the rollout the registry's tag still serves B")
    pods = ADMIN.apps.pods(pin)
    expect("A2", all(p.image == img.ref("A") for p in pods) and len(pods) == scale, f"every pod's image is {img.ref('A')} ({[p.image.split('@')[-1][:15] for p in pods]})")
    r3 = out["new"]
    h_now = history_raw(pin)
    expect("A3", all(h_now[i][1] == h[i][1] for i in (r1, r2)), f"A3 entries r1={r1} and r2={r2} byte-identical to the read before the rollback ({sha(h[r1][1])[:12]}, {sha(h[r2][1])[:12]})")
    # A4 refusals
    time.sleep(10)
    snap1, q, qok = quiet(pin)
    expect("A4", qok, f"quiet before the refusals ({q:.1f}s)")
    other_hist = history_raw(other_ids[0]) if other_ids else {}
    foreign = max(other_hist) if other_hist else None
    newest = max(history_raw(pin))
    cases = [("other-app-revision", foreign, None), ("above-newest", newest + 1, None), ("stale-if-version", r2, "stale")]
    jobs = [(name, rev, kind, m) for (name, rev, kind) in cases for m in CTRL]
    RNG.shuffle(jobs)
    info(f"A4 order of the 9 refusals (seed {ARGS.seed}): {[(n, m) for n, _, _, m in jobs]}; leader {leader()}")
    t_first = time.time()
    snap = snap1
    for name, rev, kind, m in jobs:
        ver = app_get(pin)["version"]
        exc = None
        try:
            CL[m].apps.rollback(pin, rev, if_version=(ver - 1) if kind == "stale" else None)
        except Exception as e:  # noqa: BLE001
            exc = e
        if kind == "stale":
            okc = type(exc) is nca.ConflictError and getattr(exc, "code", None) == "conflict"
        else:
            okc = type(exc) in (nca.NotFoundError, nca.ValidationError) and getattr(exc, "code", None) in ("not_found", "invalid")
        after = snap_all(pin)
        d, ac = diff_snap(snap, after), across(after)
        expect("A4", okc and not d and not ac,
               f"A4 {name} (revision {rev}) through {m}: {type(exc).__name__ if exc else 'no error'} {getattr(exc, 'code', None)}; state dump (API and stored, 3 controllers) {'identical' if not d else d}, {'equal' if not ac else ac} across controllers")
        snap = after
    ev = EV.of(pin, t_first, time.time())
    expect("A4", not ev, f"A4 the machines' Docker holds {len(ev)} container events of {pin} in the window of the 9 refusals")
    expect("A4", len(history_raw(pin)) == len(h_now) and ADMIN.status().revision == snap1[CTRL[0]]["api"]["revision"], "A4 history length and cluster revision are those before the refusals")
    # A5 stopped
    stopped_case("A5", "A5 stopped pin", pin, r2, r2_entry, scale, img, "B", "B", None, "B")
    h_end = history_raw(pin)
    expect("A3", all(h_end[i][1] == h[i][1] for i in (r1, r2)), f"A3 at the end of part A the entries r1 and r2 are still byte-identical")
    after_other = {o: [c["id"] for c in containers(o)] for o in other_ids}
    expect("A6", after_other == before_other, f"other apps untouched during part A: container ids {before_other} -> {after_other}")
    return img


def part_b(other_ids):
    web = f"{TAG}-web"
    img = Images(f"web-{TAG}")
    img.push("v1", "v1", "v1")
    img.push("v2", "v2", "v2")
    expect("B1", img.d["v1"] != img.d["v2"], "the two tags v1 and v2 have different digests")
    dep, secs = deploy_ready(mkapp(web, f"{img.repo}:v1", 4, "one"))
    expect("B1", dep.action == "created", f"web r1 (tag v1, MODE=one, scale 4): action {dep.action}, revision {dep.revision}, ready in {secs:.1f}s")
    h = history_raw(web)
    r1 = min(h)
    r1_entry = h[r1][0]
    r1_doc = without_version(app_get(web))
    res = wait_rollout(web, 4, 0, img.ref("v1"), 120)
    expect("B1", res["ok"] and list(r1_entry["resolved_images"].values()) == [img.ref("v1")], f"r1 = {r1}: 4 pods ready on v1, resolved_images {r1_entry['resolved_images']}", f"{res.get('last')}")
    dep, secs = deploy_ready(mkapp(web, f"{img.repo}:v2", 4, "two"))
    expect("B1", dep.action == "updated", f"web r2 (tag v2, MODE=two): action {dep.action}, revision {dep.revision}, ready in {secs:.1f}s")
    h = history_raw(web)
    r2 = max(h)
    r2_entry = h[r2][0]
    r2_doc = without_version(app_get(web))
    g_before = gen_seen(web)
    res = wait_rollout(web, 4, 0, img.ref("v2"), 180)
    expect("B1", res["ok"] and list(r2_entry["resolved_images"].values()) == [img.ref("v2")], f"r2 = {r2}: 4 pods ready on v2, resolved_images {r2_entry['resolved_images']}", f"{res.get('last')}")
    dep = CL[pick()].apps.restart(web)
    expect("B1", dep.action == "restarted", f"apps.restart: action {dep.action}")
    res = wait_rollout(web, 4, g_before, img.ref("v2"), 180)
    expect("B1", res["ok"], f"after the restart 4 pods ready on v2 at generation {res.get('gen')} (before {g_before})", f"{res.get('seconds', 0):.1f}s")
    time.sleep(12)
    snap, q, qok = quiet(web)
    expect("B1", qok, f"quiet before the first rollback ({q:.1f}s)")
    h_pre = history_raw(web)
    before_other = {o: [c["id"] for c in containers(o)] for o in other_ids}
    t_b = time.time()
    gens = []
    o1 = rollback_case("B2", "B2 rollback web to r1", web, r1, r1_entry, r1_doc, 4, img, "v1", "v1", "one", "v1", 180)
    time.sleep(12)
    o2 = rollback_case("B3", "B3a rollback web to r2", web, r2, r2_entry, r2_doc, 4, img, "v2", "v2", "two", "v2", 180)
    time.sleep(12)
    o3 = rollback_case("B3", "B3b rollback web to r1 again", web, r1, r1_entry, r1_doc, 4, img, "v1", "v1", "one", "v1", 180)
    gens = [o1["gen_after"], o2["gen_after"], o3["gen_after"]]
    expect("B3", all(g is not None for g in gens) and gens[0] > o1["gen_before"] and gens[1] > gens[0] and gens[2] > gens[1],
           f"the three rollouts run at strictly rising generations: {o1['gen_before']} (before) -> {gens}")
    time.sleep(10)
    h_post = history_raw(web)
    expect("B7", all(h_post[i][1] == h_pre[i][1] for i in h_pre) and all(h_post[i][1] == h[i][1] for i in (r1, r2)),
           f"B7 the {len(h_pre)} entries that existed before the first rollback are byte-identical after the three rollbacks (ids {sorted(h_pre)} -> {sorted(h_post)})")
    t_e = time.time()
    after_other = {o: [c["id"] for c in containers(o)] for o in other_ids}
    ev_other = [len(EV.of(o, t_b, t_e)) for o in other_ids]
    expect("B4", after_other == before_other and not any(ev_other),
           f"B4 other apps untouched across the three rollbacks: container ids {before_other} -> {after_other}; container events in the window {ev_other}")
    stopped_case("B5", "B5 stopped web", web, r2, r2_entry, 4, img, "v2", "v2", "two", "v2")
    h_end = history_raw(web)
    expect("B7", all(h_end[i][1] == h[i][1] for i in (r1, r2)), "B7 at the end of part B entries r1 and r2 of web are still byte-identical")
    return img


def part_auto():
    auto = f"{TAG}-auto"
    image = f"{REG}/live/busybox:stable"
    rule = [Metric.custom("q", target=100, source="external", max_age="1h")]

    def spec(hi):
        return App(auto, image=image, scale=Autoscale(min=1, max=hi, rules=rule, scale_up_cooldown="1s", scale_down_cooldown="1s"), **SMALL)

    dep, secs = deploy_ready(spec(4))
    a1 = min(history_raw(auto))
    expect("B6", dep.action == "created", f"auto a1 (bounds 1 to 4): action {dep.action}, revision {dep.revision}, ready in {secs:.1f}s")
    CL[pick()].apps.metrics_push(auto, "q", 300)
    t0 = time.time()
    while time.time() - t0 < 150 and ADMIN.apps.status(auto).desired_pods != 3:
        time.sleep(2)
    st = ADMIN.apps.status(auto)
    expect("B6", st.desired_pods == 3, f"after metrics_push q=300 the autoscaler takes the count to 3 ({st.desired_pods}, {time.time() - t0:.0f}s)")
    t0 = time.time()
    while time.time() - t0 < 90 and not (ADMIN.apps.status(auto).ready_pods == 3 and len(ADMIN.apps.pods(auto)) == 3):
        time.sleep(2)
    dep = CL[pick()].deploy(spec(2))
    t_dep = time.time()
    a2 = max(history_raw(auto))
    time.sleep(5)
    st = ADMIN.apps.status(auto)
    smp = [r for r in SAMPLERS[auto].window(t_dep + 0.5, time.time()) if "err" not in r]
    expect("B6", dep.action == "updated" and st.desired_pods == 2 and all(r["desired"] <= 2 for r in smp),
           f"a2 (bounds 1 to 2) = revision {a2}: action {dep.action}; the count is {st.desired_pods} and at most 2 in each of {len(smp)} samples after the call")
    gen_a2 = ADMIN.apps.status(auto).generation
    time.sleep(8)
    h_pre = history_raw(auto)
    # rollback to a1: bounds 1 to 4, count 2
    via = pick()
    t_call = time.time()
    CL[via].apps.rollback(auto, a1)
    t_ret = time.time()
    time.sleep(20)
    smp = [r for r in SAMPLERS[auto].window(t_ret, time.time()) if "err" not in r]
    counts = [r["desired"] for r in smp]
    expect("B6", counts and min(counts) >= 2 and max(counts) <= 4,
           f"rollback auto to a1={a1} through {via} (bounds 1 to 4): in {len(smp)} samples after the return the count is within 1 to 4 and at least 2 (kept): min {min(counts) if counts else None}, max {max(counts) if counts else None}")
    info(f"auto after rollback to a1: generation {gen_a2} -> {ADMIN.apps.status(auto).generation} (not judged, nothing to roll out); counts over 20s {sorted(set(counts))}")
    t0 = time.time()
    while time.time() - t0 < 120 and ADMIN.apps.status(auto).desired_pods != 3:
        time.sleep(2)
    st = ADMIN.apps.status(auto)
    got3 = st.desired_pods == 3
    info(f"auto: the autoscaler took the count to {st.desired_pods} after the rollback to a1 ({time.time() - t0:.0f}s of waiting)")
    if got3:
        t0 = time.time()
        while time.time() - t0 < 90 and not (ADMIN.apps.status(auto).ready_pods == 3 and len(ADMIN.apps.pods(auto)) == 3):
            time.sleep(2)
        via = pick()
        CL[via].apps.rollback(auto, a2)
        t_ret = time.time()
        time.sleep(25)
        smp = [r for r in SAMPLERS[auto].window(t_ret, time.time()) if "err" not in r]
        counts = [r["desired"] for r in smp]
        expect("B6", counts and min(counts) >= 1 and max(counts) <= 2 and counts[-1] == 2 and len(ADMIN.apps.pods(auto)) == 2,
               f"rollback auto to a2={a2} through {via} with the count at 3 (bounds 1 to 2): in {len(smp)} samples after the return the count is within 1 to 2, the last is 2, pods {len(ADMIN.apps.pods(auto))}: min {min(counts) if counts else None}, max {max(counts) if counts else None}")
    else:
        expect("B6", False, "rollback auto to a2 with the count at 3: NOT OBSERVED, the autoscaler did not take the count to 3 within 120s after the rollback to a1")
    h_end = history_raw(auto)
    expect("B7", all(h_end[i][1] == h_pre[i][1] for i in h_pre), f"B7 entries {sorted(h_pre)} of auto byte-identical at the end")


def main():
    global EV
    say(f"COR-204 check, seed {ARGS.seed}, tag {TAG}, parts {sorted(PARTS)}, uptime {open('/proc/loadavg').read().strip()}")
    info(f"leader {leader()}, controllers {CTRL}")
    st = ADMIN.status()
    expect("SETUP", st.quorum_available and len(st.voter_ids) == 3 and st.machine_count == 4, f"cluster: voters {st.voter_ids}, quorum {st.quorum_available}, machines {st.machine_count}, revision {st.revision}")
    EV = Events()
    time.sleep(1.5)
    apps = [f"{TAG}-pin", f"{TAG}-web", f"{TAG}-other", f"{TAG}-auto"]
    for a in apps:
        SAMPLERS[a] = Sampler(a)
        SAMPLERS[a].start()
    other = f"{TAG}-other"
    dep, secs = deploy_ready(mkapp(other, f"{REG}/live/busybox:stable", 2))
    expect("SETUP", dep.action == "created", f"other app {other}: scale 2, ready in {secs:.1f}s")
    time.sleep(5)
    imgs = []
    try:
        if "a" in PARTS:
            imgs.append(part_a([other]))
        if "b" in PARTS:
            imgs.append(part_b([other]))
        if "auto" in PARTS:
            part_auto()
        if {"a", "b"} <= PARTS:
            o_hist = history_raw(other)
            expect("B4", len(o_hist) == 1 and len(containers(other, running_only=True)) == 2, f"the other app still has 1 history entry and 2 containers at the end ({len(o_hist)}, {len(containers(other, running_only=True))})")
    finally:
        for s in SAMPLERS.values():
            s.end()
        EV.stop()
        with gzip.open(OUT / "samples.jsonl.gz", "wt") as f:
            for app, s in SAMPLERS.items():
                for r in s.rows:
                    f.write(json.dumps({"app": app, **r}) + "\n")
        with gzip.open(OUT / "docker-events.jsonl.gz", "wt") as f:
            for r in sorted(EV.rows, key=lambda r: r["t"]):
                f.write(json.dumps(r) + "\n")
        for i in imgs:
            i.drop()
        for c in CL.values():
            c.close()
    lines = [f"expectations judged: {sum(a + b for a, b in TAGS.values())}, failing: {len(FAILS)}"]
    for tag in sorted(TAGS):
        ok, bad = TAGS[tag]
        lines.append(f"  {tag}: {ok} ok, {bad} failing")
    lines += ["failing:"] + [f"  {f[:260]}" for f in FAILS]
    lines.append(f"uptime {open('/proc/loadavg').read().strip()}")
    text = "\n".join(lines)
    say("\n" + text)
    (OUT / "summary.txt").write_text(text + "\n")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
