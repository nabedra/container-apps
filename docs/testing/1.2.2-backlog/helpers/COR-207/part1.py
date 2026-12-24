#!/usr/bin/env python3
"""COR-207 part 1 (E1): 20 batches of 10 new apps while 3 readers (one per controller) poll ``apps.list()`` every 10 ms.

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 -B part1.py --out DIR [--batches 20] [--control]

``--control`` is the same check on the mutant (it only changes the exit code: 0 when E1.3 and E1.4 failed in every batch).
Expectations: expectations.md (fixed before the run). Seed 207 draws the entry controller of each batch, the order of its apps
and X.
"""
from __future__ import annotations

import argparse
import json
import random
import statistics
import threading
import time
import traceback
from pathlib import Path

import lib
from lib import CTRL, MID, say

SEED = 207
BATCH_SIZE = 10
PERIOD = 0.010
VISIBLE_WITHIN = 5.0


class Phase:
    """What the main thread is doing, read by the readers when a read starts and when it ends."""

    def __init__(self) -> None:
        self.v: tuple = ("idle", 0)


class Reader(threading.Thread):
    def __init__(self, ctl: str, phase: Phase) -> None:
        super().__init__(daemon=True)
        self.ctl, self.phase = ctl, phase
        self.client = lib.mk(ctl)
        self.obs: list[tuple] = []  # (t0, t1, phase at start, phase at end, {batch: count}, others, error)
        self.stop = threading.Event()

    def run(self) -> None:
        while not self.stop.is_set():
            t0 = time.time()
            p0 = self.phase.v
            counts: dict[int, int] = {}
            others, err = 0, None
            try:
                for a in self.client.apps.list():
                    if a.id.startswith("c207-b"):
                        n = int(a.id[6:8])
                        counts[n] = counts.get(n, 0) + 1
                    else:
                        others += 1
            except Exception as e:  # noqa: BLE001
                err = repr(e)[:200]
            t1 = time.time()
            self.obs.append((t0, t1, p0, self.phase.v, counts, others, err))
            rest = PERIOD - (t1 - t0)
            if rest > 0:
                time.sleep(rest)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--batches", type=int, default=20)
    ap.add_argument("--control", action="store_true")
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lib.open_log(out / "check.log")
    rng = random.Random(SEED)
    data: dict = {"part": 1, "seed": SEED, "batches": [], "uptime_start": lib.uptime(), "load_start": lib.load()}
    say(f"COR-207 part 1, seed {SEED}, {a.batches} batches of {BATCH_SIZE}, control {a.control}; {data['uptime_start']}")
    rc = 2
    readers: list[Reader] = []
    try:
        CL = lib.clients()
        leader, leader_id = lib.leader_of(CL)
        LC = CL[leader]
        data["leader"], data["leader_id"] = leader, leader_id
        say(f"leader {leader} ({leader_id}); readers one per controller {CTRL}")
        phase = Phase()
        readers = [Reader(m, phase) for m in CTRL]
        for r in readers:
            r.start()
        time.sleep(0.5)
        for n in range(1, a.batches + 1):
            key = f"batch {n:02d}"
            ids = [f"c207-b{n:02d}-a{i}" for i in range(BATCH_SIZE)]
            order = ids[:]
            rng.shuffle(order)
            entry = rng.choice(CTRL)
            delay = rng.uniform(0.03, 0.06)
            role = "leader" if entry == leader else "follower"
            rec: dict = {"n": n, "ids": ids, "order": order, "entry": entry, "role": role, "delay": round(delay, 4),
                         "load_start": lib.load()}
            data["batches"].append(rec)
            R0 = LC.status().revision
            X0 = lib.raft_max_idx(leader)
            rec["R0"], rec["X0"] = R0, X0
            phase.v = ("deploy", n)
            time.sleep(delay)
            t_call = time.time()
            err = None
            dep = None
            try:
                dep = CL[entry].deploy(*[lib.simple_app(i, labels={"c207": "p1"}) for i in order])
            except Exception as e:  # noqa: BLE001
                err = repr(e)[:300]
            t_answer = time.time()
            rec.update({"t_call": t_call, "t_answer": t_answer, "call_ms": round((t_answer - t_call) * 1000, 1), "error": err})
            if dep is not None:
                rec["receipt"] = {"id": dep.id, "kind": dep.kind, "action": dep.action, "revision": dep.revision,
                                  "resource_id": dep.resource_id, "n_changes": len(dep.changes),
                                  "changes": sorted((c.action, c.kind, c.resource_id) for c in dep.changes)}
            # wait for every reader to see the whole batch (or 5 s), then a little longer
            def seen_all(rd: Reader) -> bool:
                return any(o[0] >= t_call and o[2] == o[3] == ("deploy", n) and o[4].get(n, 0) == BATCH_SIZE for o in rd.obs[-400:])
            lib.settle(lambda: all(seen_all(r) for r in readers), VISIBLE_WITHIN, 0.01)
            time.sleep(0.05)
            phase.v = ("cleanup", n)
            t_window_end = time.time()
            rec["t_window_end"] = t_window_end
            # revision and Raft entries
            rec["R1_leader"] = LC.status().revision
            ent = lib.raft_entries_after(leader, X0)
            rec["raft_entries"] = {"types": lib.types_histogram(ent), "deploy": lib.deploy_entries(ent)}
            rec["R1_all"] = {}
            for m in CTRL:
                v = lib.settle(lambda m=m: CL[m].status().revision == R0 + 1, VISIBLE_WITHIN)
                rec["R1_all"][m] = CL[m].status().revision
            # judge the observations of the window
            win = {}
            for rd in readers:
                mine = [o for o in rd.obs if o[2] == o[3] == ("deploy", n)]
                mine_ok = [o for o in mine if o[6] is None]
                bad = [o for o in mine_ok if set(o[4]) - {n} or o[4].get(n, 0) not in (0, BATCH_SIZE)]
                full = [o for o in mine_ok if o[4].get(n, 0) == BATCH_SIZE]
                zero_before = [o for o in mine_ok if o[4].get(n, 0) == 0 and (not full or o[1] <= full[0][1])]
                bracket = None
                if full and zero_before:
                    last0, first10 = zero_before[-1], full[0]
                    bracket = {"last0_start": last0[0], "last0_end": last0[1], "first10_start": first10[0],
                               "first10_end": first10[1], "width_ms": round((first10[1] - last0[0]) * 1000, 1),
                               "first10_after_answer_ms": round((first10[1] - t_answer) * 1000, 1)}
                overlap = [o for o in mine if o[1] >= t_call and o[0] <= t_answer]
                hist: dict = {}
                for o in mine_ok:
                    k = o[4].get(n, 0)
                    hist[str(k)] = hist.get(str(k), 0) + 1
                win[rd.ctl] = {"observations": len(mine_ok), "count_histogram": hist, "bad": [
                    {"t0": o[0], "t1": o[1], "counts": {str(k): v for k, v in o[4].items()}, "others": o[5], "error": o[6]} for o in bad[:20]],
                    "n_bad": len(bad), "overlapping_call": len(overlap), "bracket": bracket,
                    "visible_all": bool(full)}
            rec["window"] = win
            # E1 checks
            r = rec.get("receipt")
            lib.chk("E1.1", all(w["n_bad"] == 0 and w["observations"] > 0 for w in win.values()),
                f"{key}: observations per reader {[w['observations'] for w in win.values()]}, bad {[w['n_bad'] for w in win.values()]}, "
                f"histograms {[w['count_histogram'] for w in win.values()]}", key)
            lib.chk("E1.2", err is None and r is not None and r["kind"] == "batch" and r["action"] == "created" and r["revision"] == R0 + 1
                and r["n_changes"] == BATCH_SIZE and r["changes"] == sorted(("create", "app", i) for i in ids),
                f"{key}: error {err}, receipt {({k: v for k, v in (r or {}).items() if k != 'changes'})}", key)
            lib.chk("E1.3", rec["R1_leader"] == R0 + 1 and all(v == R0 + 1 for v in rec["R1_all"].values()),
                f"{key}: revision {R0} -> leader {rec['R1_leader']}, controllers {rec['R1_all']}", key)
            de = rec["raft_entries"]["deploy"]
            lib.chk("E1.4", len(de) == 1 and de[0]["ids"] == sorted(ids),
                f"{key}: leader's log after idx {X0}: {len(de)} deploy entries {[(e['idx'], e['type'], len(e['ids'])) for e in de]}, "
                f"all entry types {rec['raft_entries']['types']}", key)
            lib.chk("E1.5", all(w["visible_all"] and w["bracket"] is not None for w in win.values()),
                f"{key}: brackets (ms) {[(w['bracket'] or {}).get('width_ms') for w in win.values()]}, "
                f"all seen {[w['visible_all'] for w in win.values()]}", key)
            say(f"{key} via {entry} ({role}) call {rec['call_ms']} ms: obs {[w['observations'] for w in win.values()]}, "
                f"hist {[w['count_histogram'] for w in win.values()]}, revision {R0}->{rec['R1_leader']}, "
                f"deploy entries {len(de)}, brackets {[(w['bracket'] or {}).get('width_ms') for w in win.values()]}; load {lib.load()}")
            # cleanup: remove the batch's apps (not judged), wait until every reader lists none of them
            t_c = time.time()
            for i in ids:
                try:
                    LC.apps.remove(i)
                except Exception as e:  # noqa: BLE001
                    say(f"HARNESS cleanup {i}: {e!r}"[:200])
            t_done = time.time()
            lib.settle(lambda: all(any(o[0] > t_done and not o[4] and o[6] is None for o in rd.obs[-200:])
                                   for rd in readers), 10.0, 0.01)
            phase.v = ("idle", n)
            rec["cleanup_s"] = round(time.time() - t_c, 2)
            rec["load_end"] = lib.load()
        # reader statistics over the whole run
        data["readers"] = {}
        for rd in readers:
            rd.stop.set()
        for rd in readers:
            rd.join(5)
            starts = [o[0] for o in rd.obs]
            gaps = [round((b - a_) * 1000, 2) for a_, b in zip(starts, starts[1:])]
            durs = [round((o[1] - o[0]) * 1000, 2) for o in rd.obs]
            gaps_sorted = sorted(gaps)
            data["readers"][rd.ctl] = {
                "observations": len(rd.obs), "errors": [o[6] for o in rd.obs if o[6]][:5], "n_errors": sum(1 for o in rd.obs if o[6]),
                "period_ms": {"median": statistics.median(gaps), "p99": gaps_sorted[int(0.99 * (len(gaps_sorted) - 1))],
                              "max": max(gaps)},
                "read_ms": {"median": statistics.median(durs), "max": max(durs)}}
            lib.chk("E1.0", not any(o[6] for o in rd.obs if o[2] == o[3] and o[2][0] == "deploy"),
                f"reader {rd.ctl}: errors inside windows {sum(1 for o in rd.obs if o[6] and o[2][0] == 'deploy')}", rd.ctl)
        say("readers: " + json.dumps(data["readers"]))
        per = lib.per_expectation()
        say("---- summary (passed, failed) per expectation: " + json.dumps(per))
        failed = {e for e, (_, f) in per.items() if f}
        data["summary"] = {"per": per, "failed": sorted(failed)}
        if a.control:
            f3 = sum(1 for c in lib.CHECKS if c["e"] == "E1.3" and not c["ok"])
            f4 = sum(1 for c in lib.CHECKS if c["e"] == "E1.4" and not c["ok"])
            say(f"control: E1.3 failed in {f3} of {a.batches} batches, E1.4 in {f4}")
            rc = 0 if f3 == a.batches and f4 == a.batches else 3
        else:
            rc = 1 if failed else 0
    except Exception:  # noqa: BLE001
        say("HARNESS fault: " + traceback.format_exc()[-1500:])
        rc = 2
    finally:
        for rd in readers:
            rd.stop.set()
    data["uptime_end"], data["load_end"] = lib.uptime(), lib.load()
    data["checks"] = lib.CHECKS
    (out / "results.json").write_text(json.dumps(data, indent=1, default=str))
    say(f"uptime at the end: {data['uptime_end']}")
    say(f"exit {rc}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
