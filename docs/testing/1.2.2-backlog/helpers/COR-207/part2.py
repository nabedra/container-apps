#!/usr/bin/env python3
"""COR-207 part 2 (E2), one order on one fresh cluster, and the comparison of the five.

    part2.py run --k K --out DIR        K = 1..5: deploy the batch of 10 in order K on this (fresh) cluster; writes DIR/order-K.json
    part2.py compare --out DIR          read DIR/order-1..5.json and judge E2.2 to E2.4 (and E2.1 per file)
"""
from __future__ import annotations

import argparse
import json
import random
import time
import traceback
from pathlib import Path

import lib
from lib import CTRL, say

ENTRY = ["m1", "m2", "m4", "m1", "m2"]
IDS = [f"c207-o-a{i}" for i in range(10)]


def spec(i: int):
    return lib.simple_app(IDS[i], command=["sleep", str(3600 + i)], env={"K": str(i)}, labels={"i": str(i), "c207": "p2"},
                          reserved_cpu=round(0.05 + 0.01 * i, 3), reserved_memory="32Mi")


def order_of(k: int) -> list[int]:
    """The order of the 10 apps for run k (1..5): a shuffle of 0..9 from Random(2070 + k), redrawn only when equal to the sorted
    order or to the order of an earlier run."""
    rng = random.Random(2070 + k)
    earlier = [order_of(j) for j in range(1, k)]
    while True:
        o = list(range(10))
        rng.shuffle(o)
        if o != sorted(o) and o not in earlier:
            return o


def run(k: int, out: Path) -> int:
    lib.open_log(out / f"part2-{k}.log")
    say(f"COR-207 part 2, order {k}; {lib.uptime()}")
    rec: dict = {"k": k, "seed": 2070 + k, "entry": ENTRY[k - 1], "order": order_of(k), "uptime_start": lib.uptime()}
    rc = 2
    try:
        CL = lib.clients()
        leader, leader_id = lib.leader_of(CL)
        LC = CL[leader]
        rec["leader"] = leader
        rec["fresh"] = {"revision": LC.status().revision, "apps": len(LC.apps.list())}
        lib.chk("E2.0", rec["fresh"] == {"revision": 0, "apps": 0}, f"fresh cluster: {rec['fresh']}", k)
        t0 = time.time()
        dep = CL[rec["entry"]].deploy(*[spec(i) for i in rec["order"]])
        rec["call_ms"] = round((time.time() - t0) * 1000, 1)
        rec["receipt"] = {"id": dep.id, "kind": dep.kind, "resource_id": dep.resource_id, "action": dep.action,
                          "revision": dep.revision, "changes_in_answer_order": [lib.change_dict(c) for c in dep.changes]}
        lib.settle(lambda: all(CL[m].status().revision == 1 for m in CTRL), 5)
        rec["revisions"] = {m: CL[m].status().revision for m in CTRL}
        rec["specs"], rec["raw"] = {}, {}
        for i in IDS:
            got = LC.apps.get(i)
            rec["specs"][i] = {"spec": got.to_dict(), "version": got.version}
            st, body = lib.raw(leader, "GET", f"/v3/apps/{i}")
            rec["raw"][i] = body if st == 200 else {"status": st}
        lib.chk("E2.1", dep.kind == "batch" and dep.action == "created" and dep.revision == 1 and len(dep.changes) == 10
                and all(c.action == "create" for c in dep.changes) and sorted(c.resource_id for c in dep.changes) == sorted(IDS)
                and set(rec["revisions"].values()) == {1},
                f"order {k} via {rec['entry']}: kind {dep.kind}, action {dep.action}, revision {dep.revision}, changes {len(dep.changes)}, "
                f"revisions at the controllers {rec['revisions']}", k)
        rc = 0
    except Exception:  # noqa: BLE001
        say("HARNESS fault: " + traceback.format_exc()[-1500:])
        rc = 2
    rec["uptime_end"] = lib.uptime()
    rec["checks"] = lib.CHECKS
    (out / f"order-{k}.json").write_text(json.dumps(rec, indent=1, default=str))
    say(f"order {k}: {json.dumps(rec.get('order'))} entry {rec.get('entry')}; checks {json.dumps(lib.per_expectation())}; exit {rc}")
    return rc


def strip(x, drop):
    if isinstance(x, dict):
        return {k: strip(v, drop) for k, v in x.items() if k not in drop}
    if isinstance(x, list):
        return [strip(v, drop) for v in x]
    return x


def compare(out: Path) -> int:
    lib.open_log(out / "part2-compare.log")
    recs = [json.loads((out / f"order-{k}.json").read_text()) for k in range(1, 6)]
    say(f"COR-207 part 2 comparison of {len(recs)} runs")
    orders = [tuple(r["order"]) for r in recs]
    lib.chk("E2.2", len(set(orders)) == 5, f"orders (indices of the apps in declaration order): {orders}")
    for r in recs:
        for c in r["checks"]:
            lib.chk(c["e"], c["ok"], c["text"], r["k"])
    specs = {r["k"]: lib.canon(r["specs"]) for r in recs}
    lib.chk("E2.3", len(set(specs.values())) == 1, f"specs and versions of the 10 apps equal in the 5 clusters: {len(set(specs.values())) == 1}")
    sets = {r["k"]: sorted(lib.canon(c) for c in r["receipt"]["changes_in_answer_order"]) for r in recs}
    lib.chk("E2.4", len({lib.canon(v) for v in sets.values()}) == 1,
            f"Change sets (10 changes each) equal in the 5 clusters: {len({lib.canon(v) for v in sets.values()}) == 1}")
    # reported
    seq = {r["k"]: [c["resource_id"] for c in r["receipt"]["changes_in_answer_order"]] for r in recs}
    say(f"reported: the list order of `changes` is equal in the 5 clusters: {len({lib.canon(v) for v in seq.values()}) == 1}; "
        f"first order {next(iter(seq.values()))}")
    say("reported: Deployment id/resource_id per cluster: " + json.dumps([[r["receipt"]["id"], r["receipt"]["resource_id"]] for r in recs]))
    raws = {r["k"]: lib.canon(r["raw"]) for r in recs}
    same_raw = len(set(raws.values())) == 1
    say(f"reported: raw GET /v3/apps/{{id}} bodies equal in the 5 clusters: {same_raw}")
    if not same_raw:
        base = recs[0]["raw"]
        diffs = set()
        for r in recs[1:]:
            for i in IDS:
                for k in set(base[i]) | set(r["raw"][i]):
                    if lib.canon(base[i].get(k)) != lib.canon(r["raw"][i].get(k)):
                        diffs.add(k)
        say(f"reported: members of the raw bodies that differ: {sorted(diffs)}")
    per = lib.per_expectation()
    say("---- summary (passed, failed) per expectation: " + json.dumps(per))
    failed = sorted(e for e, (_, f) in per.items() if f)
    say(f"failed expectations: {failed}")
    (out / "part2-compare.json").write_text(json.dumps({"summary": per, "failed": failed, "orders": orders}, indent=1))
    return 1 if failed else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["run", "compare"])
    ap.add_argument("--k", type=int)
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    return run(a.k, out) if a.what == "run" else compare(out)


if __name__ == "__main__":
    raise SystemExit(main())
