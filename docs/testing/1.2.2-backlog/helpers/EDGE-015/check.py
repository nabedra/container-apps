#!/usr/bin/env python3
"""EDGE-015: empty collections equal omitted ones (admin API v3, 1.2.2).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py --mode multi  [--out DIR] [--control]   # parts A, J, B
    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py --mode single [--out DIR] [--control]   # part C

``multi``: the live fixture cluster of 3 controllers (m1, m2, m4) and a worker (m3). ``single``: a fresh cluster of one
machine (m1). Expectations: expectations.md (fixed before the first run). ``--control`` is the run against the mutant
daemon: part B is skipped (the mutant leaves the stored declarations equal, see expectations.md). The admin key is read in
memory from the live work directory and never printed. $NCA_SDK_SRC selects the SDK under test.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import copy
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--mode", choices=["multi", "single"], required=True)
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "EDGE-015"))
ap.add_argument("--control", action="store_true")
ap.add_argument("--tag", default="e15")
ap.add_argument("--seed", type=int, default=20261215)
ARGS = ap.parse_args()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
SEED = ARGS.seed
RNG = random.Random(SEED)
TAG = ARGS.tag

import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()

FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"] if ARGS.mode == "multi" else ["m1"]
CMD = ["httpd", "-f", "-p", "8080", "-h", "/tmp"]
LIFE = {"create", "start", "die", "kill", "stop", "destroy", "restart", "pause", "unpause", "oom"}
LISTS = ("routes", "connects_to")
MAPS = ("volumes", "labels", "env", "files", "requires")
ALL7 = LISTS + MAPS
FAILS: list[str] = []
NEXP = [0]
LOCK = threading.Lock()
RESULTS: dict = {"seed": SEED, "mode": ARGS.mode, "control": ARGS.control, "parts": {}}
KEY = live.api_key() if ARGS.mode == "multi" else None


def say(text: str) -> None:
    print(text.replace(KEY, "<key>") if KEY else text, flush=True)


def expect(cond: bool, what: str) -> bool:
    with LOCK:
        NEXP[0] += 1
        if not cond:
            FAILS.append(what)
    say(("ok   " if cond else "FAIL ") + what)
    return bool(cond)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def note(text: str) -> None:
    say(f"note {text}")


# ── documents ────────────────────────────────────────────────────────────────────────────────────────────

def omit_doc(app_id: str, scale: int) -> dict:
    """The app document that leaves every collection out."""
    return {"id": app_id, "image": FIX, "command": CMD, "reserved_cpu": 0.05, "reserved_memory": "16Mi",
            "stop_timeout": "1s", "scale": scale}


def empty_doc(app_id: str, scale: int, keys=ALL7) -> dict:
    """The same document with the collections ``keys`` given empty."""
    d = omit_doc(app_id, scale)
    for k in keys:
        d[k] = [] if k in LISTS else {}
    return d


def job_doc(job_id: str) -> dict:
    return {"id": job_id, "image": FIX, "command": ["true"], "reserved_cpu": 0.05, "reserved_memory": "16Mi", "stop_timeout": "1s"}


def res(kind: str, spec: dict) -> dict:
    return {"kind": kind, "spec": spec}


# ── controllers ──────────────────────────────────────────────────────────────────────────────────────────

class Ctl:
    """One controller through the SDK's transport: ``post`` sends exactly the JSON given."""

    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.tr = self.c._transport
        self.last = None
        original = self.tr.request

        def request(method, path, *a, **k):
            answer = original(method, path, *a, **k)
            if method == "POST" and path == "/v3/deploy":
                self.last = json.loads(json.dumps(answer))
            return answer

        self.tr.request = request

    def post(self, *resources, **env) -> dict:
        return self.tr.request("POST", "/v3/deploy", {"resources": list(resources), **env}, write="repeatable")

    def get(self, path: str, **q):
        return self.tr.request("GET", path, query=q or None)

    def items(self, path: str, **q):
        return self.tr.paginate(path, query=q or None)

    def status(self) -> dict:
        return self.get("/v3/cluster/status")

    def revision(self) -> int:
        return self.status()["revision"]

    def events(self) -> list:
        return self.items("/v3/events", cursor=0)

    def app(self, app_id: str) -> dict:
        return self.get(f"/v3/apps/{app_id}")

    def close(self):
        self.c.close()


def leader_machine(adm: Ctl) -> str:
    return "m" + str(int(adm.status()["leader_id"], 16))


def sdk_deployment(adm: Ctl, raw: dict):
    return nca._deployment.Deployment._from_wire(raw, adm.tr)


# ── runtime readings ─────────────────────────────────────────────────────────────────────────────────────

INSPECT = ("ids=$(docker ps -aq --no-trunc); if [ -n \"$ids\" ]; then docker inspect --format "
           "'{{.Id}}|{{.Name}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Status}}' $ids 2>/dev/null; fi; true")


def inventory(app_ids=None) -> dict:
    """Containers of the machines: (machine, id) -> (name, StartedAt, RestartCount, status); only those of ``app_ids`` if given."""
    def one(m):
        rows = {}
        for line in live.mx(m, "sh", "-c", INSPECT).splitlines():
            cid, name, started, rc, status = line.split("|")
            rows[(m, cid)] = (name, started, rc, status)
        return rows

    inv: dict = {}
    with concurrent.futures.ThreadPoolExecutor(len(MACHINES)) as pool:
        for rows in pool.map(one, MACHINES):
            inv.update(rows)
    if app_ids is not None:
        inv = {k: v for k, v in inv.items() if any(v[0].startswith(f"/nca-{a}-") for a in app_ids)}
    return inv


def docker_life(since: float) -> list[tuple[str, str, str]]:
    """Container lifecycle events of the inner Docker of every machine from ``since`` to now: (machine, action, name)."""
    until = time.time()

    def one(m):
        out = live.mx(m, "docker", "events", "--since", f"{since:.3f}", "--until", f"{until:.3f}", "--filter", "type=container",
                      "--format", "{{.Action}}|{{.Actor.Attributes.name}}", timeout=300)
        rows = []
        for line in out.splitlines():
            action, _, name = line.partition("|")
            if action in LIFE:
                rows.append((m, action, name))
        return rows

    rows: list = []
    with concurrent.futures.ThreadPoolExecutor(len(MACHINES)) as pool:
        for r in pool.map(one, MACHINES):
            rows.extend(r)
    return rows


REG_RE = re.compile(r'http\.request\.method=(\w+) http\.request\.remoteaddr="[^"]*" http\.request\.uri="(/v2/[^"]*/(?:manifests|blobs)/[^"]*)"')


def registry_count() -> int:
    r = subprocess.run(["docker", "logs", f"{live.PREFIX}-registry"], capture_output=True, text=True)
    return len(REG_RE.findall(r.stdout + r.stderr))


def settle(adm: Ctl, app_id: str, desired: int, seconds: int = 240, quiet: float = 6.0) -> bool:
    """Ready with ``desired`` pods, ``desired`` containers of the app, and no event for ``quiet`` seconds."""
    end = time.monotonic() + seconds
    last_n, since = -1, time.monotonic()
    while time.monotonic() < end:
        try:
            st = adm.get(f"/v3/apps/{app_id}/status")
            n = len(adm.events())
            ok = st["state"] == "ready" and st["ready_pods"] == desired and len(inventory([app_id])) == desired
        except Exception:
            ok, n = False, -1
        if n != last_n or not ok:
            last_n, since = n, time.monotonic()
        elif time.monotonic() - since >= quiet:
            return True
        time.sleep(2)
    return False


def strip(doc: dict) -> dict:
    """An app document without read metadata, without id and without the domains of its routes."""
    d = copy.deepcopy(doc)
    d.pop("id", None)
    d.pop("version", None)
    d["routes"] = [{**r, "domain": "<domain>"} for r in d.get("routes", [])]
    return d


def snap(adm: Ctl, app_id: str) -> dict:
    pods = adm.items(f"/v3/apps/{app_id}/pods")
    return {"cluster_rev": adm.revision(), "app": adm.app(app_id), "history": [h.get("id") if isinstance(h, dict) else h for h in adm.items(f"/v3/apps/{app_id}/history")],
            "pods": sorted((p.get("id"), p.get("generation")) for p in pods), "events": [e["id"] for e in adm.events()],
            "containers": inventory([app_id]), "registry": registry_count()}


def differs(a: dict, b: dict, keys) -> str:
    out = []
    for k in keys:
        if a[k] != b[k]:
            if k == "events":
                out.append(f"events: new {sorted(set(a[k]) - set(b[k]))[:8]}, gone {sorted(set(b[k]) - set(a[k]))[:8]}")
            elif k == "containers":
                for key in sorted(set(a[k]) | set(b[k])):
                    if a[k].get(key) != b[k].get(key):
                        out.append(f"container {key[0]} {key[1][:12]}: {b[k].get(key)} -> {a[k].get(key)}")
            else:
                out.append(f"{k}: {b[k]} -> {a[k]}")
    return "; ".join(out[:5])


# ── part A ───────────────────────────────────────────────────────────────────────────────────────────────

def noop_step(adm: Ctl, ctl: Ctl, app_id: str, doc: dict, want_rev: int, label: str, rows: list) -> None:
    """A deploy that must be a no-op: the answer, then the readings 6 s later against the readings before."""
    b = snap(adm, app_id)
    t0 = time.time()
    t_req = time.monotonic()
    ans = ctl.post(res("app", doc))
    t_ans = time.monotonic()
    time.sleep(6)
    a = snap(adm, app_id)
    life = docker_life(t0)
    mine = [x for x in life if x[2].startswith(f"nca-{app_id}-")]
    d = sdk_deployment(adm, ans)
    rows.append({"label": label, "via": ctl.m, "answer": ans, "ms": round((t_ans - t_req) * 1000, 1), "load": load(),
                 "docker_events_all": len(life), "docker_events_app": len(mine), "registry": [b["registry"], a["registry"]]})
    expect(ans.get("action") == "unchanged" and ans.get("changes") == [] and ans.get("revision") == want_rev,
           f"{label} via {ctl.m}: action {ans.get('action')}, {len(ans.get('changes', []))} changes, revision {ans.get('revision')} (first answer {want_rev}), {rows[-1]['ms']} ms")
    expect(b["cluster_rev"] == want_rev and a["cluster_rev"] == want_rev, f"{label}: cluster revision before {b['cluster_rev']}, after {a['cluster_rev']} (want {want_rev})")
    expect(d.action == ans.get("action") and d.revision == ans.get("revision") and d.changes == [], f"{label}: the SDK Deployment read from the answer: {d.action}, revision {d.revision}, {len(d.changes)} changes")
    bad = differs(a, b, ["app", "history", "pods", "events", "containers"])
    expect(not bad and len(a["history"]) == 1, f"{label}: apps.get (version {a['app'].get('version')}), history ({len(a['history'])}), pods ({len(a['pods'])}), {len(a['events'])} events and {len(a['containers'])} containers as before: {bad or 'equal'}")
    expect(not life and not mine, f"{label}: Docker lifecycle events on the {len(MACHINES)} machines in the window: {len(life)} (of the app {len(mine)})")
    expect(a["registry"] == b["registry"], f"{label}: registry manifest/blob requests {b['registry']} before, {a['registry']} after")


def part_a(adm: Ctl, ctls: dict) -> None:
    say(f"== part A: 3 controllers, leader read from cluster status; load {load()}; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    leader = leader_machine(adm)
    followers = [m for m in CTRL if m != leader]
    note(f"leader {leader}, followers {followers}")
    RESULTS["parts"]["A"] = {"leader": leader, "followers": followers, "a1": [], "a2": [], "a3": [], "a4": {}, "a5": {}}
    pairs = [(leader, followers[0]), (followers[0], followers[1]), (followers[1], leader)]
    # A1
    for n, (first, second) in enumerate(pairs, 1):
        app_id = f"{TAG}-a1-{n}"
        rows: list = []
        a1 = ctls[first].post(res("app", omit_doc(app_id, 2)))
        expect(a1.get("action") == "created", f"A1.{n}.1 {app_id} omitted document via {first}: action {a1.get('action')}, revision {a1.get('revision')}")
        expect(settle(adm, app_id, 2), f"A1.{n} {app_id}: 2 pods ready and quiet")
        noop_step(adm, ctls[second], app_id, empty_doc(app_id, 2), a1["revision"], f"A1.{n}.2 {app_id} all 7 collections empty", rows)
        RESULTS["parts"]["A"]["a1"].append({"app": app_id, "first": first, "second": second, "created": a1, "rows": rows})
    # A2
    for n, (first, second) in enumerate(pairs, 1):
        app_id = f"{TAG}-a2-{n}"
        rows = []
        e1 = ctls[first].post(res("app", empty_doc(app_id, 2)))
        expect(e1.get("action") == "created", f"A2.{n}.1 {app_id} all 7 empty first via {first}: action {e1.get('action')}, revision {e1.get('revision')}")
        expect(settle(adm, app_id, 2), f"A2.{n} {app_id}: 2 pods ready and quiet")
        noop_step(adm, ctls[second], app_id, omit_doc(app_id, 2), e1["revision"], f"A2.{n}.2 {app_id} omitted after empties", rows)
        noop_step(adm, ctls[first], app_id, empty_doc(app_id, 2), e1["revision"], f"A2.{n}.3 {app_id} empties again", rows)
        RESULTS["parts"]["A"]["a2"].append({"app": app_id, "first": first, "second": second, "created": e1, "rows": rows})
    # A3
    for k in ALL7:
        app_id = f"{TAG}-a3-{k.replace('_', '')}"
        m1, m2 = RNG.choice(CTRL), RNG.choice(CTRL)
        o = ctls[m1].post(res("app", omit_doc(app_id, 0)))
        before = [e["id"] for e in adm.events()]
        rev0 = adm.revision()
        s = ctls[m2].post(res("app", empty_doc(app_id, 0, (k,))))
        after = [e["id"] for e in adm.events()]
        hist = len(adm.items(f"/v3/apps/{app_id}/history"))
        RESULTS["parts"]["A"]["a3"].append({"field": k, "app": app_id, "via": [m1, m2], "created": o, "second": s})
        expect(o.get("action") == "created" and s.get("action") == "unchanged" and s.get("changes") == [] and s.get("revision") == o.get("revision") == rev0 == adm.revision() and hist == 1 and after == before,
               f"A3 {k}=empty after omitted (via {m1}, then {m2}): {o.get('action')} then {s.get('action')}, revision {o.get('revision')} then {s.get('revision')}, cluster {rev0} then {adm.revision()}, history {hist}, new events {len(after) - len(before)}")
    # A4
    d1, d2 = omit_doc(f"{TAG}-a4", 0), empty_doc(f"{TAG}-a4", 0)
    s1, s2 = nca.App.from_dict(d1), nca.App.from_dict(d2)
    expect(s1 == s2 and s1.to_dict() == s2.to_dict() and hash(s1) == hash(s2), "A4 App.from_dict(omitted) == App.from_dict(all 7 empty): equal, same to_dict(), same hash")
    kw = dict(image=FIX, command=CMD, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", scale=0)
    c1 = nca.App(f"{TAG}-a4", **kw)
    c2 = nca.App(f"{TAG}-a4", routes=[], volumes={}, labels={}, env={}, files={}, requires={}, connects_to=[], **kw)
    expect(c1 == c2 and c1.to_dict() == c2.to_dict(), "A4 App(...) equals App(..., routes=[], volumes={}, labels={}, env={}, files={}, requires={}, connects_to=[])")
    wire = s1.to_dict()
    present = {k: wire.get(k) for k in ALL7}
    note(f"A4 the SDK's to_dict of the omitted form carries every collection: {json.dumps(present)}")
    m1, m2 = RNG.choice(CTRL), RNG.choice(CTRL)
    r1 = ctls[m1].c.deploy(s1)
    r2 = ctls[m2].c.deploy(s2)
    RESULTS["parts"]["A"]["a4"] = {"via": [m1, m2], "first": r1.action, "second": r2.action, "revisions": [r1.revision, r2.revision], "to_dict_collections": present}
    expect(r1.action == "created" and r2.action == "unchanged" and r2.revision == r1.revision and r2.changes == [], f"A4 cluster.deploy(first) {r1.action} (revision {r1.revision}), cluster.deploy(second) {r2.action} (revision {r2.revision}), {len(r2.changes)} changes")
    # A5: observations
    obs = RESULTS["parts"]["A"]["a5"]

    def attempt(name, resources, **env):
        try:
            ans = ctls[RNG.choice(CTRL)].post(*resources, **env)
            obs[name] = {"accepted": True, "action": ans.get("action"), "revision": ans.get("revision"), "changes": len(ans.get("changes", []))}
        except nca.errors.ContainerAppsError as exc:
            obs[name] = {"accepted": False, "error": type(exc).__name__, "message": str(exc)[:240]}
        say(f"observe A5 {name}: {obs[name]}")

    attempt("app handlers [] (preview)", [res("app", {**omit_doc(f"{TAG}-a5h", 0), "handlers": []})], dry_run=True)
    attempt("app command [] (preview)", [res("app", {**omit_doc(f"{TAG}-a5c", 0), "command": []})], dry_run=True)
    j = f"{TAG}-a5j"
    jo = ctls["m1"].post(res("job", job_doc(j)))
    jv = {**job_doc(j), "env": {}, "labels": {}, "files": {}, "requires": {}, "connects_to": []}
    js = ctls["m2"].post(res("job", jv))
    obs["job collections"] = {"first": jo.get("action"), "second": js.get("action"), "revisions": [jo.get("revision"), js.get("revision")]}
    say(f"observe A5 job env/labels/files/requires/connects_to empty after omitted: {jo.get('action')} then {js.get('action')}, revision {jo.get('revision')} then {js.get('revision')}")
    expect(jo.get("action") == "created" and js.get("action") == "unchanged" and js.get("revision") == jo.get("revision"),
           "A5 (by analogy, not a sentence of the record) a manual job with 5 collections given empty after the job that leaves them out: unchanged, same revision")
    attempt("job on [] after job without on", [res("job", {**job_doc(j), "on": []})])


# ── part B ───────────────────────────────────────────────────────────────────────────────────────────────

def init_spec(app_id: str, retain: bool) -> dict:
    d = omit_doc(app_id, 2)
    d["routes"] = [f"{app_id}.edge015.test"]
    d["volumes"] = {"/data": {"name": "data", "type": "local", "size": "64Mi", "retain": retain}}
    d["labels"] = {"team": "a", "tier": "web"}
    return d


def stored_rows(apps: list[str]) -> dict:
    """app_decl rows of each controller's state.db, read with sqlite3 -readonly: machine -> app -> row."""
    quoted = ",".join(f"'{a}'" for a in apps)
    out = {}
    for m in CTRL:
        text = live.mx(m, "sqlite3", "-readonly", "-json", "/var/lib/nca/state.db",
                       f"select app, incarnation, declared, hex(normalized_hash) as hash, revision from app_decl where app in ({quoted}) order by app;")
        out[m] = {r["app"]: r for r in json.loads(text)}
    return out


def kept_removed_new(before: dict, after: dict) -> tuple[int, int, int]:
    b, a = set(before), set(after)
    return len(a & b), len(b - a), len(a - b)


def part_b(adm: Ctl, ctls: dict) -> None:
    say(f"== part B: two copies, two pairs; load {load()}")
    RESULTS["parts"]["B"] = {"pairs": []}
    for n, (retain, empty_first) in enumerate([(True, True), (False, False)], 1):
        x, y = f"{TAG}-b{n}x", f"{TAG}-b{n}y"
        via = {k: RNG.choice(CTRL) for k in ("x0", "y0", "x1", "y1")}
        for who, app_id in (("x0", x), ("y0", y)):
            ans = ctls[via[who]].post(res("app", init_spec(app_id, retain)))
            expect(ans.get("action") == "created", f"B{n} {app_id} created via {via[who]}: revision {ans.get('revision')}")
        okx, oky = settle(adm, x, 2), settle(adm, y, 2)
        expect(okx and oky, f"B{n} both copies ready with 2 pods and quiet")
        ax0, ay0 = adm.app(x), adm.app(y)
        expect(strip(ax0) == strip(ay0), f"B{n}.1 the copies are equal before (id, version, route domain left out)")
        dx0, dy0 = inventory([x]), inventory([y])
        pods0 = {x: sorted(p["generation"] for p in adm.items(f"/v3/apps/{x}/pods")), y: sorted(p["generation"] for p in adm.items(f"/v3/apps/{y}/pods"))}
        mark = max(e["id"] for e in adm.events())
        t0 = time.time()
        docs = {x: {**omit_doc(x, 2), "routes": [], "volumes": {}, "labels": {}}, y: omit_doc(y, 2)}
        order = [x, y] if empty_first else [y, x]
        answers, times = {}, {}
        for app_id in order:
            t_req = time.monotonic()
            answers[app_id] = ctls[via["x1" if app_id == x else "y1"]].post(res("app", docs[app_id]))
            times[app_id] = round((time.monotonic() - t_req) * 1000, 1)
            expect(settle(adm, app_id, 2), f"B{n} {app_id}: ready with 2 pods and quiet after its redeploy")
        life = docker_life(t0)
        ev = [e for e in adm.events() if e["id"] > mark]
        ax1, ay1 = adm.app(x), adm.app(y)
        dx1, dy1 = inventory([x]), inventory([y])
        tri = lambda ans: sorted((c["action"], c["kind"], c.get("requires_rollout")) for c in ans["changes"])  # noqa: E731
        expect(answers[x]["action"] == "updated" and answers[y]["action"] == "updated" and tri(answers[x]) == tri(answers[y]),
               f"B{n}.2 redeploy answers (x via {via['x1']} {answers[x]['action']}, revision {answers[x]['revision']}; y via {via['y1']} {answers[y]['action']}, revision {answers[y]['revision']}); change triples x {tri(answers[x])}, y {tri(answers[y])}")
        hx = adm.items(f"/v3/apps/{x}/history")
        hy = adm.items(f"/v3/apps/{y}/history")
        expect(strip(ax1) == strip(ay1) and ax1["routes"] == [] and ax1["volumes"] == {} and ax1["labels"] == {},
               f"B{n}.3 apps.get equal after: routes {ax1['routes']}, volumes {ax1['volumes']}, labels {ax1['labels']} on x; y: {ay1['routes']}, {ay1['volumes']}, {ay1['labels']}; versions x {ax1['version']}, y {ay1['version']}")
        expect(len(hx) == 2 and len(hy) == 2, f"B{n}.3 history lengths x {len(hx)}, y {len(hy)}")
        spec_of = lambda h: [strip(e.get("spec", e)) if isinstance(e, dict) else e for e in h]  # noqa: E731
        hist_equal = spec_of(hx) == spec_of(hy)
        expect(hist_equal, f"B{n}.3 history entries equal after id and domain are left out")
        kx, ky = kept_removed_new(dx0, dx1), kept_removed_new(dy0, dy1)
        gx, gy = sorted(p["generation"] for p in adm.items(f"/v3/apps/{x}/pods")), sorted(p["generation"] for p in adm.items(f"/v3/apps/{y}/pods"))
        expect(kx == ky and len(dx1) == len(dy1) == 2 and gx == gy, f"B{n}.4 containers (kept, removed, new): x {kx}, y {ky}; pods {len(dx1)} and {len(dy1)}; generations before {pods0[x]} and {pods0[y]}, after {gx} and {gy}")
        cnt = lambda app_id: dict(sorted(collections.Counter(a for (_, a, nm) in life if nm.startswith(f"nca-{app_id}-")).items()))  # noqa: E731
        expect(cnt(x) == cnt(y) and sum(cnt(x).values()) > 0, f"B{n}.5 Docker lifecycle events by action: x {cnt(x)}, y {cnt(y)}")
        vol = lambda app_id: sorted((v["name"], v["slot"], v["state"], v["backing"]) for v in adm.items("/v3/volumes", app_id=app_id))  # noqa: E731
        vx, vy = vol(x), vol(y)
        expect(vx == vy, f"B{n}.6 volumes (name, slot, state, backing): x {vx}, y {vy}")
        types = lambda app_id: dict(sorted(collections.Counter(e["type"] for e in ev if e.get("app_id") == app_id).items()))  # noqa: E731
        upd = lambda app_id: sorted((e["data"].get("requires_rollout"), e["data"].get("generation")) for e in ev if e.get("app_id") == app_id and e["type"] == "app.updated")  # noqa: E731
        expect(types(x) == types(y) and upd(x) == upd(y) and types(x).get("app.updated") == 1, f"B{n}.7 events committed since the redeploys: x {types(x)}, y {types(y)}; app.updated (requires_rollout, generation) x {upd(x)}, y {upd(y)}")
        st = stored_rows([x, y])
        same_ctl = all(st[m] == st["m1"] for m in CTRL)
        dec = lambda m, a: json.loads(st[m][a]["declared"])  # noqa: E731
        norm = lambda d, a: {**d, "id": "<id>"}  # noqa: E731
        same_copy = all(norm(dec(m, x), x) == norm(dec(m, y), y) for m in CTRL)
        expect(same_ctl and same_copy and all(set(st[m]) == {x, y} for m in CTRL),
               f"B{n}.8 stored app_decl of the 3 controllers: rows identical across controllers (declared, hash, revision) {same_ctl}; copies equal after id {same_copy}")
        RESULTS["parts"]["B"]["pairs"].append({
            "pair": n, "retain": retain, "empty_first": empty_first, "via": via, "answers": answers, "ms": times,
            "kept_removed_new": {"x": kx, "y": ky}, "docker_events": {"x": cnt(x), "y": cnt(y)}, "volumes": {"x": vx, "y": vy},
            "events": {"x": types(x), "y": types(y)}, "stored": {m: {a: {**st[m][a], "declared": json.loads(st[m][a]["declared"])} for a in st[m]} for m in CTRL},
            "app_get": {"x": ax1, "y": ay1}, "load": load()})


# ── part C ───────────────────────────────────────────────────────────────────────────────────────────────

def cli(*args, input_text=None, timeout=240):
    r = subprocess.run(["docker", "exec", "-i", live.container("m1"), "nca", *args], input=input_text, capture_output=True, text=True, timeout=timeout)
    return r.returncode, r.stdout, r.stderr


def put_file(name: str, doc: dict) -> str:
    path = f"/root/{name}.json"
    live.mx("m1", "sh", "-c", f"cat > {path}", input=json.dumps({"resources": [res("app", doc)]}, indent=1))
    return path


def deploy_file(name: str, doc: dict, text: bool = False):
    path = put_file(name, doc)
    args = ["deploy", "-f", path] if text else ["--json", "deploy", "-f", path]
    t = time.monotonic()
    rc, out, err = cli(*args)
    ms = round((time.monotonic() - t) * 1000, 1)
    ans = None
    if not text:
        try:
            ans = json.loads(out)
        except ValueError:
            ans = None
    return rc, out, err, ans, ms


def cstatus() -> dict:
    return json.loads(cli("--json", "cluster", "status")[1])


def wait_ready_cli(app_id: str, desired: int, seconds: int = 180) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        rc, out, _ = cli("--json", "app", "status", app_id)
        if rc == 0:
            try:
                st = json.loads(out)
                if st["state"] == "ready" and st["ready_pods"] == desired and len(inventory([app_id])) == desired:
                    time.sleep(5)
                    return True
            except ValueError:
                pass
        time.sleep(2)
    return False


def part_c() -> None:
    say(f"== part C: 1 VM, fresh cluster; load {load()}; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    RESULTS["parts"]["C"] = {"steps": []}
    st0 = cstatus()
    machines = json.loads(cli("--json", "machines")[1])["items"]
    expect(len(machines) == 1 and len(st0["voter_ids"]) == 1 and st0["revision"] == 0 and st0["app_count"] == 0,
           f"C0 fresh cluster of one machine: {len(machines)} machine, {len(st0['voter_ids'])} voter, revision {st0['revision']}, {st0['app_count']} apps")

    def second_step(label, app_id, first_doc, second_doc, text_mode=False):
        rc1, out1, err1, a1, ms1 = deploy_file(f"{app_id}-1", first_doc)
        created_ok = rc1 == 0 and a1 is not None and a1.get("action") == "created"
        expect(created_ok, f"{label}.1 first deploy of {app_id} ({'with' if label.startswith('C1') else 'without'} the member): exit {rc1}, action {a1 and a1.get('action')}, revision {a1 and a1.get('revision')}, {ms1} ms; stderr {err1.strip()[:100]!r}")
        expect(wait_ready_cli(app_id, 1), f"{label} {app_id}: pod ready and quiet")
        rev0 = cstatus()["revision"]
        inv0 = inventory([app_id])
        t0 = time.time()
        rc2, out2, err2, a2, ms2 = deploy_file(f"{app_id}-2", second_doc, text=text_mode)
        time.sleep(6)
        life = docker_life(t0)
        inv1 = inventory([app_id])
        rev1 = cstatus()["revision"]
        if text_mode:
            ok2 = rc2 == 0 and "unchanged" in out2
            detail = f"exit {rc2}, stdout {out2.strip()[:120]!r}"
        else:
            ok2 = rc2 == 0 and a2 is not None and a2.get("action") == "unchanged" and a2.get("changes") == [] and a1 is not None and a2.get("revision") == a1.get("revision")
            detail = f"exit {rc2}, action {a2 and a2.get('action')}, {len(a2.get('changes', [])) if a2 else '?'} changes, revision {a2 and a2.get('revision')} (first {a1 and a1.get('revision')})"
        expect(ok2, f"{label}.2 second deploy of {app_id}: {detail}, {ms2} ms; stderr {err2.strip()[:100]!r}")
        expect(rev0 == rev1 and inv0 == inv1 and not life, f"{label}.3 {app_id}: cluster revision {rev0} then {rev1}; the pod's container {[k[1][:12] for k in inv0]} then {[k[1][:12] for k in inv1]} (start times equal: {inv0 == inv1}); Docker lifecycle events {len(life)}")
        RESULTS["parts"]["C"]["steps"].append({"label": label, "app": app_id, "first": a1, "second": a2 if not text_mode else out2.strip(), "exit": [rc1, rc2], "ms": [ms1, ms2], "life": len(life), "revisions": [rev0, rev1], "load": load()})

    a, b, c_, d = f"{TAG}-c1", f"{TAG}-c2", f"{TAG}-c3", f"{TAG}-c4"
    second_step("C1", a, {**omit_doc(a, 1), "routes": []}, omit_doc(a, 1))
    second_step("C3", b, omit_doc(b, 1), {**omit_doc(b, 1), "routes": []})
    second_step("C4", c_, {**omit_doc(c_, 1), "routes": []}, omit_doc(c_, 1), text_mode=True)
    second_step("C5", d, omit_doc(d, 1), empty_doc(d, 1))


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────

def main() -> int:
    t_start = time.time()
    say(f"mode {ARGS.mode}{' (control)' if ARGS.control else ''}; seed {SEED}; python {sys.version.split()[0]}; load {load()}")
    say(subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    if ARGS.mode == "multi":
        ctls = {m: Ctl(m) for m in CTRL}
        adm = ctls["m1"]
        part_a(adm, ctls)
        if not ARGS.control:
            part_b(adm, ctls)
    else:
        part_c()
    say(f"== summary: {NEXP[0]} expectations, {len(FAILS)} failed; {round(time.time() - t_start)} s; load {load()}")
    say(subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    for f in FAILS:
        say(f"failed: {f}")
    RESULTS["expectations"] = NEXP[0]
    RESULTS["failed"] = FAILS
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=1, sort_keys=True, default=str))
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
