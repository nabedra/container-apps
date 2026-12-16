#!/usr/bin/env python3
"""PYCOR-035: an identical deploy is a no-op (SDK 1.2.2, admin API v3), on a live cluster of 3 controllers and a worker.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag eq] [--parts a,w,d,k,j,b]

The cluster is the Docker fixture of ``~/nca123/bin/live`` (``live prepare`` + ``live enroll``). $NCA_SDK_SRC selects the SDK
under test (default: sdk/python/src of this clone). Expectations: expectations.md, committed before the first run.
Parts: a = the record (identical, variant, reorder, read-back redeploys, S1), w = raw wire spellings, d = image spellings,
k = 8 threads on an app (the record), j = 8 threads on a job, b = 8 threads on a batch of two apps.
The admin key is read in memory from the live work directory and never printed.
"""

from __future__ import annotations

import argparse
import collections
import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-035"))
ap.add_argument("--tag", default="eq")
ap.add_argument("--parts", default="a,w,d,k,j,b")
ARGS = ap.parse_args()
PARTS = set(ARGS.parts.split(","))
TAG = ARGS.tag
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

import live  # noqa: E402  (shared/live.py: LIVE_PREFIX, LIVE_SUBNET_PREFIX)
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Job, Route = nca.App, nca.Job, nca.Route

FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
CTRL = ["m1", "m2", "m4"]
MACHINES = ["m1", "m2", "m3", "m4"]
FAILS: list[str] = []
NEXP = [0]
ROWS: list[dict] = []
CROWS: list[dict] = []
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


def cluster_at(machine: str):
    return nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


# ── readings ──────────────────────────────────────────────────────────────────────────────────────────────

def containers(app_id: str) -> list[tuple[str, str]]:
    """(container id, name) of every inner-Docker container of the app on the four machines."""
    found = []
    for machine in MACHINES:
        out = live.mx(machine, "docker", "ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}}")
        for line in out.splitlines():
            cid, _, name = line.partition(" ")
            if name.startswith(f"nca-{app_id}-"):
                found.append((cid, name))
    return sorted(found)


def snapshot(c, app_id: str) -> dict:
    status = c.apps.status(app_id)
    pods = c.apps.pods(app_id)
    return {
        "cluster_rev": c.status().revision,
        "app_rev": status.revision,
        "generation": status.generation,
        "history": [h.id for h in c.apps.history(app_id)],
        "pods": sorted(p.id for p in pods),
        "pod_generations": sorted({p.generation for p in pods}),
        "containers": containers(app_id),
    }


def differs(a: dict, b: dict) -> str:
    return ", ".join(f"{k}: {b.get(k)} -> {a.get(k)}" for k in a if a[k] != b.get(k)) or "-"


def events_after(c, cursor: int) -> list[dict]:
    """Every app and pod event after ``cursor``: all pages (a page holds 100 events; the first run read the first page only)."""
    items = c._transport.paginate("/v3/events", query=[("types", "app.*,pod.*"), ("cursor", cursor)])
    return [e for e in items if e["id"] > cursor]


def cursor_now(c) -> int:
    return max([e["id"] for e in events_after(c, 0)], default=0)


def wait_gone(c, app_ids, seconds: int = 90) -> bool:
    """True when none of the apps has a pod left (an app that no longer exists has none)."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        left = 0
        for app_id in app_ids:
            try:
                left += len(c.apps.pods(app_id))
            except nca.errors.NotFoundError:
                pass
        if left == 0:
            return True
        time.sleep(2)
    return False


def remove_app(c, app_id: str) -> None:
    try:
        c.apps.remove(app_id)
    except nca.errors.NotFoundError:
        return
    wait_gone(c, [app_id])


def wire_hash(spec) -> str:
    return hashlib.sha1(json.dumps(spec.to_dict()).encode()).hexdigest()[:10]


# ── the base declaration ─────────────────────────────────────────────────────────────────────────────────

def base_kwargs(app_id: str, small: bool = False) -> dict:
    d1, d2 = f"{app_id}.example.test", f"www.{app_id}.example.test"
    return dict(
        image=FIX, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], env={"B": "2", "A": "1", "C": "3"},
        labels={"tier": "web", "team": "core", "zone": "a"},
        routes=[Route(d1, https=False), Route(d1, path="/api", https="internal"), Route(d2, path="/x", https=False)],
        reserved_cpu=0.1 if small else 0.5, reserved_memory="64Mi" if small else "1Gi",
    )


def rev_(d: dict) -> dict:
    return dict(reversed(list(d.items())))


def variants(app_id: str):
    """(id, short text, kwargs builder) of the 20 spelling variants of expectations.md A3."""
    def with_(**over):
        def build():
            kw = base_kwargs(app_id)
            kw.update(over)
            return kw
        return build

    def routes(f):
        def build():
            kw = base_kwargs(app_id)
            kw["routes"] = f(kw["routes"])
            return kw
        return build

    def root_path():
        kw = base_kwargs(app_id)
        d1 = f"{app_id}.example.test"
        kw["routes"][0] = Route(d1, path="/", https=False)
        return kw

    empties = dict(health=None, metrics_port=None, files={}, requires={}, connects_to=[], volumes={}, max_runtime=None)

    def everything():
        kw = base_kwargs(app_id)
        d1 = f"{app_id}.example.test"
        kw["routes"][0] = Route(d1, path="/", https=False)
        kw.update(
            reserved_memory="1024Mi", max_memory="1Gi", reserved_cpu=0.50, port=8080, scale=1, max_cpu=0.5,
            stop_timeout="30s", env=rev_(kw["env"]), labels=rev_(kw["labels"]), routes=kw["routes"][::-1],
            command=tuple(kw["command"]), **empties,
        )
        return kw

    return [
        ("V01", 'reserved_memory="1024Mi"', with_(reserved_memory="1024Mi")),
        ("V02", "reserved_memory=1073741824", with_(reserved_memory=1073741824)),
        ("V03", 'reserved_memory="1048576Ki"', with_(reserved_memory="1048576Ki")),
        ("V04", 'reserved_memory="1.0Gi"', with_(reserved_memory="1.0Gi")),
        ("V05", "reserved_cpu=0.50", with_(reserved_cpu=0.50)),
        ("V06", "port=8080", with_(port=8080)),
        ("V07", "scale=1", with_(scale=1)),
        ("V08", "max_cpu=0.5", with_(max_cpu=0.5)),
        ("V09", 'max_memory="1Gi"', with_(max_memory="1Gi")),
        ("V10", 'reserved_memory="1024Mi", max_memory="1024Mi"', with_(reserved_memory="1024Mi", max_memory="1024Mi")),
        ("V11", 'stop_timeout="30s"', with_(stop_timeout="30s")),
        ("V12", 'stop_timeout="30000ms"', with_(stop_timeout="30000ms")),
        ("V13", "env keys reversed", lambda: {**base_kwargs(app_id), "env": rev_({"B": "2", "A": "1", "C": "3"})}),
        ("V14", "labels keys reversed",
         lambda: {**base_kwargs(app_id), "labels": rev_({"tier": "web", "team": "core", "zone": "a"})}),
        ("V15", "routes reversed", routes(lambda r: r[::-1])),
        ("V16", "routes rotated", routes(lambda r: r[1:] + r[:1])),
        ("V17", 'path="/" spelled', root_path),
        ("V18", "optional fields spelled empty", with_(**empties)),
        ("V19", "command as a tuple", lambda: {**base_kwargs(app_id), "command": tuple(base_kwargs(app_id)["command"])}),
        ("V20", "V01+V05..V09+V11+V13..V15+V17..V19", everything),
    ]


# ── a redeploy and what must stay as it was ───────────────────────────────────────────────────────────────

def judge_noop(part: str, ident: str, text: str, c, app_id: str, via: str, dep_action, dep_changes, dep_revision,
               base: dict, base_rev: int, wire: str, wire_differs) -> None:
    snap = snapshot(c, app_id)
    same = snap == base
    ok = dep_action == "unchanged" and not dep_changes and dep_revision == base_rev and same
    ROWS.append({"part": part, "id": ident, "variant": text, "via": via, "action": dep_action, "changes": len(dep_changes),
                 "revision": dep_revision, "snapshot_equal": same, "wire_differs_from_base": wire_differs, "wire": wire})
    detail = f"action {dep_action}, changes {len(dep_changes)}, revision {dep_revision} (base {base_rev}), snapshot {'equal' if same else differs(snap, base)}"
    expect(ok, f"{part} {ident} {text} via {via}: {detail}")


def settle(dep, what: str, timeout="3m") -> bool:
    try:
        dep.wait_ready(timeout=timeout)
        return True
    except Exception as exc:  # noqa: BLE001
        say(f"note {what}: wait_ready raised {type(exc).__name__}: {str(exc)[:200]}")
        return False


def raw_deploy(c, spec: dict, kind: str = "app") -> dict:
    body = {"resources": [{"kind": kind, "spec": spec}], "refresh_images": False, "dry_run": False, "adopt": []}
    return c._transport.request("POST", "/v3/deploy", body, write="repeatable")


# ── part a ───────────────────────────────────────────────────────────────────────────────────────────────

def part_a(clusters: dict) -> None:
    app_id = f"{TAG}-a"
    c1 = clusters["m1"]
    say(f"== part a: app {app_id}")
    base_app = App(app_id, **base_kwargs(app_id))
    base_wire = wire_hash(base_app)
    dep = c1.deploy(base_app)
    expect(dep.action == "created", f"A1 base deploy: action {dep.action}")
    expect(settle(dep, "A1"), "A1 base deployment ready within 3 minutes")
    time.sleep(8)
    base = snapshot(c1, app_id)
    base_rev = dep.revision
    expect(base["generation"] == 1 and len(base["pods"]) == 1 and len(base["history"]) == 1 and len(base["containers"]) == 1,
           f"A1 base state: generation {base['generation']}, pods {base['pods']}, history {base['history']}, containers {len(base['containers'])}")
    say(f"base snapshot {json.dumps(base)}")

    for i in range(20):
        via = CTRL[i % 3]
        c = clusters[via]
        d = c.deploy(App(app_id, **base_kwargs(app_id)))
        judge_noop("A2", f"I{i + 1:02d}", "identical", c, app_id, via, d.action, d.changes, d.revision, base, base_rev,
                   base_wire, False)

    for i, (vid, text, build) in enumerate(variants(app_id)):
        via = CTRL[i % 3]
        c = clusters[via]
        spec = App(app_id, **build())
        w = wire_hash(spec)
        d = c.deploy(spec)
        judge_noop("A3", vid, text, c, app_id, via, d.action, d.changes, d.revision, base, base_rev, w, w != base_wire)
    n_wire = sum(1 for r in ROWS if r["part"] == "A3" and r["wire_differs_from_base"])
    say(f"A3: {n_wire} of 20 variants reach the daemon with JSON text that differs from the base's")

    # A4: a reordered argv is a change
    rev0 = c1.status().revision
    reordered = base_kwargs(app_id)
    reordered["command"] = ["httpd", "-p", "8080", "-f", "-h", "/tmp"]
    d = c1.deploy(App(app_id, **reordered))
    expect(d.action == "updated" and len(d.changes) >= 1 and d.revision == rev0 + 1,
           f"A4 command reordered: action {d.action}, changes {len(d.changes)}, revision {d.revision} (before {rev0})")
    expect(settle(d, "A4"), "A4 reordered deployment ready within 3 minutes")
    time.sleep(15)
    snap4 = snapshot(c1, app_id)
    expect(len(snap4["history"]) == 2 and snap4["generation"] == base["generation"] + 1,
           f"A4 history {snap4['history']} (was {base['history']}), generation {snap4['generation']} (was {base['generation']})")
    d = c1.deploy(App(app_id, **reordered))
    judge_noop("A4", "again", "the reordered app deployed a second time", c1, app_id, "m1", d.action, d.changes, d.revision,
               snap4, snap4["cluster_rev"], "-", None)
    # A5: the stored declaration read back and deployed again
    for i, via in enumerate(CTRL):
        c = clusters[via]
        got = c.apps.get(app_id)
        d = c.deploy(got)
        judge_noop("A5", f"G{i + 1}", "apps.get deployed again", c, app_id, via, d.action, d.changes, d.revision, snap4,
                   snap4["cluster_rev"], "-", None)
    say(f"final containers of {app_id}: {containers(app_id)}")

    # S1: the string cpu is refused locally
    try:
        App(app_id, image=FIX, reserved_cpu="0.50")
        expect(False, "S1 reserved_cpu='0.50' raised nothing")
    except nca.ValidationError as exc:
        expect(getattr(exc, "path", None) == "reserved_cpu", f"S1 reserved_cpu='0.50' refused locally: ValidationError path {exc.path}")
    remove_app(c1, app_id)


# ── part w: raw wire spellings ───────────────────────────────────────────────────────────────────────────

def part_w(clusters: dict) -> None:
    app_id = f"{TAG}-w"
    c1 = clusters["m1"]
    say(f"== part w: app {app_id} (raw JSON through the transport)")
    spec0 = App(app_id, **base_kwargs(app_id, small=True)).to_dict()
    data = raw_deploy(c1, spec0)
    expect(data.get("action") == "created", f"W0 raw base deploy: action {data.get('action')}")
    deadline = time.monotonic() + 180
    while time.monotonic() < deadline:
        st = c1.apps.status(app_id)
        if st.state == "ready" and st.ready_pods >= 1:
            break
        time.sleep(2)
    time.sleep(8)
    base = snapshot(c1, app_id)
    base_rev = data["revision"]
    say(f"base snapshot {json.dumps(base)}")
    defaults = {"port": 8080, "scale": 1, "max_cpu": None, "max_memory": None, "stop_timeout": 30000, "health": None,
                "metrics_port": None, "files": {}, "requires": {}, "connects_to": [], "volumes": {}, "max_runtime": None}

    def dropped(d):
        d = copy.deepcopy(d)
        for k, v in defaults.items():
            assert d.get(k) == v, (k, d.get(k))
            del d[k]
        return d

    def no_root_path(d):
        d = copy.deepcopy(d)
        d["routes"] = [{k: v for k, v in r.items() if not (k == "path" and v == "/")} for r in d["routes"]]
        return d

    def reordered(d, env=False, labels=False, routes=False):
        d = copy.deepcopy(d)
        if env:
            d["env"] = rev_(d["env"])
        if labels:
            d["labels"] = rev_(d["labels"])
        if routes:
            d["routes"] = d["routes"][::-1]
        return d

    def spelled(d):
        d = copy.deepcopy(d)
        d["max_cpu"], d["max_memory"] = d["reserved_cpu"], d["reserved_memory"]
        return d

    cases = [
        ("W1", "env members reversed", reordered(spec0, env=True)),
        ("W2", "labels members reversed", reordered(spec0, labels=True)),
        ("W3", "routes reversed", reordered(spec0, routes=True)),
        ("W4", "routes rotated", {**copy.deepcopy(spec0), "routes": spec0["routes"][1:] + spec0["routes"][:1]}),
        ("W5", "optional keys that hold their default omitted", dropped(spec0)),
        ("W6", "root path omitted on route objects", no_root_path(spec0)),
        ("W7", "spec members in reversed order", rev_(copy.deepcopy(spec0))),
        ("W8", "max_cpu and max_memory spelled out", spelled(spec0)),
        ("W9", "env, labels, routes reversed and W5", reordered(dropped(spec0), env=True, labels=True, routes=True)),
    ]
    for i, (cid, text, spec) in enumerate(cases):
        via = CTRL[i % 3]
        c = clusters[via]
        d = raw_deploy(c, spec)
        changes = d.get("changes") or []
        judge_noop("W", cid, text, c, app_id, via, d.get("action"), changes, d.get("revision"), base, base_rev,
                   hashlib.sha1(json.dumps(spec).encode()).hexdigest()[:10], True)
    # recorded, not judged
    bad = copy.deepcopy(spec0)
    bad["reserved_cpu"] = "0.50"
    try:
        r = raw_deploy(c1, bad)
        say(f"note raw reserved_cpu '0.50' (string): accepted, action {r.get('action')}")
    except Exception as exc:  # noqa: BLE001
        say(f"note raw reserved_cpu '0.50' (string): {type(exc).__name__} {getattr(exc, 'code', '')} {str(exc)[:160]}")
    remove_app(c1, app_id)


# ── part d: image spellings ──────────────────────────────────────────────────────────────────────────────

def part_d(clusters: dict) -> None:
    app_id = f"{TAG}-d"
    c1 = clusters["m1"]
    say(f"== part d: app {app_id} (Docker Hub image)")

    def mk(image):
        return App(app_id, image=image, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], reserved_cpu=0.05,
                   reserved_memory="16Mi", stop_timeout="1s")

    dep = c1.deploy(mk("busybox:latest"))
    expect(dep.action == "created", f"D0 base deploy of busybox:latest: action {dep.action}")
    expect(settle(dep, "D0"), "D0 base deployment ready within 3 minutes")
    time.sleep(8)
    base = snapshot(c1, app_id)
    base_rev = dep.revision
    say(f"base snapshot {json.dumps(base)}")
    spellings = ["docker.io/library/busybox:latest", "DOCKER.IO/library/busybox:latest", "docker.io/library/busybox",
                 "library/busybox", "busybox", "docker.io/busybox:latest"]
    for i, image in enumerate(spellings):
        via = CTRL[i % 3]
        c = clusters[via]
        d = c.deploy(mk(image))
        judge_noop("D", f"D{i + 1}", image, c, app_id, via, d.action, d.changes, d.revision, base, base_rev, "-", True)
    rev0 = c1.status().revision
    d = c1.deploy(mk("busybox:stable"))
    expect(d.action == "updated" and d.revision == rev0 + 1 and len(d.changes) >= 1,
           f"D7 busybox:stable: action {d.action}, changes {len(d.changes)}, revision {d.revision} (before {rev0})")
    remove_app(c1, app_id)


# ── parts k, j, b: eight threads deploy the same new resource ────────────────────────────────────────────

def small_app(app_id: str, scale: int) -> "App":
    return App(app_id, image=FIX, command=["httpd", "-f", "-p", "8080", "-h", "/tmp"], reserved_cpu=0.05,
               reserved_memory="16Mi", stop_timeout="1s", scale=scale)


def race(make, eight: list) -> list:
    results: list = [None] * 8
    barrier = threading.Barrier(8)

    def work(i: int) -> None:
        try:
            resources = make()
            barrier.wait(timeout=60)
            t0 = time.monotonic()
            dep = eight[i].deploy(*resources)
            results[i] = ("ok", dep, time.monotonic() - t0)
        except Exception as exc:  # noqa: BLE001
            results[i] = ("err", exc, 0.0)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=300)
    return results


def part_race(kind: str, clusters: dict, admin) -> None:
    letter = {"k": "K", "j": "J", "b": "B"}[kind]
    say(f"== part {kind}: 8 threads, 5 rounds ({'app' if kind == 'k' else 'job' if kind == 'j' else 'batch of two apps'})")
    for r in range(1, 6):
        eight = [cluster_at(CTRL[i % 3]) for i in range(8)]
        try:
            if kind == "k":
                ids = [f"{TAG}-k{r}"]
                make = lambda: (small_app(ids[0], 2),)  # noqa: E731
                scale = 2
            elif kind == "j":
                ids = [f"{TAG}-j{r}"]
                make = lambda: (Job(ids[0], image=FIX, command=["true"], reserved_cpu=0.05, reserved_memory="16Mi"),)  # noqa: E731
                scale = 0
            else:
                ids = [f"{TAG}-b{r}a", f"{TAG}-b{r}b"]
                make = lambda: tuple(small_app(i, 1) for i in ids)  # noqa: E731
                scale = 1
            base_rev = admin.status().revision
            cursor = cursor_now(admin)
            results = race(make, eight)
            errs = [(i, type(x[1]).__name__, str(x[1])[:160]) for i, x in enumerate(results) if x is None or x[0] == "err"]
            deps = [x[1] for x in results if x is not None and x[0] == "ok"]
            actions = collections.Counter(d.action for d in deps)
            tag = f"{letter} round {r} ({', '.join(ids)})"
            expect(actions.get("created", 0) == 1 and actions.get("unchanged", 0) == 7 and not errs,
                   f"{tag}: actions {dict(actions)}, errors {errs}")
            revs = sorted({d.revision for d in deps})
            after = admin.status().revision
            expect(revs == [base_rev + 1], f"{tag}: receipt revisions {revs}, expected [{base_rev + 1}] (cluster revision before {base_rev})")
            expect(after == base_rev + 1, f"{tag}: cluster revision after {after}, before {base_rev}")
            row = {"part": letter, "round": r, "ids": ids, "actions": dict(actions), "errors": errs, "revisions": revs,
                   "base_rev": base_rev, "after_rev": after,
                   "seconds": [round(x[2], 3) for x in results if x is not None]}
            if kind == "j":
                versions = []
                for via in CTRL:
                    j = clusters[via].jobs.get(ids[0])
                    versions.append((via, j.version, j.incarnation))
                runs = len(admin.jobs.runs.list(job_id=ids[0]))
                expect(all(v[1] == base_rev + 1 and v[2] == base_rev + 1 for v in versions) and runs == 0,
                       f"{tag}: job version/incarnation by controller {versions}, runs {runs}")
                row.update(versions=versions, runs=runs)
            else:
                created = next((d for d in deps if d.action == "created"), deps[0] if deps else None)
                if created is not None:
                    settle(created, tag)
                time.sleep(6)
                events = events_after(admin, cursor)
                row["events"] = collections.Counter(f"{e['type']}:{e.get('app_id')}" for e in events)
                for app_id in ids:
                    hist = {via: len(clusters[via].apps.history(app_id)) for via in CTRL}
                    gens = {via: clusters[via].apps.status(app_id).generation for via in CTRL}
                    pods = admin.apps.pods(app_id)
                    pod_ids = sorted(p.id for p in pods)
                    sched = sorted(e["data"].get("pod_id") for e in events if e["type"] == "pod.scheduled" and e.get("app_id") == app_id)
                    created_n = sum(1 for e in events if e["type"] == "app.created" and e.get("app_id") == app_id)
                    updated_n = sum(1 for e in events if e["type"] == "app.updated" and e.get("app_id") == app_id)
                    target = set()
                    for d in deps:
                        try:
                            target |= {a.generation for a in d.status().apps if a.id == app_id}
                        except Exception as exc:  # noqa: BLE001
                            target.add(f"{type(exc).__name__}")
                    first = admin.apps.history(app_id)
                    expect(set(hist.values()) == {1} and (not first or first[0].id == base_rev + 1),
                           f"{tag} {app_id}: history length by controller {hist}, newest id {first[0].id if first else None}")
                    expect(set(gens.values()) == {1} and {p.generation for p in pods} == {1} and target == {1}
                           and len(pod_ids) == scale == len(set(pod_ids)) and sched == pod_ids
                           and created_n == 1 and updated_n == 0,
                           f"{tag} {app_id}: generation by controller {gens}, receipts' target generation {sorted(target, key=str)}, "
                           f"pods {pod_ids}, pod.scheduled {sched}, app.created {created_n}, app.updated {updated_n}")
                    row.setdefault("apps", {})[app_id] = {"history": hist, "generation": gens, "pods": pod_ids,
                                                          "scheduled": sched, "created": created_n, "updated": updated_n}
            CROWS.append(row)
        finally:
            for c in eight:
                c.close()
            try:
                for app_id in ids:
                    (admin.jobs.remove if kind == "j" else admin.apps.remove)(app_id)
                if kind != "j":
                    wait_gone(admin, ids)
            except Exception as exc:  # noqa: BLE001
                say(f"note cleanup of {ids}: {type(exc).__name__}: {str(exc)[:160]}")


# ── main ─────────────────────────────────────────────────────────────────────────────────────────────────

def main() -> int:
    say(f"PYCOR-035 tag {TAG} parts {sorted(PARTS)} sdk {os.environ.get('NCA_SDK_SRC') or 'sdk/python/src of this clone'}")
    say(f"load average at the start: {os.getloadavg()}")
    clusters = {m: cluster_at(m) for m in CTRL}
    admin = clusters["m1"]
    info = admin.status()
    expect(info.quorum_available and len(info.voter_ids) == 3 and info.machine_count == 4,
           f"cluster: 3 voters {info.voter_ids}, quorum {info.quorum_available}, {info.machine_count} machines")
    try:
        if "a" in PARTS:
            part_a(clusters)
        if "w" in PARTS:
            part_w(clusters)
        if "d" in PARTS:
            part_d(clusters)
        for kind in ("k", "j", "b"):
            if kind in PARTS:
                part_race(kind, clusters, admin)
    finally:
        try:
            left = [a.id for a in admin.apps.list() if a.id.startswith(f"{TAG}-")]
            for app_id in left:
                admin.apps.remove(app_id)
            for j in admin.jobs.list():
                if j.id.startswith(f"{TAG}-"):
                    admin.jobs.remove(j.id)
            wait_gone(admin, left)
        except Exception as exc:  # noqa: BLE001
            say(f"note cleanup: {type(exc).__name__}: {str(exc)[:160]}")
    say(f"load average at the end: {os.getloadavg()}")
    with open(OUT / "cases.tsv", "w") as f:
        keys = ["part", "id", "variant", "via", "action", "changes", "revision", "snapshot_equal", "wire_differs_from_base", "wire"]
        f.write("\t".join(keys) + "\n")
        for row in ROWS:
            f.write("\t".join(str(row[k]) for k in keys) + "\n")
    with open(OUT / "concurrent.jsonl", "w") as f:
        for row in CROWS:
            f.write(json.dumps(row, default=str, sort_keys=True) + "\n")
    if FAILS:
        say(f"FAIL: {len(FAILS)} of {NEXP[0]} expectations failed")
        return 1
    say(f"PASS: 0 failures of {NEXP[0]} expectations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
