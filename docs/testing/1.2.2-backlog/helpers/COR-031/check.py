#!/usr/bin/env python3
"""COR-031: app history is append-only. Run on the WSL host (or a runner) against a live cluster.

    python3 check.py OUT_DIR          (LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH=sdk/python/src)

SEEDS (default "1-100") selects the seeds, OPS (default 50) the operations per seed, CAP=0 skips the observation
of the 100 revision cap. Expectations: expectations.md, written before the first counted run. The admin key is read
from the fixture's file and is never printed.
"""

import collections
import gzip
import json
import os
import random
import subprocess
import sys
import time
from collections.abc import Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared"))
import live  # noqa: E402

from nabedra_container_apps import (  # noqa: E402
    App,
    Cluster,
    ConflictError,
    NotFoundError,
    TransportError,
    UnavailableError,
)

OUT = Path(sys.argv[1])
CONTROLLERS = ["m1", "m2", "m4"]
FIRST, LAST = (int(x) for x in os.environ.get("SEEDS", "1-100").split("-"))
SEEDS = range(FIRST, LAST + 1)
OPS = int(os.environ.get("OPS", "50"))
CAP = os.environ.get("CAP", "1") == "1"
WEIGHTS = {"deploy": 4, "unchanged": 2, "scale": 2, "rollback": 3, "start": 1, "stop": 1,
           "restart": 1, "backup": 1, "leader": 1}
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
COMMAND = ["sh", "-c", "trap 'exit 0' TERM INT; while :; do sleep 1 & wait $!; done"]

CLIENTS = {m: Cluster(f"https://{live.ip_of(m)}:{live.ADMIN_PORT}", api_key=live.api_key(), timeout="10s")
           for m in CONTROLLERS}

up = set(CONTROLLERS)
pending = None          # the controller started again after a leader change, until it answers
retries = collections.Counter()
violations = collections.defaultdict(list)   # check name -> [detail]
counts = collections.Counter()
top_id = 0
seen_ids = set()
OUT.mkdir(parents=True, exist_ok=True)
RAW = gzip.open(OUT / "ops.jsonl.gz", "wt")


def say(text):
    print(f"[{time.strftime('%H:%M:%S')}] {text}", flush=True)


def load():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def raw(**row):
    RAW.write(json.dumps(row, sort_keys=True) + "\n")


def bad(check, **detail):
    violations[check].append(detail)
    if len(violations[check]) <= 5:
        say(f"violation of {check}: {json.dumps(detail, sort_keys=True)[:600]}")


def plain(value):
    if isinstance(value, Mapping):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


def with_retry(fn, machine=None):
    """``fn(machine)``; a 503 without a leader or a refused connection is sent again for up to 30 s."""
    deadline = time.monotonic() + 30
    while True:
        m = machine or CHOICE.choice(sorted(up))
        try:
            return fn(m), m
        except (UnavailableError, TransportError) as e:
            if time.monotonic() >= deadline:
                raise
            retries[type(e).__name__] += 1
            raw(retry=type(e).__name__, machine=m, message=str(e)[:200])
            time.sleep(0.2)


def read(app_id):
    """The history of one app, oldest first; empty for an app that is not there (before its first deploy; after
    it, an empty read is a violation of **prefix**)."""
    try:
        revisions, _ = with_retry(lambda m: CLIENTS[m].apps.history(app_id))
    except NotFoundError:
        revisions = []
    counts["reads"] += 1
    return entries_of(revisions)


def entries_of(revisions):
    return [{"id": r.id, "kind": r.kind, "resource_id": r.resource_id, "created_at": r.created_at.isoformat(),
             "spec": plain(r.spec), "resolved_images": dict(r.resolved_images)} for r in reversed(revisions)]


def declaration(app_id, value, scale):
    return App(app_id, image=IMAGE, command=COMMAND, env={"V": value}, scale=scale, port=None,
               reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="5s")


def leader_seen_by(m):
    leader = CLIENTS[m].status().leader_id
    return None if not leader else f"m{int(leader)}"


def all_three(seconds=60):
    """Waits until all three controllers answer and name the same leader; returns it."""
    global pending
    deadline = time.monotonic() + seconds
    while True:
        try:
            named = {leader_seen_by(m) for m in CONTROLLERS}
            if len(named) == 1 and None not in named:
                up.update(CONTROLLERS)
                pending = None
                return named.pop()
        except (UnavailableError, TransportError):
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError("the three controllers do not agree on a leader")
        time.sleep(0.2)


def poll_pending():
    global pending
    if pending:
        try:
            if leader_seen_by(pending):
                up.add(pending)
                pending = None
        except (UnavailableError, TransportError):
            pass


def change_leader(how):
    global pending
    old = all_three()
    t0 = time.monotonic()
    if how == "stop":
        live.mx(old, "systemctl", "stop", "nca")
    else:
        # SIGKILL, then stop the unit so that its automatic restart does not run before the election.
        live.mx(old, "sh", "-c", "systemctl kill --signal=SIGKILL nca && systemctl stop nca")
    up.discard(old)
    new = None
    while time.monotonic() - t0 < 60:
        try:
            named = leader_seen_by(sorted(up)[0])
            if named and named != old:
                new = named
                break
        except (UnavailableError, TransportError):
            pass
        time.sleep(0.1)
    elected = time.monotonic() - t0
    live.mx(old, "systemctl", "start", "--no-block", "nca")
    pending = old
    counts[f"leader_{how}"] += 1
    if not new:
        bad("leader", old=old, how=how, seconds=round(elected, 2))
    return {"how": how, "old": old, "new": new, "seconds": round(elected, 2)}


def backup(m):
    path = "/root/c31-backup.db"
    script = f"nca cluster backup --out {path} >/dev/null && test -s {path}; rc=$?; rm -f {path}; exit $rc"
    deadline = time.monotonic() + 30
    while True:
        r = subprocess.run(["docker", "exec", live.container(m), "sh", "-c", script],
                           capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            counts["backups"] += 1
            return
        if time.monotonic() >= deadline or "unavailable" not in r.stderr:
            raise RuntimeError(f"backup on {m} exited {r.returncode}: {r.stderr.strip()[:300]}")
        retries["backup"] += 1
        time.sleep(0.5)


def settle(seed, n, op, target, reads, new_reads, expect_new, answer):
    """Compares the reads of the three apps before and after one operation. ``expect_new`` is the number of
    entries the target must gain (``None``: not determined because the operation failed)."""
    global top_id
    ids_new = {}
    for app_id, before in reads.items():
        after = new_reads[app_id]
        if after[:len(before)] != before:
            lost = [e["id"] for e in before if e not in after]
            bad("prefix", seed=seed, n=n, op=op, app=app_id, before=[e["id"] for e in before],
                after=[e["id"] for e in after], lost_or_changed=lost)
        before_ids = {e["id"] for e in before}
        added = [e for e in after if e["id"] not in before_ids]
        for e in added:
            if e["id"] <= top_id or e["id"] in seen_ids:
                bad("ids", seed=seed, n=n, op=op, app=app_id, id=e["id"], largest_before=top_id)
            top_id = max(top_id, e["id"])
            seen_ids.add(e["id"])
        ids_new[app_id] = [e["id"] for e in added]
        want = expect_new if app_id == target else 0
        if want is not None and len(added) != want:
            bad("count", seed=seed, n=n, op=op, app=app_id, expected=want, got=[e["id"] for e in added])
    if expect_new == 1 and len(ids_new.get(target, [])) == 1 and answer is not None:
        if ids_new[target][0] != answer:
            bad("content", seed=seed, n=n, op=op, what="id differs from the answer", id=ids_new[target][0],
                answer=answer)
    return {a: i for a, i in ids_new.items() if i}


def run_seed(seed):
    rng = random.Random(f"COR-031/ops/{seed}")
    apps = [f"c31-s{seed:03d}-{x}" for x in "abc"]
    state = {}          # app -> (env value, scale, stopped)
    reads = {a: [] for a in apps}
    serial = 0
    for a in apps:
        serial += 1
        value = f"{seed}.{serial}"
        dep, _ = with_retry(lambda m, a=a, value=value: CLIENTS[m].deploy(declaration(a, value, 1)))
        new_reads = {x: read(x) for x in apps}
        settle(seed, 0, "create", a, reads, new_reads, 1, dep.revision)
        reads = new_reads
        state[a] = (value, 1, False)

    kinds = list(WEIGHTS)
    for n in range(1, OPS + 1):
        op = rng.choices(kinds, weights=[WEIGHTS[k] for k in kinds])[0]
        a = rng.choice(apps)
        value, scale, stopped = state[a]
        row = {"seed": seed, "n": n, "op": op, "app": a}
        expect, answer, target_entry, sent = 0, None, None, None
        poll_pending()
        t0 = time.monotonic()
        try:
            if op in ("deploy", "unchanged", "scale"):
                if op == "deploy":
                    serial += 1
                    value = f"{seed}.{serial}"
                    expect = 1
                elif op == "scale":
                    scale = rng.choice([s for s in (0, 1, 2) if s != scale])
                    expect = 1
                sent = (value, scale)
                dep, m = with_retry(lambda m: CLIENTS[m].deploy(declaration(a, value, scale)))
                row.update(machine=m, value=value, scale=scale, action=dep.action)
                answer = dep.revision
                state[a] = (value, scale, stopped)
            elif op == "rollback":
                target_entry = rng.choice(reads[a])
                current = reads[a][-1]
                same = (target_entry["spec"], target_entry["resolved_images"]) == (
                    current["spec"], current["resolved_images"])
                expect = 0 if same else 1
                counts["rollback_to_current" if same else "rollback_to_another"] += 1
                dep, m = with_retry(lambda m: CLIENTS[m].apps.rollback(a, target_entry["id"]))
                row.update(machine=m, target=target_entry["id"], same_as_current=same, action=dep.action)
                answer = None if same else dep.revision
                value, scale = target_entry["spec"]["env"]["V"], target_entry["spec"]["scale"]
                state[a] = (value, scale, stopped)
            elif op in ("start", "stop"):
                _, m = with_retry(lambda m: getattr(CLIENTS[m].apps, op)(a))
                row.update(machine=m)
                state[a] = (value, scale, op == "stop")
            elif op == "restart":
                try:
                    dep, m = with_retry(lambda m: CLIENTS[m].apps.restart(a))
                    row.update(machine=m, action=dep.action)
                    counts["restart_done"] += 1
                    if stopped:
                        bad("ran", seed=seed, n=n, what="restart of a stopped app was accepted", app=a)
                except ConflictError as e:
                    row.update(refused=str(e)[:200])
                    counts["restart_refused_stopped"] += 1
                    if not (stopped and "stopped" in str(e)):
                        bad("ran", seed=seed, n=n, what="restart refused", app=a, error=str(e)[:200])
            elif op == "backup":
                m = CHOICE.choice(sorted(up))
                backup(m)
                row.update(machine=m)
            else:
                row.update(change_leader(rng.choice(["stop", "kill"])))
        except Exception as e:  # noqa: BLE001 - recorded, the sequence goes on
            expect = None
            row.update(error=f"{type(e).__name__}: {e}"[:400])
            bad("ran", seed=seed, n=n, op=op, app=a, error=row["error"])
        row["ms"] = round((time.monotonic() - t0) * 1000)
        counts[f"op_{op}"] += 1
        counts["ops"] += 1
        new_reads = {x: read(x) for x in apps}
        row["new"] = settle(seed, n, op, a, reads, new_reads, expect, answer)
        if expect == 1 and row["new"].get(a):
            entry = next(e for e in new_reads[a] if e["id"] == row["new"][a][0])
            if target_entry is not None:
                if (entry["spec"], entry["resolved_images"]) != (target_entry["spec"],
                                                                 target_entry["resolved_images"]):
                    bad("content", seed=seed, n=n, op=op, app=a, what="rollback entry differs from its target",
                        id=entry["id"], target=target_entry["id"])
            elif sent is not None and (entry["spec"]["env"]["V"], entry["spec"]["scale"]) != sent:
                bad("content", seed=seed, n=n, op=op, app=a, what="entry differs from what was sent",
                    id=entry["id"], sent=sent, stored=[entry["spec"]["env"]["V"], entry["spec"]["scale"]])
        reads = new_reads
        raw(**row)

    for a in apps:
        with_retry(lambda m, a=a: CLIENTS[m].apps.stop(a))
    new_reads = {x: read(x) for x in apps}
    settle(seed, OPS + 1, "stop at the end", apps[0], reads, new_reads, 0, None)
    return new_reads


def later(final):
    """Every app read again from each controller, after one more leader change."""
    change_leader("stop")
    all_three()
    compared = 0
    for m in CONTROLLERS:
        for app_id, expected in final.items():
            revisions, _ = with_retry(lambda m, app_id=app_id: CLIENTS[m].apps.history(app_id), machine=m)
            got = entries_of(revisions)
            compared += 1
            if got != expected:
                bad("later", controller=m, app=app_id, expected=[e["id"] for e in expected],
                    got=[e["id"] for e in got])
    return compared


def cap():
    """Outside the pass criteria: what is left of 101 changing deploys of one app."""
    app_id = "c31-cap"
    revisions = []
    for i in range(1, 102):
        dep, _ = with_retry(lambda m, i=i: CLIENTS[m].deploy(declaration(app_id, f"cap.{i}", 0)))
        revisions.append(dep.revision)
    history = read(app_id)
    values = [e["spec"]["env"]["V"] for e in history]
    say(f"OBSERVE cap: deploys=101 distinct_revisions={len(set(revisions))} entries_read={len(history)} "
        f"first_revision={revisions[0]} first_revision_listed={revisions[0] in [e['id'] for e in history]} "
        f"oldest_entry_listed={values[0] if values else None} newest={values[-1] if values else None}")
    return {"deploys": 101, "entries_read": len(history), "first_revision": revisions[0],
            "first_revision_listed": revisions[0] in [e["id"] for e in history],
            "oldest_value_listed": values[0] if values else None}


CHOICE = random.Random(f"COR-031/controllers/{FIRST}-{LAST}")


def main():
    start = time.monotonic()
    say(f"seeds {FIRST}-{LAST}, {OPS} operations each, leader {all_three()}; load {load()}")
    final, seeds_done = {}, []
    for seed in SEEDS:
        t0 = time.monotonic()
        final.update(run_seed(seed))
        seeds_done.append(seed)
        entries = sum(len(final[f"c31-s{seed:03d}-{x}"]) for x in "abc")
        say(f"seed {seed}: {entries} revisions in 3 apps, {time.monotonic() - t0:.1f} s; violations so far "
            f"{ {k: len(v) for k, v in violations.items()} }; load {load()}")
    compared = later(final)
    all_three()
    with gzip.open(OUT / "histories.jsonl.gz", "wt") as f:
        for app_id, entries in final.items():
            f.write(json.dumps({"app": app_id, "history": [[e["id"], e["created_at"], e["spec"]["env"]["V"],
                                                            e["spec"]["scale"]] for e in entries]}) + "\n")

    seeds_bad = sorted({d["seed"] for d in violations["prefix"]})
    entries = sum(len(h) for h in final.values())
    results = {
        "prefix": f"{counts['reads']} reads; seeds with a read that is not a prefix of the next: "
                  f"{len(seeds_bad)} of {len(seeds_done)} {seeds_bad[:20]}; violations {len(violations['prefix'])}",
        "ids": f"{len(seen_ids)} revision ids, largest {top_id}; violations {len(violations['ids'])}",
        "count": f"{counts['ops']} operations; violations {len(violations['count'])}",
        "content": f"violations {len(violations['content'])}",
        "later": f"{compared} reads of {len(final)} apps ({entries} revisions) from 3 controllers; "
                 f"violations {len(violations['later'])}",
        "ran": f"{len(seeds_done)} seeds, {counts['ops']} of {len(SEEDS) * OPS} operations; "
               f"violations {len(violations['ran'])}",
        "leader": f"{counts['leader_stop'] + counts['leader_kill']} leader changes ({counts['leader_stop']} stop, "
                  f"{counts['leader_kill']} SIGKILL); without another leader {len(violations['leader'])}",
    }
    failed = []
    for name, text in results.items():
        ok = not violations[name] and (name != "ran" or counts["ops"] == len(SEEDS) * OPS)
        if not ok:
            failed.append(name)
        say(f"CHECK {name} {'PASS' if ok else 'FAIL'}: {text}")
    say(f"SUMMARY operations: { {k[3:]: v for k, v in sorted(counts.items()) if k.startswith('op_')} }")
    say(f"SUMMARY rollbacks to another declaration {counts['rollback_to_another']}, to the current one "
        f"{counts['rollback_to_current']}; restarts done {counts['restart_done']}, refused as stopped "
        f"{counts['restart_refused_stopped']}; backups {counts['backups']}; retries {dict(retries)}")
    say(f"SUMMARY {time.monotonic() - start:.0f} s; load {load()}; failed checks {failed}")
    observed_cap = None
    if CAP:
        try:
            observed_cap = cap()
        except Exception as e:  # noqa: BLE001 - an observation, it changes no check
            say(f"OBSERVE cap: not observed, {type(e).__name__}: {e}"[:400])
    (OUT / "summary.json").write_text(json.dumps({
        "seeds": [FIRST, LAST], "ops_per_seed": OPS, "counts": counts, "retries": retries,
        "results": results, "failed": failed, "seconds": round(time.monotonic() - start),
        "cap": observed_cap,
        "violations": {k: v[:50] for k, v in violations.items()},
    }, indent=1, sort_keys=True))
    RAW.close()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
