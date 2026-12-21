#!/usr/bin/env python3
"""COR-029: a changing deploy commits exactly one new revision (SDK 1.2.2, admin API v3), live cluster of 3 controllers
(m1, m2, m4) and a worker (m3), the Docker fixture of ``~/nca123/bin/live``.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--tag c29] [--seeds 1-20]

20 seeds, each: 5 different declarations of one new app deployed in sequence by one client through controllers chosen by
the seed. Expectations and definitions: expectations.md (written before the first counted run). $NCA_SDK_SRC selects the
SDK under test. The admin key is read in memory from the live work directory and never printed.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import random
import re
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "COR-029"))
ap.add_argument("--tag", default="c29")
ap.add_argument("--seeds", default="1-20")
ARGS = ap.parse_args()
TAG = ARGS.tag
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
lo, _, hi = ARGS.seeds.partition("-")
SEEDS = list(range(int(lo), int(hi or lo) + 1))

import live  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
App, Job, Secret = nca.App, nca.Job, nca.Secret

FIX = f"{live.SUBNET}.29:5000/live/busybox:stable"
CTRL = ["m1", "m2", "m4"]
KEY = live.api_key()
FAILS: list[str] = []
NEXP = [0]
BY_CAT: dict[str, list[int]] = {}
DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def say(text: str) -> None:
    print(text.replace(KEY, "<key>"), flush=True)


def expect(cond: bool, what: str, cat: str) -> bool:
    NEXP[0] += 1
    BY_CAT.setdefault(cat, [0, 0])[0 if cond else 1] += 1
    if not cond:
        FAILS.append(what)
    say(("ok   " if cond else "FAIL ") + what)
    return bool(cond)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def uptime_text() -> str:
    return os.popen("uptime").read().strip()


def js(value) -> str:
    return json.dumps(value, sort_keys=True)


class Cl:
    """One ``Cluster`` on one controller; keeps the body sent and the raw answer of its last ``POST /v3/deploy``."""

    def __init__(self, machine: str):
        self.m = machine
        self.c = nca.Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=KEY)
        self.body = None
        self.raw = None
        tr = self.c._transport
        original = tr.request

        def request(method, path, *a, **k):
            if method == "POST" and path == "/v3/deploy":
                self.body = copy.deepcopy(a[0]) if a else copy.deepcopy(k.get("body"))
            answer = original(method, path, *a, **k)
            if method == "POST" and path == "/v3/deploy":
                self.raw = json.loads(json.dumps(answer))
            return answer

        tr.request = request

    def deploy(self, *resources, **kw):
        self.body = self.raw = None
        w0, t0 = time.time(), time.monotonic()
        d = self.c.deploy(*resources, **kw)
        t1, w1 = time.monotonic(), time.time()
        return d, self.raw, self.body, t0, t1, w0, w1


def all_events(c) -> list[int]:
    return [e["id"] for e in c._transport.paginate("/v3/events", query=[("cursor", 0)])]


def world(c, exclude: str) -> dict:
    """Everything the seed must leave alone: every other app, its history ids, every job, the old event ids."""
    apps = {a.id: (a.to_dict(), a.version) for a in c.apps.list() if a.id != exclude}
    return {
        "apps": apps,
        "history": {i: [h.id for h in c.apps.history(i)] for i in sorted(apps)},
        "jobs": {j.id: (j.to_dict(), j.version, j.incarnation) for j in c.jobs.list()},
        "events": all_events(c),
    }


def world_diff(before: dict, after: dict) -> str:
    out = []
    for k in ("apps", "history", "jobs"):
        for i in sorted(set(before[k]) | set(after[k])):
            if before[k].get(i) != after[k].get(i):
                out.append(f"{k}[{i}] changed")
    if not set(before["events"]) <= set(after["events"]):
        out.append("an old event is gone")
    return "; ".join(out[:5])


def make_decls(s: int, rnd: random.Random, secret_name: str, app_id: str):
    """The 5 declarations of seed ``s``."""
    decls = []
    for i in range(1, 6):
        env = {"SEED": str(s), "STEP": str(i), "S": Secret(secret_name)}
        for n in range(rnd.randint(0, 2)):
            env[f"X{n}"] = "v%08x" % rnd.getrandbits(32)
        decls.append(App(
            app_id, image=FIX,
            command=["sh", "-c", f"echo mark{i}; sleep 5; echo ok > /tmp/ok; exec httpd -f -p 8080 -h /tmp"],
            port=8080, health="/ok", env=env,
            labels={"step": str(i), "k": "t%08x" % rnd.getrandbits(32)},
            scale=rnd.choice([1, 2]), reserved_cpu=rnd.choice([0.05, 0.1]),
            reserved_memory=rnd.choice(["16Mi", "24Mi", "32Mi"]), stop_timeout="1s"))
    return decls


def wait_ready(c, app_id: str, seconds: int = 120):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        st = c.apps.status(app_id)
        if st.state == "ready" and st.ready_pods == st.desired_pods and st.desired_pods > 0:
            return time.monotonic()
        time.sleep(0.5)
    return None


def wait_gone(c, app_id: str, seconds: int = 120) -> bool:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        try:
            if not c.apps.pods(app_id):
                return True
        except nca.errors.NotFoundError:
            return True
        time.sleep(2)
    return False


def run_seed(s: int, cls: dict, admin, rows: list) -> None:
    rnd = random.Random(s)
    app_id = f"{TAG}-s{s:02d}"
    secret_name = app_id
    marker = os.urandom(12).hex()  # a value of its own for this seed; it is searched for, never printed
    ctrl = [rnd.choice(CTRL) for _ in range(5)]
    pauses = [rnd.randint(0, 300) / 1000 for _ in range(5)]
    decls = make_decls(s, rnd, secret_name, app_id)
    say(f"== seed {s}: app {app_id}, controllers {ctrl}; load {load()}")
    row: dict = {"seed": s, "app": app_id, "controllers": ctrl, "pauses_s": pauses, "load_start": load(),
                 "uptime_start": uptime_text()}
    pre = f"seed {s}"
    c0 = cls["m1"].c
    st0 = c0.status()
    row["leader_start"] = f"m{int(st0.leader_id, 16)}" if st0.leader_id else None
    expect(st0.quorum_available and len(st0.voter_ids) == 3 and st0.leader_id is not None,
           f"{pre} cluster: 3 voters, quorum {st0.quorum_available}, leader {row['leader_start']}", "cluster")
    docs = [d.to_dict() for d in decls]
    expect(len({js(d) for d in docs}) == 5, f"{pre} fixture: the 5 declarations are pairwise different as JSON", "fixture")
    c0.secrets.set(secret_name, marker)
    try:
        c0.apps.get(app_id)
        expect(False, f"{pre} fixture: the app id is new", "fixture")
    except nca.errors.NotFoundError:
        pass
    before = world(c0, app_id)
    r_before = c0.status().revision
    row["r_before"] = r_before

    # preview of D1 (commits nothing)
    prev = cls[ctrl[0]].c.deploy(decls[0], dry_run=True)
    r_after_prev = cls[ctrl[0]].c.status().revision
    preview_pins = {w: dict(m) for w, m in prev.resolved_images.items()}
    expect(r_after_prev == r_before, f"{pre} fixture: the preview of D1 commits nothing (revision {r_before} -> {r_after_prev})", "fixture")

    revs, raws, bodies, ids_secret_text = [], [], [], []
    durations, not_ready_bad, list_bad, hist_bad, spec_bad, created_bad = [], [], [], [], [], []
    ans_bad, rev_bad, secret_bad, digest_bad, time_bad = [], [], [], [], []
    calls = []
    t_last = None
    for i in range(5):
        cl = cls[ctrl[i]]
        time.sleep(pauses[i])
        rb = cl.c.status().revision
        d, raw, body, t0, t1, w0, w1 = cl.deploy(decls[i])
        dur = t1 - t0
        durations.append(round(dur, 4))
        revs.append(d.revision)
        raws.append(raw)
        bodies.append(body)
        t_last = t1
        # the answer
        want_action = "created" if i == 0 else "updated"
        bad = []
        if d.action != want_action:
            bad.append(f"call {i + 1}: action {d.action} (want {want_action})")
        if not d.changes:
            bad.append(f"call {i + 1}: no changes")
        if raw is None or any(getattr(d, f) != raw.get(f) for f in ("id", "kind", "resource_id", "app_id", "revision", "action")):
            bad.append(f"call {i + 1}: object and raw answer differ")
        if d.resource_id not in (app_id, f"app/{app_id}"):  # 1.2.2 names an app resource "app/<id>"
            bad.append(f"call {i + 1}: names {d.resource_id}/{d.app_id}")
        ans_bad += bad
        # revision: one above the one before the call
        if d.revision != rb + 1 or (raw or {}).get("revision") != rb + 1:
            rev_bad.append(f"call {i + 1}: revision {d.revision} raw {(raw or {}).get('revision')}, read before {rb} (want {rb + 1})")
        # reads right after the return: not ready
        dst = d.status()
        ast = cl.c.apps.status(app_id)
        pods = cl.c.apps.pods(app_id)
        ready_new = [p.id for p in pods if p.generation == ast.generation and p.ready]
        if dst.state == "ready" or ready_new:
            not_ready_bad.append(f"call {i + 1}: deployment {dst.state}, ready pods of the new generation {ready_new}")
        # status revision after
        rev_after = cl.c.status().revision
        if rev_after != d.revision:
            rev_bad.append(f"call {i + 1}: status revision {rev_after} after the call (returned {d.revision})")
        # history
        hist = cl.c.apps.history(app_id)
        want_ids = list(reversed(revs))
        if [h.id for h in hist] != want_ids or any(h.kind != "app" or h.resource_id != app_id for h in hist):
            hist_bad.append(f"call {i + 1}: history ids {[h.id for h in hist]} (want {want_ids})")
        for k, h in enumerate(hist):
            n = len(hist) - 1 - k  # index of the declaration this entry should hold
            if n < len(bodies) and (bodies[n] is None or js(h.spec) != js(bodies[n]["resources"][0]["spec"]) or js(h.spec) != js(docs[n])):
                spec_bad.append(f"call {i + 1}: entry {h.id} spec differs from D{n + 1}")
        if any(hist[k].created_at < hist[k + 1].created_at for k in range(len(hist) - 1)):
            created_bad.append(f"call {i + 1}: created_at increases toward the oldest: {[h.created_at.isoformat() for h in hist]}")
        head_ms = hist[0].created_at.timestamp() if hist else 0
        if not (w0 - 0.005 <= head_ms <= w1 + 0.005):
            created_bad.append(f"call {i + 1}: newest created_at {head_ms - w0:+.3f} s from the call start, call took {w1 - w0:.3f} s")
        # digests and secrets
        pin = hist[0].resolved_images.get(FIX) if hist else None
        for h in hist:
            if not h.resolved_images.get(FIX) or not DIGEST.search(h.resolved_images[FIX]) or h.resolved_images != hist[0].resolved_images:
                digest_bad.append(f"call {i + 1}: entry {h.id} resolved_images {h.resolved_images}")
            if h.spec.get("env", {}).get("S") != {"secret": secret_name}:
                secret_bad.append(f"call {i + 1}: entry {h.id} env S is {h.spec.get('env', {}).get('S')}")
        text = js([h.spec for h in hist]) + js([h.resolved_images for h in hist]) + js(raws) + js([[c.diff for c in d.changes]])
        if marker in text:
            secret_bad.append(f"call {i + 1}: the secret value occurs in a history entry, answer or diff")
        # the apps list
        lst = [a for a in cl.c.apps.list() if a.id == app_id]
        if len(lst) != 1:
            list_bad.append(f"call {i + 1}: {len(lst)} entries in apps.list")
        else:
            a = lst[0]
            if js(a.to_dict()) != js(docs[i]):
                list_bad.append(f"call {i + 1}: listed spec differs from D{i + 1}")
            listed = a.to_dict()
            for f in ("env", "labels", "scale", "reserved_cpu", "reserved_memory", "command", "image", "health", "port", "stop_timeout"):
                if js(listed.get(f)) != js(docs[i].get(f)):
                    list_bad.append(f"call {i + 1}: listed {f} differs")
        if dur >= 5.0:
            time_bad.append(f"call {i + 1}: {dur:.3f} s")
        calls.append({"call": i + 1, "via": ctrl[i], "action": d.action, "revision": d.revision, "rev_before": rb,
                      "seconds": round(dur, 4), "load": load(), "created_at": hist[0].created_at.isoformat() if hist else None,
                      "deployment_state_after": dst.state, "generation": ast.generation, "ready_pods": ast.ready_pods,
                      "desired_pods": ast.desired_pods, "history_ids": [h.id for h in hist]})
        say(f"     call {i + 1} via {ctrl[i]}: {d.action} revision {d.revision} (before {rb}) in {dur * 1000:.0f} ms, "
            f"deployment {dst.state}, history {[h.id for h in hist]}; load {load()}")

    consecutive = all(revs[k + 1] == revs[k] + 1 for k in range(4)) and revs[0] == r_before + 1
    expect(consecutive and not rev_bad, f"{pre} E3 the 5 returned revisions {revs} are consecutive, the first one above {r_before}, each one above the one read before the call{'; ' + str(rev_bad[:3]) if rev_bad else ''}", "E3 consecutive revisions")
    expect(not ans_bad, f"{pre} E2 each answer: created then 4 updated, with changes, object equals raw answer{'; ' + str(ans_bad[:3]) if ans_bad else ''}", "E2 answers")
    expect(not hist_bad, f"{pre} E4 history gains exactly one entry per call, ids newest first equal the returned revisions{'; ' + str(hist_bad[:3]) if hist_bad else ''}", "E4 history entries")
    expect(not spec_bad, f"{pre} E5 every history spec equals the deployed document as JSON, at every read{'; ' + str(spec_bad[:3]) if spec_bad else ''}", "E5 history spec")
    expect(not created_bad, f"{pre} E6 created_at never increases toward the oldest and the newest lies in its call{'; ' + str(created_bad[:3]) if created_bad else ''}", "E6 created_at")
    expect(not time_bad, f"{pre} E9 every call returned in under 5 s: {durations}{'; ' + str(time_bad) if time_bad else ''}", "E9 under 5 s")
    expect(not not_ready_bad, f"{pre} E10 right after each return the deployment is not ready and no pod of the new generation is{'; ' + str(not_ready_bad[:3]) if not_ready_bad else ''}", "E10 before ready")
    expect(not list_bad, f"{pre} E11 after each call apps.list holds the app with the declared values{'; ' + str(list_bad[:3]) if list_bad else ''}", "E11 apps list")
    expect(not secret_bad, f"{pre} E8 history keeps the secret reference and never the value{'; ' + str(secret_bad[:3]) if secret_bad else ''}", "E8 secret references")
    pin_ok = False
    try:
        pin_ok = len(preview_pins) == 1 and list(preview_pins.values())[0].get(FIX) == (cls[ctrl[4]].c.apps.history(app_id)[0].resolved_images.get(FIX))
    except Exception:
        pin_ok = False
    expect(not digest_bad and pin_ok, f"{pre} E7 resolved_images digest of the fixture image in every entry, equal in all 5 and to the preview's pin{'; ' + str(digest_bad[:2]) if digest_bad else ''}{'' if pin_ok else '; preview pins ' + str(preview_pins)}", "E7 resolved digests")

    # not ready: the 5th call's pods become ready 5 s or more after the return (polled at once, every 0.5 s)
    t_ready = wait_ready(cls[ctrl[4]].c, app_id)
    delay = None if t_ready is None else t_ready - t_last
    row["ready_after_return_s"] = None if delay is None else round(delay, 3)
    expect(delay is not None and delay >= 4.5,
           f"{pre} E10b the app is ready {'never' if delay is None else f'{delay:.2f} s'} after the return of the 5th call (needs 4.5 s or more)", "E10 before ready")

    # after the 5th call: through each controller
    views = {}
    for m in CTRL:
        c = cls[m].c
        views[m] = {"history": [(h.id, h.created_at.isoformat(), js(h.spec), js(h.resolved_images)) for h in c.apps.history(app_id)],
                    "list": js([a.to_dict() for a in c.apps.list() if a.id == app_id]),
                    "revision": c.status().revision}
    same = all(views[m] == views["m1"] for m in CTRL)
    expect(same and views["m1"]["list"] == js([docs[4]]) and views["m1"]["revision"] == revs[4],
           f"{pre} E11b after the 5th call the history, the list and the revision read through m1, m2 and m4 are equal and the list holds D5 (revision {[views[m]['revision'] for m in CTRL]})", "E11 apps list")

    after = world(c0, app_id)
    diff = world_diff(before, after)
    expect(not diff, f"{pre} E12 other apps, their histories, jobs and old events untouched{': ' + diff if diff else ''}", "E12 others untouched")
    st1 = c0.status()
    row["leader_end"] = f"m{int(st1.leader_id, 16)}" if st1.leader_id else None
    row.update({"revisions": revs, "durations_s": durations, "calls": calls, "load_end": load(), "uptime_end": uptime_text(),
                "history_final": [(h.id, h.created_at.isoformat()) for h in c0.apps.history(app_id)]})
    rows.append(row)
    # clean up (outside the counted window)
    try:
        c0.apps.remove(app_id)
        wait_gone(c0, app_id)
        c0.secrets.remove(secret_name)
    except Exception as e:  # noqa: BLE001
        say(f"     cleanup of {app_id}: {type(e).__name__}: {e}")


def main() -> int:
    say(f"COR-029 check; tag {TAG}, seeds {SEEDS}; python {sys.version.split()[0]}; uptime: {uptime_text()}")
    cls = {m: Cl(m) for m in CTRL}
    admin = cls["m1"]
    c = admin.c
    st = c.status()
    expect(st.quorum_available and len(st.voter_ids) == 3 and st.machine_count == 4,
           f"cluster: 3 voters {st.voter_ids}, quorum {st.quorum_available}, {st.machine_count} machines, leader {st.leader_id}", "cluster")
    # bystanders: an app at scale 0 and a manual job
    c.deploy(App(f"{TAG}-by", image=FIX, command=["sh", "-c", "sleep 3600"], port=None, scale=0, reserved_cpu=0.05,
                 reserved_memory="16Mi", stop_timeout="1s"))
    c.deploy(Job(f"{TAG}-byj", image=FIX, command=["true"], reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s"))
    rows: list = []
    for s in SEEDS:
        try:
            run_seed(s, cls, admin, rows)
        except Exception as e:  # noqa: BLE001
            expect(False, f"seed {s} aborted with {type(e).__name__}: {str(e)[:300]}", "harness")
            try:
                c.apps.remove(f"{TAG}-s{s:02d}")
            except Exception:  # noqa: BLE001
                pass
    with open(OUT / "seeds.jsonl", "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    summary = {"seeds": SEEDS, "expectations": NEXP[0], "failed": len(FAILS), "by_category": {k: {"ok": v[0], "fail": v[1]} for k, v in sorted(BY_CAT.items())},
               "calls": sum(len(r["calls"]) for r in rows), "max_call_seconds": max((max(r["durations_s"]) for r in rows), default=None),
               "min_ready_after_return_s": min((r["ready_after_return_s"] for r in rows if r.get("ready_after_return_s") is not None), default=None)}
    with open(OUT / "summary.json", "w") as f:
        json.dump(summary, f, indent=1)
    say("SUMMARY " + json.dumps(summary))
    for what in FAILS[:40]:
        say("FAILED " + what)
    for m in CTRL:
        cls[m].c.close()
    say(f"{NEXP[0]} expectations, {len(FAILS)} failed; uptime: {uptime_text()}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
