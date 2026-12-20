#!/usr/bin/env python3
"""IDM-201: an identical effective deploy creates no revision and no rollout (SDK 1.2.2, admin API v3), live cluster of
3 controllers (m1, m2, m4) and a worker (m3), the Docker fixture of ``~/nca123/bin/live``.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag i2] [--parts 1,2,3,4,5,6] [--control]

Expectations: expectations.md (written before the first run). $NCA_SDK_SRC selects the SDK under test. The admin key is read
in memory from the live work directory and never printed. ``--control``: the run against the mutant daemon, part 1 shortened
(1a stops after 40 calls, 1b is one round, 1c is skipped): see "Negative control" of expectations.md.
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures
import copy
import datetime
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "IDM-201"))
ap.add_argument("--tag", default="i2")
ap.add_argument("--parts", default="1,2,3,4,5,6")
ap.add_argument("--control", action="store_true")
ARGS = ap.parse_args()
PARTS = set(ARGS.parts.split(","))
TAG = ARGS.tag
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Job = nca.App, nca.Job

FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
CMD = ["httpd", "-f", "-p", "8080", "-h", "/tmp"]
FAILS: list[str] = []
NEXP = [0]
LOCK = threading.Lock()
CALLS: list[dict] = []
SEEDS: list[dict] = []
LIFE = {"create", "start", "die", "kill", "stop", "destroy", "restart", "pause", "unpause", "oom"}
KEY = live.api_key()


def say(text: str) -> None:
    print(text.replace(KEY, "<key>"), flush=True)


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


# ── clients ──────────────────────────────────────────────────────────────────────────────────────────────

class Cl:
    """One ``Cluster`` on one controller; keeps the raw answer of its last ``POST /v3/deploy``."""

    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.last = None
        tr = self.c._transport
        original = tr.request

        def request(method, path, *a, **k):
            answer = original(method, path, *a, **k)
            if method == "POST" and path == "/v3/deploy":
                self.last = json.loads(json.dumps(answer))
            return answer

        tr.request = request

    def deploy(self, *resources, **kw):
        self.last = None
        t0 = time.monotonic()
        d = self.c.deploy(*resources, **kw)
        t1 = time.monotonic()
        return d, self.last, t0, t1

    def close(self):
        self.c.close()


def fresh_clients() -> dict:
    return {m: Cl(m) for m in CTRL}


# ── readings ─────────────────────────────────────────────────────────────────────────────────────────────

INSPECT = ("ids=$(docker ps -aq --no-trunc); if [ -n \"$ids\" ]; then docker inspect --format "
           "'{{.Id}}|{{.Name}}|{{.State.StartedAt}}|{{.RestartCount}}|{{.State.Status}}' $ids 2>/dev/null; fi; true")


def inventory() -> dict:
    """Every container of the four machines: (machine, id) -> (name, StartedAt, RestartCount, status)."""
    def one(m):
        out = live.mx(m, "sh", "-c", INSPECT)
        rows = {}
        for line in out.splitlines():
            cid, name, started, rc, status = line.split("|")
            rows[(m, cid)] = (name, started, rc, status)
        return rows

    inv: dict = {}
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for rows in pool.map(one, MACHINES):
            inv.update(rows)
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
    with concurrent.futures.ThreadPoolExecutor(4) as pool:
        for r in pool.map(one, MACHINES):
            rows.extend(r)
    return rows


REG_RE = re.compile(r'http\.request\.method=(\w+) http\.request\.remoteaddr="[^"]*" http\.request\.uri="(/v2/[^"]*/(?:manifests|blobs)/[^"]*)"')


def registry_requests() -> list[tuple[str, str]]:
    r = subprocess.run(["docker", "logs", f"{live.PREFIX}-registry"], capture_output=True, text=True)
    return REG_RE.findall(r.stdout + r.stderr)


def all_events(c) -> list[dict]:
    return c._transport.paginate("/v3/events", query=[("cursor", 0)])


def snapshot(c, app_ids, job_ids, with_runtime: bool = True) -> dict:
    s: dict = {"cluster_rev": c.status().revision, "apps": {}, "jobs": {}}
    for i in app_ids:
        st = c.apps.status(i)
        pods = c.apps.pods(i)
        s["apps"][i] = {"rev": st.revision, "generation": st.generation, "history": [h.id for h in c.apps.history(i)],
                        "pods": sorted((p.id, p.generation, p.machine_id) for p in pods), "version": c.apps.get(i).version}
    for j in job_ids:
        job = c.jobs.get(j)
        s["jobs"][j] = {"version": job.version, "incarnation": job.incarnation, "runs": len(c.jobs.runs.list(job_id=j))}
    s["events"] = [e["id"] for e in all_events(c)]
    if with_runtime:
        s["containers"] = inventory()
        s["registry"] = len(registry_requests())
    return s


def differs(a: dict, b: dict, keys=None) -> str:
    """The parts in which snapshot ``a`` differs from ``b`` (empty string when equal), only ``keys`` if given."""
    out = []
    for k in (keys or a):
        if k not in a or k not in b:
            continue
        if k == "apps" or k == "jobs":
            for i in sorted(set(a[k]) | set(b[k])):
                if a[k].get(i) != b[k].get(i):
                    out.append(f"{k}[{i}]: {b[k].get(i)} -> {a[k].get(i)}")
        elif k == "events":
            new, gone = sorted(set(a[k]) - set(b[k])), sorted(set(b[k]) - set(a[k]))
            if new or gone:
                out.append(f"events: new {new[:10]}, gone {gone[:10]}")
        elif k == "containers":
            for key in sorted(set(a[k]) | set(b[k])):
                if a[k].get(key) != b[k].get(key):
                    out.append(f"container {key[0]} {key[1][:12]}: {b[k].get(key)} -> {a[k].get(key)}")
        elif a[k] != b[k]:
            out.append(f"{k}: {b[k]} -> {a[k]}")
    return "; ".join(out[:6]) + (f" (+{len(out) - 6} more)" if len(out) > 6 else "")


def settle_ready(c, app_ids, seconds: int = 240) -> bool:
    end = time.monotonic() + seconds
    pending = list(app_ids)
    while pending and time.monotonic() < end:
        pending = [i for i in pending if not (lambda st: st.state == "ready" and st.ready_pods == st.desired_pods)(c.apps.status(i))]
        if pending:
            time.sleep(2)
    return not pending


def wait_gone(c, app_ids, seconds: int = 120) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        left = 0
        for i in app_ids:
            try:
                left += len(c.apps.pods(i))
            except nca.errors.NotFoundError:
                pass
        if left == 0:
            return True
        time.sleep(2)
    return False


def remove_apps(c, ids) -> None:
    for i in ids:
        try:
            c.apps.remove(i)
        except nca.errors.NotFoundError:
            pass
    wait_gone(c, ids)


def app_containers(inv: dict, app_id: str) -> dict:
    return {k: v for k, v in inv.items() if v[0].startswith(f"/nca-{app_id}-")}


def when(started: str) -> float:
    """Docker's StartedAt (ISO, nanoseconds) as a Unix time."""
    text = started.rstrip("Z")
    head, _, frac = text.partition(".")
    dt = datetime.datetime.fromisoformat(head + "." + (frac + "000000")[:6] + "+00:00")
    return dt.timestamp()


def app_decl(app_id: str, scale: int = 1, **over):
    kw = dict(image=FIX, command=CMD, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", scale=scale)
    kw.update(over)
    return App(app_id, **kw)


def judge_call(d, raw, want_rev) -> list[str]:
    bad = []
    if d.action != "unchanged":
        bad.append(f"action {d.action}")
    if d.changes:
        bad.append(f"{len(d.changes)} changes")
    if d.revision != want_rev:
        bad.append(f"revision {d.revision} (want {want_rev})")
    if raw is None:
        bad.append("no raw answer")
    else:
        if raw.get("action") != "unchanged":
            bad.append(f"raw action {raw.get('action')}")
        if raw.get("changes") != []:
            bad.append("raw changes not empty")
        if raw.get("revision") != want_rev:
            bad.append(f"raw revision {raw.get('revision')} (want {want_rev})")
        for f in ("id", "kind", "resource_id", "app_id", "revision", "action"):
            if getattr(d, f) != raw.get(f):
                bad.append(f"field {f}: object {getattr(d, f)!r} raw {raw.get(f)!r}")
    return bad


def run_calls(block: str, plan, clients: dict, decls: dict, want_rev: int) -> dict:
    """The calls of ``plan`` (kind, key, controller), in order. ``decls[(kind, key)]()`` builds a fresh declaration."""
    bad: list[str] = []
    n = {"app": 0, "job": 0}
    ok = {"app": 0, "job": 0}
    for seq, (kind, key, m) in enumerate(plan):
        d, raw, t0, t1 = clients[m].deploy(decls[(kind, key)]())
        problems = judge_call(d, raw, want_rev)
        n[kind] += 1
        ok[kind] += not problems
        CALLS.append({"block": block, "seq": seq, "kind": kind, "id": decls[(kind, key)]().id, "via": m, "action": d.action,
                      "changes": len(d.changes), "revision": d.revision, "raw_revision": (raw or {}).get("revision"),
                      "raw_action": (raw or {}).get("action"), "ms": round((t1 - t0) * 1000, 1)})
        if problems:
            bad.append(f"{kind} {key} via {m}: {', '.join(problems)}")
    return {"n": n, "ok": ok, "bad": bad}


# ── part 1 ───────────────────────────────────────────────────────────────────────────────────────────────

def part1(admin_cl: Cl) -> None:
    c = admin_cl.c
    say(f"== part 1: 20 apps, 4 jobs, a mover app; load {load()}")
    ids = [f"{TAG}-a{n:02d}" for n in range(1, 21)]
    jids = [f"{TAG}-j{k}" for k in range(1, 5)]
    mover = f"{TAG}-mv"

    def decl_app(n):
        return lambda: app_decl(ids[n - 1], connects_to=[ids[n - 17]] if n >= 17 else None)

    def decl_job(k):
        return lambda: Job(jids[k - 1], image=FIX, command=["true"], reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s",
                           schedule="0 3 * * *" if k >= 3 else None, connects_to=[ids[0]] if k in (2, 4) else None)

    decls = {("app", n): decl_app(n) for n in range(1, 21)}
    decls.update({("job", k): decl_job(k) for k in range(1, 5)})
    created = {}
    for n in range(1, 21):
        d = admin_cl.deploy(decls[("app", n)]())[0]
        created[ids[n - 1]] = d.revision
        if d.action != "created":
            expect(False, f"setup: app {n} action {d.action}")
    for k in range(1, 5):
        d = admin_cl.deploy(decls[("job", k)]())[0]
        if d.action != "created":
            expect(False, f"setup: job {k} action {d.action}")
    d = admin_cl.deploy(app_decl(mover, scale=0, env={"V": "0"}))[0]
    expect(settle_ready(c, ids), "1 setup: the 20 apps ready within 4 minutes")
    time.sleep(20)
    base_rev = c.status().revision
    st = c.status()
    leader = f"m{int(st.leader_id, 16)}"
    say(f"setup done: cluster revision {base_rev}, leader {leader}, load {load()}")

    def plan(seed):
        rng = random.Random(seed)
        items = [("app", n, m) for n in range(1, 21) for m in CTRL for _ in range(5)]
        items += [("job", k, m) for k in range(1, 5) for m in CTRL for _ in range(5)]
        rng.shuffle(items)
        return items

    clients = fresh_clients()
    # ── 1a
    limit = 40 if ARGS.control else None
    B0 = snapshot(c, ids, jids)
    t_w = time.time()
    reg0 = len(registry_requests())
    items = plan(1)[:limit]
    say(f"1a: base revision {base_rev}, {len(items)} calls (seed 1), load {load()}")
    res = run_calls("1a", items, clients, decls, base_rev)
    life = [r for r in docker_life(t_w)]
    A = snapshot(c, ids, jids)
    n_total = sum(res["n"].values())
    expect(not res["bad"], f"1a {sum(res['ok'].values())} of {n_total} calls unchanged with revision {base_rev} "
           f"({res['ok']['app']} of {res['n']['app']} app calls, {res['ok']['job']} of {res['n']['job']} job calls){'; first failures: ' + str(res['bad'][:4]) if res['bad'] else ''}")
    expect(A["cluster_rev"] == base_rev, f"1a cluster revision after the calls {A['cluster_rev']} (before {base_rev})")
    expect(not differs(A, B0, ["apps", "jobs"]), f"1a histories, generations, pods, versions, job versions and runs equal to the base: {differs(A, B0, ['apps', 'jobs']) or 'equal'}")
    expect(A["events"] == B0["events"], f"1a event list (all pages) equal: {len(B0['events'])} events before, {len(A['events'])} after {differs(A, B0, ['events'])}")
    expect(not differs(A, B0, ["containers"]), f"1a containers (id, start time, restart count, status) of {len(B0['containers'])} on 4 machines equal: {differs(A, B0, ['containers']) or 'equal'}")
    expect(not life, f"1a container lifecycle events in Docker in the window: {len(life)} {collections.Counter((a, n) for _, a, n in life).most_common(4) if life else ''}")
    expect(A["registry"] == B0["registry"] == reg0, f"1a registry manifest/blob requests: {B0['registry']} before, {A['registry']} after")
    save_gz("snap-1a-base.json.gz", B0)
    save_gz("snap-1a-after.json.gz", A)
    # ── 1b
    rounds = 1 if ARGS.control else 5
    all_ok = 0
    all_n = 0
    for rnd in range(1, rounds + 1):
        rng = random.Random(100 + rnd)
        via = rng.choice(CTRL)
        d, raw, _, _ = clients[via].deploy(app_decl(mover, scale=0, env={"V": str(rnd)}))
        expect(d.action == "updated" and d.revision == base_rev + rnd, f"1b round {rnd}: mover app {d.action}, revision {d.revision} (expected {base_rev + rnd}) via {via}")
        cur = c.status().revision
        B1 = snapshot(c, ids, jids)
        t_w = time.time()
        items = [("app", n, m) for n in range(1, 21) for m in CTRL]
        random.Random(200 + rnd).shuffle(items)
        res = run_calls(f"1b{rnd}", items, clients, decls, cur)
        life = docker_life(t_w)
        A = snapshot(c, ids, jids)
        higher = all(d_["revision"] > created[d_["id"]] for d_ in CALLS if d_["block"] == f"1b{rnd}")
        all_ok += sum(res["ok"].values())
        all_n += sum(res["n"].values())
        expect(not res["bad"] and higher, f"1b round {rnd}: {sum(res['ok'].values())} of {sum(res['n'].values())} calls unchanged with the current revision {cur} (above the creation revisions: {higher}){'; ' + str(res['bad'][:3]) if res['bad'] else ''}")
        expect(not differs(A, B1) and not life and A["registry"] == B1["registry"],
               f"1b round {rnd}: snapshot after equals the one after the mover's deploy (revision {cur}, {len(B1['events'])} events, {len(B1['containers'])} containers), {len(life)} Docker lifecycle events, registry {A['registry']} vs {B1['registry']}: {differs(A, B1) or 'equal'}")
        expect(not differs(A, B0, ["apps", "jobs", "containers"]), f"1b round {rnd}: histories, generations, pods and containers still equal to the base of 1a: {differs(A, B0, ['apps', 'jobs', 'containers']) or 'equal'}")
        base_rev_after = cur
    say(f"1b: {all_ok} of {all_n} calls unchanged in {rounds} rounds")
    if ARGS.control:
        return
    # ── 1c
    st = c.status()
    leader = f"m{int(st.leader_id, 16)}"
    say(f"1c: restart the daemon of the leader {leader}; load {load()}")
    for cl in clients.values():
        cl.close()
    live.mx(leader, "systemctl", "restart", "nca")
    end = time.monotonic() + 180
    up = False
    while time.monotonic() < end and not up:
        time.sleep(3)
        try:
            sts = [nca.Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=KEY).status() for m in CTRL]
            up = all(s.quorum_available and s.leader_id for s in sts) and len({s.leader_id for s in sts}) == 1
        except Exception:  # noqa: BLE001
            up = False
    expect(up, f"1c after the restart of {leader} all 3 controllers name one leader {sts[0].leader_id if up else None} with a quorum")
    new_leader = f"m{int(sts[0].leader_id, 16)}" if up else "?"
    time.sleep(30)
    clients = fresh_clients()
    c = clients["m1"].c
    B2 = snapshot(c, ids, jids)
    t_w = time.time()
    cur = c.status().revision
    items = plan(3)
    res = run_calls("1c", items, clients, decls, cur)
    life = docker_life(t_w)
    A = snapshot(c, ids, jids)
    expect(not res["bad"], f"1c {sum(res['ok'].values())} of {sum(res['n'].values())} calls unchanged with revision {cur} after the restart of the leader {leader} (leader now {new_leader}){'; ' + str(res['bad'][:3]) if res['bad'] else ''}")
    expect(not differs(A, B2) and not life and A["registry"] == B2["registry"],
           f"1c snapshot after the calls equals the one before them; {len(life)} Docker lifecycle events: {differs(A, B2) or 'equal'}")
    expect(not differs(A, B0, ["apps", "jobs", "containers"]), f"1c histories, generations, pods and containers equal to the base of 1a: {differs(A, B0, ['apps', 'jobs', 'containers']) or 'equal'}")
    for cl in clients.values():
        cl.close()


def jsonable(o):
    if isinstance(o, dict):
        return {(":".join(k) if isinstance(k, tuple) else str(k)): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(x) for x in o]
    return o


def save_gz(name: str, obj) -> None:
    import gzip
    with gzip.open(OUT / name, "wt") as f:
        json.dump(jsonable(obj), f, sort_keys=True)


# ── parts 2 and 3: eight clients, one new resource ──────────────────────────────────────────────────────

def race(seed: int, make):
    rng = random.Random(seed)
    assign = (CTRL * 3)[:8]
    rng.shuffle(assign)
    jitter = [rng.uniform(0, 0.004) for _ in range(8)]
    clients = [Cl(assign[i]) for i in range(8)]
    for cl in clients:
        cl.c.status()
    barrier = threading.Barrier(8)
    res: list = [None] * 8

    def work(i):
        try:
            decls = make()
            barrier.wait(timeout=60)
            time.sleep(jitter[i])
            res[i] = ("ok",) + clients[i].deploy(*decls)
        except Exception as exc:  # noqa: BLE001
            res[i] = ("err", exc, None, 0.0, 0.0)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    return assign, jitter, res, clients


def part_race(kind: str, admin_cl: Cl) -> None:
    """kind '2': a new app, '3': a batch of 5 new apps. 20 seeds."""
    c = admin_cl.c
    say(f"== part {kind}: 20 seeds, 8 clients; load {load()}")
    all_ids: list[str] = []
    n_ok = 0
    for seed in range(1, 21):
        ids = [f"{TAG}-r{seed:02d}"] if kind == "2" else [f"{TAG}-b{seed:02d}{x}" for x in "abcde"]
        all_ids += ids
        rev0 = c.status().revision
        cursor = max([e["id"] for e in all_events(c)], default=0)
        t_w = time.time()
        assign, jitter, res, clients = race(seed, lambda: tuple(app_decl(i, scale=1) for i in ids))
        try:
            errs = [(i, type(r[1]).__name__, str(r[1])[:120]) for i, r in enumerate(res) if r is None or r[0] == "err"]
            oks = [r for r in res if r is not None and r[0] == "ok"]
            deps = [r[1] for r in oks]
            raws = [r[2] for r in oks]
            actions = collections.Counter(d.action for d in deps)
            starts = [r[3] for r in oks]
            ends = [r[4] for r in oks]
            overlap = bool(oks) and max(starts) < min(ends)
            t_zero = min(starts) if starts else 0.0
            revs = sorted({d.revision for d in deps})
            raw_revs = sorted({(rw or {}).get("revision") for rw in raws})
            unchanged_empty = all(d.changes == [] and (rw or {}).get("changes") == [] for d, rw in zip(deps, raws) if d.action == "unchanged")
            raw_actions = collections.Counter((rw or {}).get("action") for rw in raws)
            kinds = collections.Counter(d.kind for d in deps)
            created = next((d for d in deps if d.action == "created"), None)
            ready = False
            if created is not None:
                try:
                    created.wait_ready(timeout="3m")
                    ready = True
                except Exception as exc:  # noqa: BLE001
                    say(f"note seed {seed}: wait_ready raised {type(exc).__name__}")
            time.sleep(4)
            after = c.status().revision
            evs = [e for e in all_events(c) if e["id"] > cursor]
            mine = [e for e in evs if e.get("app_id") in ids]
            count = lambda t: sum(1 for e in mine if e["type"] == t)  # noqa: E731
            readers = {m: Cl(m) for m in CTRL}
            hist = {m: {i: [h.id for h in cl.c.apps.history(i)] for i in ids} for m, cl in readers.items()}
            gens = {m: {i: cl.c.apps.status(i).generation for i in ids} for m, cl in readers.items()}
            for cl in readers.values():
                cl.close()
            pods = {i: c.apps.pods(i) for i in ids}
            dep_gens = sorted({a.generation for d in deps for a in d.status().apps})
            life = [r for r in docker_life(t_w) if any(r[2].startswith(f"nca-{i}-") for i in ids)]
            lc = collections.Counter(a for _, a, _ in life)
            stoplike = sum(v for k, v in lc.items() if k not in ("create", "start"))
            row = {"part": kind, "seed": seed, "ids": ids, "assign": assign, "jitter_ms": [round(j * 1000, 2) for j in jitter],
                   "start_offset_ms": [round((s - t_zero) * 1000, 2) for s in starts], "end_offset_ms": [round((e - t_zero) * 1000, 2) for e in ends],
                   "overlap": overlap, "actions": dict(actions), "raw_actions": dict(raw_actions), "kinds": dict(kinds), "revs": revs, "raw_revs": raw_revs,
                   "rev_before": rev0, "rev_after": after, "errors": errs, "events": {t: count(t) for t in ("app.created", "app.updated", "pod.scheduled")},
                   "history": hist, "generation": gens, "deployment_generations": dep_gens, "docker": dict(lc)}
            SEEDS.append(row)
            n = len(ids)
            good = (actions == {"created": 1, "unchanged": 7} and raw_actions == actions and not errs and revs == [rev0 + 1] and raw_revs == revs
                    and after == rev0 + 1 and unchanged_empty and overlap and ready
                    and all(len(h) == 1 and h == [rev0 + 1] for per in hist.values() for h in per.values())
                    and all(set(g.values()) == {1} for g in gens.values()) and dep_gens == [1]
                    and all(len(pods[i]) == 1 and pods[i][0].generation == 1 for i in ids)
                    and count("app.created") == n and count("app.updated") == 0 and count("pod.scheduled") == n
                    and lc.get("create", 0) == n and lc.get("start", 0) == n and stoplike == 0
                    and (kind == "2" or set(kinds) == {"batch"}))
            n_ok += good
            expect(good, f"{kind} seed {seed}: actions {dict(actions)}, errors {len(errs)}, revisions {revs} (before {rev0}, after {after}), "
                         f"overlap {overlap} (start offsets {row['start_offset_ms']} ms, ends {row['end_offset_ms']} ms), history {sorted({tuple(h) for per in hist.values() for h in per.values()})}, "
                         f"generations {sorted({v for g in gens.values() for v in g.values()})}, deployment generations {dep_gens}, pods {[len(pods[i]) for i in ids]}, "
                         f"events created {count('app.created')} updated {count('app.updated')} scheduled {count('pod.scheduled')}, docker {dict(lc)}, ready {ready}, controllers {dict(collections.Counter(assign))}")
        finally:
            for cl in clients:
                cl.close()
            try:
                remove_apps(c, ids)
            except Exception as exc:  # noqa: BLE001
                say(f"note cleanup of {ids}: {type(exc).__name__}: {str(exc)[:120]}")
    end = time.monotonic() + 120
    while True:
        inv = inventory()
        left = [v[0] for i in all_ids for v in app_containers(inv, i).values()]
        if not left or time.monotonic() > end:
            break
        time.sleep(3)
    expect(not left, f"{kind} all containers of the parts' apps removed at the end (polled up to 120 s): {len(left)} left {left[:5]}")
    say(f"{kind}: {n_ok} of 20 seeds as expected; load {load()}")


# ── part 4: a killed or removed pod, then an identical deploy ───────────────────────────────────────────

def part4(admin_cl: Cl) -> None:
    c = admin_cl.c
    app_id = f"{TAG}-k"
    say(f"== part 4: killed pod; load {load()}")
    decl = lambda: app_decl(app_id, scale=2)  # noqa: E731
    d = admin_cl.deploy(decl())[0]
    expect(d.action == "created" and settle_ready(c, [app_id]), f"4 setup: app {app_id} created and ready")
    time.sleep(10)
    clients = fresh_clients()
    for rnd, (via, how) in enumerate([("m1", "kill"), ("m2", "kill"), ("m4", "rm -f")], 1):
        rev = c.status().revision
        before = snapshot(c, [app_id], [])
        inv = app_containers(before["containers"], app_id)
        slots = {}
        for (m, cid), (name, started, rc, status) in inv.items():
            mm = re.match(rf"^/nca-{re.escape(app_id)}-main-(\d+)-g(\d+)$", name)
            if mm:
                slots[int(mm.group(1))] = (m, cid, name[1:], started)
        expect(set(slots) == {0, 1}, f"4 round {rnd} ({how}): containers of both slots found {sorted(slots)}")
        m0, cid0, name0, _ = slots[0]
        m1_, cid1, name1, started1 = slots[1]
        t_kill = time.time()
        if how == "kill":
            live.mx(m0, "docker", "kill", name0)
        else:
            live.mx(m0, "docker", "rm", "-f", name0)
        t_after_kill = time.monotonic()
        dep, raw, _, _ = clients[via].deploy(decl())
        gap = time.monotonic() - t_after_kill
        bad = judge_call(dep, raw, rev)
        replaced = None
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            out = live.mx(m0, "docker", "inspect", "--format", "{{.Id}}|{{.State.StartedAt}}|{{.State.Status}}", name0, check=False).strip()
            if out and out.count("|") == 2:
                cid, started, status = out.split("|")
                st = c.apps.status(app_id)
                if status == "running" and when(started) > t_kill and st.state == "ready" and st.ready_pods == 2:
                    replaced = time.monotonic() - t_after_kill
                    break
            time.sleep(0.5)
        time.sleep(5)
        after = snapshot(c, [app_id], [])
        inv2 = app_containers(after["containers"], app_id)
        c1_same = (m1_, cid1) in inv2 and inv2[(m1_, cid1)][1] == started1
        evs = [e for e in all_events(c) if e["id"] not in set(before["events"])]
        updated = [e for e in evs if e["type"] == "app.updated"]
        expect(not bad and dep.action == "unchanged", f"4 round {rnd} ({how} of slot 0 on {m0}, deploy via {via} {round(gap, 2)} s after the removal): identical deploy {dep.action}, revision {dep.revision} (want {rev}) {bad}")
        expect(replaced is not None and replaced <= 30, f"4 round {rnd}: slot 0 running again with a new start time and the app ready with 2 pods after {None if replaced is None else round(replaced, 1)} s (bound 30 s), load {load()}")
        expect(c1_same, f"4 round {rnd}: the container of slot 1 keeps id and start time")
        expect(after["apps"][app_id]["generation"] == before["apps"][app_id]["generation"] and after["apps"][app_id]["history"] == before["apps"][app_id]["history"]
               and after["cluster_rev"] == rev and not updated,
               f"4 round {rnd}: generation {before['apps'][app_id]['generation']} -> {after['apps'][app_id]['generation']}, history {after['apps'][app_id]['history']}, revision {after['cluster_rev']}, app.updated events {len(updated)}; new events {collections.Counter(e['type'] for e in evs)}")
    for cl in clients.values():
        cl.close()
    remove_apps(c, [app_id])


# ── part 5: an identical deploy during a rollout ────────────────────────────────────────────────────────

def part5(admin_cl: Cl) -> None:
    c = admin_cl.c
    app_id = f"{TAG}-p"
    say(f"== part 5: rollout in progress; load {load()}")
    v1 = lambda: app_decl(app_id, scale=2, port=8080)  # noqa: E731
    v2 = lambda: app_decl(app_id, scale=2, port=8080, health="/", command=["sh", "-c", "exec sleep 3600"])  # noqa: E731
    d = admin_cl.deploy(v1())[0]
    expect(d.action == "created" and settle_ready(c, [app_id]), f"5 setup: v1 created and ready")
    time.sleep(8)
    d2, raw2, _, _ = admin_cl.deploy(v2())
    expect(d2.action == "updated", f"5 the update that never becomes ready: {d2.action}, revision {d2.revision}")
    time.sleep(25)
    st = c.apps.status(app_id)
    dstate = d2.status().state
    premise = st.state in ("rolling_out", "pending") and dstate != "ready" and st.generation == 2
    expect(premise, f"5 premise: after 25 s the app is {st.state} at generation {st.generation} and the update's deployment is {dstate}")
    if not premise:
        say("5 premise not met: part 5 not observed")
        remove_apps(c, [app_id])
        return
    before = snapshot(c, [app_id], [])
    rev = before["cluster_rev"]
    names_before = {k: v[0] for k, v in app_containers(before["containers"], app_id).items()}
    t_w = time.time()
    deps = []
    clients = fresh_clients()
    for m in CTRL:
        dep, raw, _, _ = clients[m].deploy(v2())
        deps.append((m, dep, raw, clients[m]))
    assign, jitter, res, eight = race(5, lambda: (v2(),))
    for i, r in enumerate(res):
        if r is not None and r[0] == "ok":
            deps.append((assign[i], r[1], r[2], eight[i]))
    bad = []
    gens = []
    for m, dep, raw, cl in deps:
        p = judge_call(dep, raw, rev)
        rawdep = cl.c._transport.request("GET", f"/v3/deployments/{dep.id}")
        g_raw = sorted({a["generation"] for a in rawdep["apps"] if a["app_id"] == app_id})
        g_sdk = sorted({a.generation for a in dep.status().apps if a.id == app_id})
        gens.append((g_raw, g_sdk))
        if g_raw != [2] or g_sdk != [2]:
            p.append(f"deployment generation raw {g_raw} sdk {g_sdk}")
        if p:
            bad.append(f"via {m}: {p}")
    for cl in eight:
        cl.close()
    expect(len(deps) == 11 and not bad, f"5 {len(deps) - len(bad)} of {len(deps)} identical deploys unchanged, revision {rev}, each deployment naming generation 2{'; ' + str(bad[:3]) if bad else ''}")
    time.sleep(8)
    after = snapshot(c, [app_id], [])
    life = [r for r in docker_life(t_w) if r[2].startswith(f"nca-{app_id}-")]
    names_after = {k: v[0] for k, v in app_containers(after["containers"], app_id).items()}
    evs = [e for e in all_events(c) if e["id"] not in set(before["events"])]
    expect(after["apps"][app_id]["generation"] == 2 and after["apps"][app_id]["history"] == before["apps"][app_id]["history"] and after["cluster_rev"] == rev,
           f"5 generation {before['apps'][app_id]['generation']} -> {after['apps'][app_id]['generation']}, history {after['apps'][app_id]['history']}, revision {after['cluster_rev']}")
    expect(names_after == names_before and not life, f"5 containers of the app before {len(names_before)} after {len(names_after)}, equal {names_after == names_before}; Docker lifecycle events {collections.Counter(a for _, a, _ in life)}")
    expect(not any(e["type"] in ("app.updated", "pod.scheduled") for e in evs), f"5 new events after the 11 calls: {collections.Counter(e['type'] for e in evs)}")
    for cl in clients.values():
        cl.close()
    remove_apps(c, [app_id])


# ── part 6 ───────────────────────────────────────────────────────────────────────────────────────────────

DEFAULTS = {"port": 8080, "max_cpu": None, "max_memory": None, "health": None, "metrics_port": None, "files": {}, "requires": {},
            "connects_to": [], "volumes": {}, "routes": [], "max_runtime": None}


def dropped(spec: dict) -> dict:
    out = copy.deepcopy(spec)
    for k, v in DEFAULTS.items():
        assert out.get(k) == v, (k, out.get(k))
        del out[k]
    return out


def deep_reverse(obj):
    if isinstance(obj, dict):
        return {k: deep_reverse(obj[k]) for k in reversed(list(obj))}
    if isinstance(obj, list):
        return [deep_reverse(x) for x in obj]
    return obj


def part6(admin_cl: Cl, work: Path) -> None:
    c = admin_cl.c
    s1, s2 = f"{TAG}-s1", f"{TAG}-s2"
    say(f"== part 6: 2 apps of 5 pods; load {load()}")
    labels = {"team": "core", "tier": "web", "zone": "a"}

    def decl(i, **over):
        kw = dict(env={"A": "1", "B": "2", "C": "3"}, labels=labels, scale=5)
        kw.update(over)
        return app_decl(i, **kw)

    home = Path(tempfile.mkdtemp(prefix="idm201-cli-"))
    env = dict(os.environ, HOME=str(home))
    env.pop("NCA_API_KEY", None)
    cli_bin = str(Path(live.WORK) / "nca")
    r = subprocess.run([cli_bin, "--json", "context", "add", "cli", "--endpoint", f"https://{live.ip_of('m2')}:{live.ADMIN_PORT}", "--api-key-stdin"],
                       input=KEY, capture_output=True, text=True, env=env)
    if r.returncode:
        raise RuntimeError("cli context add failed")

    def cli_deploy(resources: list[dict], name: str):
        path = home / f"{name}.json"
        path.write_text(json.dumps({"resources": resources}))
        r = subprocess.run([cli_bin, "--context", "cli", "--json", "deploy", "-f", str(path)], capture_output=True, text=True, env=env, timeout=180)
        if r.returncode:
            raise RuntimeError(f"nca deploy exited {r.returncode}: {r.stderr.replace(KEY, '<key>')[:300]}")
        return json.loads(r.stdout)

    def res_of(app, shape):
        spec = app.to_dict()
        spec = dropped(spec) if shape in ("minimal", "reordered") else spec
        return {"kind": "app", "spec": spec}

    minimal = [res_of(decl(s1), "minimal"), res_of(decl(s2), "minimal")]
    full = [res_of(decl(s1), "full"), res_of(decl(s2), "full")]
    reordered = deep_reverse(minimal)[::-1]
    base = cli_deploy(minimal, "base")
    expect(base.get("action") == "created", f"6 first deploy through nca deploy -f (defaults omitted): action {base.get('action')}, revision {base.get('revision')}")
    expect(settle_ready(c, [s1, s2], 300), "6 both apps ready with 5 pods each")
    time.sleep(15)
    ids = [s1, s2]
    B = snapshot(c, ids, [])
    rev = B["cluster_rev"]
    t_w = time.time()
    clients = fresh_clients()
    rows = []
    # 3 SDK deploys (defaults written out by to_dict), 3 CLI with the minimal file, 1 reordered, 1 with every default written out
    for k in range(3):
        d, raw, _, _ = clients[CTRL[k]].deploy(decl(s1), decl(s2))
        rows.append((f"sdk{k + 1}", d.action, len(d.changes), d.revision, (raw or {}).get("action"), judge_call(d, raw, rev)))
    for k in range(3):
        ans = cli_deploy(minimal, f"min{k + 1}")
        rows.append((f"cli-minimal{k + 1}", ans.get("action"), len(ans.get("changes", [])), ans.get("revision"), ans.get("action"), [] if ans.get("action") == "unchanged" and ans.get("changes") == [] and ans.get("revision") == rev else ["not unchanged"]))
    ans = cli_deploy(reordered, "reordered")
    rows.append(("cli-keys-reordered", ans.get("action"), len(ans.get("changes", [])), ans.get("revision"), ans.get("action"), [] if ans.get("action") == "unchanged" and ans.get("changes") == [] and ans.get("revision") == rev else ["not unchanged"]))
    ans = cli_deploy(full, "full")
    rows.append(("cli-defaults-written-out", ans.get("action"), len(ans.get("changes", [])), ans.get("revision"), ans.get("action"), [] if ans.get("action") == "unchanged" and ans.get("changes") == [] and ans.get("revision") == rev else ["not unchanged"]))
    life = docker_life(t_w)
    A = snapshot(c, ids, [])
    for r_ in rows:
        say(f"     {r_[0]}: action {r_[1]}, changes {r_[2]}, revision {r_[3]} {r_[5] or ''}")
    expect(all(not r_[5] for r_ in rows) and len(rows) == 8, f"6 {sum(1 for r_ in rows if not r_[5])} of {len(rows)} deploys unchanged with revision {rev}, changes empty (SDK object and raw answer, CLI JSON)")
    expect(len(B["apps"][s1]["pods"]) == 5 and len(B["apps"][s2]["pods"]) == 5, f"6 pods before: {len(B['apps'][s1]['pods'])} and {len(B['apps'][s2]['pods'])}")
    expect(all(len(A["apps"][i]["history"]) == 1 for i in ids) and not differs(A, B, ["apps"]) and A["cluster_rev"] == rev,
           f"6 apps.history length {[len(A['apps'][i]['history']) for i in ids]}, generations {[A['apps'][i]['generation'] for i in ids]}, revision {A['cluster_rev']}: {differs(A, B, ['apps']) or 'equal'}")
    expect(not differs(A, B, ["containers"]), f"6 container ids, start times and restart counts of {len(B['containers'])} containers on 4 machines equal: {differs(A, B, ['containers']) or 'equal'}")
    expect(not life, f"6 Docker lifecycle events in the window: {len(life)}")
    expect(A["registry"] == B["registry"], f"6 registry manifest/blob requests: {B['registry']} before, {A['registry']} after")
    expect(A["events"] == B["events"], f"6 events: {len(B['events'])} before and {len(A['events'])} after the 8 deploys (all pages)")
    # E4, E1, E3, E2 on s1
    app1 = decl(s1)
    for kw in ({"expected_revision": rev}, {"if_version": rev}):
        try:
            clients["m1"].c.deploy(app1, **kw)
            expect(False, f"6 E4 deploy with {list(kw)[0]} accepted")
        except TypeError:
            expect(True, f"6 E4 deploy with {list(kw)[0]}= raises TypeError before any request")
    v0 = c.apps.get(s1).version
    h0 = c.apps.history(s1)[0].id
    reg_a = len(registry_requests())
    pv = clients["m1"].c.deploy(decl(s1), dry_run=True)
    reg_b = len(registry_requests())
    say(f"note: a preview made {reg_b - reg_a} manifest/blob requests to the registry (version read {v0}, revision read {rev})")
    ans = cli_deploy(minimal, "other-identical")
    expect(ans.get("action") == "unchanged" and ans.get("revision") == rev, f"6 E3 the other client's identical deploy after the preview: {ans.get('action')}, revision {ans.get('revision')}")
    after_v = c.apps.get(s1).version
    d, raw, _, _ = clients["m1"].deploy(pv)
    expect(d.action == "unchanged" and d.changes == [] and d.revision == rev and c.status().revision == rev,
           f"6 E1 the reviewed preview committed after the other client's identical deploy: {d.action}, {len(d.changes)} changes, revision {d.revision} (read before {rev}), cluster revision {c.status().revision}")
    try:
        rb = clients["m1"].c.apps.rollback(s1, h0, if_version=v0)
        expect(rb.action == "unchanged" and rb.revision == rev and after_v == v0 and c.status().revision == rev,
               f"6 E3 apps.rollback(if_version={v0}, the version read before the identical deploy; now {after_v}) of an entry equal to the current declaration: {rb.action}, revision {rb.revision}")
    except nca.errors.ContainerAppsError as exc:
        expect(False, f"6 E3 rollback with the version read before raised {type(exc).__name__}: {str(exc)[:120]}")
    pv2 = clients["m2"].c.deploy(decl(s1), dry_run=True)
    other = cli_deploy([{"kind": "app", "spec": decl(s1, labels={**labels, "zone": "b"}).to_dict()}, ], "other-change")
    rev_o = c.status().revision
    hist_o = [h.id for h in c.apps.history(s1)]
    try:
        clients["m2"].c.deploy(pv2)
        expect(False, "6 E2 the stale preview was committed")
    except nca.errors.ConflictError as exc:
        expect(other.get("action") == "updated" and c.status().revision == rev_o and [h.id for h in c.apps.history(s1)] == hist_o,
               f"6 E2 the preview made stale by another client's change: ConflictError ({type(exc).__name__}), revision {rev_o} and history {hist_o} as the other client left them")
    try:
        clients["m1"].c.apps.rollback(s1, h0, if_version=v0)
        expect(False, "6 E2b rollback with the old version accepted")
    except nca.errors.ConflictError:
        expect(True, f"6 E2b apps.rollback(if_version={v0}) after the app changed raises ConflictError")
    # the rollback whose content equals the current declaration (s2)
    lab = lambda z: decl(s2, labels={**labels, "zone": z})  # noqa: E731
    h1 = c.apps.history(s2)[0].id
    d_b, _, _, _ = clients["m1"].deploy(lab("b"))
    d_a, _, _, _ = clients["m1"].deploy(lab("a"))
    hist = [h.id for h in c.apps.history(s2)]
    expect(d_b.action == "updated" and d_a.action == "updated" and len(hist) == 3 and hist[-1] == h1, f"6 s2 label changed and changed back: {d_b.action} then {d_a.action}, history {hist}")
    S1 = snapshot(c, [s2], [])
    t_w = time.time()
    rb = clients["m2"].c.apps.rollback(s2, h1)
    S2 = snapshot(c, [s2], [])
    d, raw, _, _ = clients["m1"].deploy(lab("a"))
    S3 = snapshot(c, [s2], [])
    life = docker_life(t_w)
    expect(rb.action == "unchanged" and not rb.changes and rb.revision == S1["cluster_rev"] and not differs(S2, S1) and not life,
           f"6 rollback to history entry {h1} whose content equals the current declaration: {rb.action}, {len(rb.changes)} changes, revision {rb.revision} (before {S1['cluster_rev']}), history {S2['apps'][s2]['history']}, {len(life)} Docker lifecycle events: {differs(S2, S1) or 'equal'}")
    expect(d.action == "unchanged" and d.changes == [] and d.revision == S1["cluster_rev"] and not differs(S3, S2) and not life,
           f"6 the identical deploy after that rollback: {d.action}, revision {d.revision}, {differs(S3, S2) or 'equal'}")
    for cl in clients.values():
        cl.close()
    shutil.rmtree(home, ignore_errors=True)
    remove_apps(c, [s1, s2])


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────

def main() -> int:
    say(f"IDM-201 tag {TAG} parts {sorted(PARTS)} control {ARGS.control} sdk {os.environ.get('NCA_SDK_SRC') or 'sdk/python/src of this clone'}")
    say(f"load average at the start: {load()}")
    admin_cl = Cl("m1")
    st = admin_cl.c.status()
    expect(st.quorum_available and len(st.voter_ids) == 3 and st.machine_count == 4, f"cluster: 3 voters {st.voter_ids}, quorum {st.quorum_available}, {st.machine_count} machines, leader {st.leader_id}")
    c = admin_cl.c
    try:
        for part, fn in (("1", lambda: part1(admin_cl)), ("2", lambda: part_race("2", admin_cl)), ("3", lambda: part_race("3", admin_cl)),
                         ("4", lambda: part4(admin_cl)), ("5", lambda: part5(admin_cl)), ("6", lambda: part6(admin_cl, OUT))):
            if part in PARTS:
                try:
                    fn()
                except Exception as exc:  # noqa: BLE001
                    import traceback
                    traceback.print_exc()
                    expect(False, f"part {part} stopped with {type(exc).__name__}: {str(exc)[:200]}")
    finally:
        try:
            for j in c.jobs.list():
                if j.id.startswith(f"{TAG}-"):
                    c.jobs.remove(j.id)
            for a in sorted(c.apps.list(), key=lambda a: a.id, reverse=True):
                if a.id.startswith(f"{TAG}-"):
                    c.apps.remove(a.id)
            wait_gone(c, [a.id for a in c.apps.list() if a.id.startswith(f"{TAG}-")])
        except Exception as exc:  # noqa: BLE001
            say(f"note cleanup: {type(exc).__name__}: {str(exc)[:160]}")
    say(f"load average at the end: {load()}")
    with open(OUT / "calls.tsv", "w") as f:
        keys = ["block", "seq", "kind", "id", "via", "action", "changes", "revision", "raw_revision", "raw_action", "ms"]
        f.write("\t".join(keys) + "\n")
        for row in CALLS:
            f.write("\t".join(str(row[k]) for k in keys) + "\n")
    with open(OUT / "seeds.jsonl", "w") as f:
        for row in SEEDS:
            f.write(json.dumps(row, sort_keys=True, default=str) + "\n")
    if FAILS:
        say(f"FAIL: {len(FAILS)} of {NEXP[0]} expectations failed")
        return 1
    say(f"PASS: 0 failures of {NEXP[0]} expectations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
