#!/usr/bin/env python3
"""COR-207 parts 3 and 4 (E3, E4) on the live cluster.

    part34.py --out DIR

Part 3: a repeated batch is ``unchanged`` and moves no revision; 1 changed with 9 unchanged commits one revision with 1 change.
Part 4: an unrelated crash-looping app does not delay or fail the ``wait_ready`` of a healthy batch (within 60 s).
Expectations: expectations.md (fixed before the run).
"""
from __future__ import annotations

import argparse
import json
import random
import re
import time
import traceback
from pathlib import Path

import lib
from lib import CTRL, IMAGE, App, say

import restore_lib as R

S3, S4 = 2073, 2074


def events(leader: str, types: str | None = None) -> list[dict]:
    api = R.Api(R.ip(leader), lib.admin())
    return api.items("/v3/events", {"types": types} if types else None)


def event_app(e: dict) -> str | None:
    return e.get("app_id") or (e.get("data") or {}).get("app_id")


def part3(CL: dict, leader: str, data: dict) -> None:
    LC = CL[leader]
    rng = random.Random(S3)
    ids = [f"c207-p3-a{i}" for i in range(10)]
    rec: dict = {"seed": S3, "ids": ids}
    data["part3"] = rec

    def batch(order, changed=None):
        return [lib.simple_app(i, command=["sleep", "3601" if i == changed else "3600"], labels={"c207": "p3"}) for i in order]

    def shuffled():
        o = ids[:]
        rng.shuffle(o)
        return o

    def snapshot():
        return {"revision": LC.status().revision, "versions": {i: LC.apps.get(i).version for i in ids},
                "history": {i: len(LC.apps.history(i)) for i in ids},
                "app_events": sorted((e["id"], e["type"], event_app(e)) for e in events(leader) if str(e["type"]).startswith("app.")
                                     and event_app(e) in ids)}

    def call(order, changed=None):
        entry = rng.choice(CTRL)
        X0 = lib.raft_max_idx(leader)
        t0 = time.time()
        dep = CL[entry].deploy(*batch(order, changed))
        ms = round((time.time() - t0) * 1000, 1)
        lib.settle(lambda: all(CL[m].status().revision == dep.revision for m in CTRL), 5)
        ent = lib.raft_entries_after(leader, X0)
        return dep, {"entry": entry, "role": "leader" if entry == leader else "follower", "order": order, "call_ms": ms,
                     "X0": X0, "raft_types": lib.types_histogram(ent), "raft_deploy": lib.deploy_entries(ent),
                     "receipt": {"id": dep.id, "kind": dep.kind, "action": dep.action, "revision": dep.revision,
                                 "changes": [lib.change_dict(c) | {"diff": sorted(c.diff)} for c in dep.changes]},
                     "revisions": {m: CL[m].status().revision for m in CTRL}}

    R0 = LC.status().revision
    rec["R0"] = R0
    d1, c1 = call(shuffled())
    rec["first"] = c1
    lib.chk("E3.1", d1.kind == "batch" and d1.action == "created" and d1.revision == R0 + 1 and len(d1.changes) == 10
            and len(c1["raft_deploy"]) == 1,
            f"first deploy: kind {d1.kind}, action {d1.action}, revision {R0} -> {d1.revision}, changes {len(d1.changes)}, "
            f"deploy entries {len(c1['raft_deploy'])}", "p3")
    before = snapshot()
    rec["before_repeat"] = before
    d2, c2 = call(shuffled())
    rec["repeat"] = c2
    after = snapshot()
    rec["after_repeat"] = after
    lib.chk("E3.2", d2.kind == "batch" and d2.action == "unchanged" and d2.revision == R0 + 1 and d2.changes == []
            and before["revision"] == after["revision"] == R0 + 1 and set(c2["revisions"].values()) == {R0 + 1}
            and before["versions"] == after["versions"] and before["history"] == after["history"]
            and before["app_events"] == after["app_events"],
            f"repeated batch: kind {d2.kind}, action {d2.action}, revision {d2.revision} (before {R0 + 1}), changes {len(d2.changes)}, "
            f"controllers {c2['revisions']}, versions equal {before['versions'] == after['versions']}, "
            f"history equal {before['history'] == after['history']}, app events equal {before['app_events'] == after['app_events']} "
            f"({len(before['app_events'])} before); reported: deploy_resources entries after the call {len(c2['raft_deploy'])}, "
            f"all entry types {c2['raft_types']}", "p3")
    changed = ids[rng.randrange(10)]
    rec["changed"] = changed
    d3, c3 = call(shuffled(), changed)
    rec["one_changed"] = c3
    final = snapshot()
    rec["final"] = final
    ok_versions = final["versions"][changed] == R0 + 2 and all(v == R0 + 1 for i, v in final["versions"].items() if i != changed)
    ok_hist = final["history"][changed] == 2 and all(v == 1 for i, v in final["history"].items() if i != changed)
    lib.chk("E3.3", d3.kind == "batch" and d3.action == "updated" and d3.revision == R0 + 2 and len(d3.changes) == 1
            and d3.changes[0].action == "update" and d3.changes[0].resource_id == changed and final["revision"] == R0 + 2
            and set(c3["revisions"].values()) == {R0 + 2} and len(c3["raft_deploy"]) == 1 and ok_versions and ok_hist,
            f"1 changed ({changed}) of 10: kind {d3.kind}, action {d3.action}, revision {R0 + 1} -> {d3.revision}, changes "
            f"{[(c.action, c.resource_id) for c in d3.changes]}, deploy entries {len(c3['raft_deploy'])}, versions ok {ok_versions}, "
            f"history ok {ok_hist}", "p3")
    say(f"part 3 done; load {lib.load()}")


def healthy(prefix: str):
    return [lib.simple_app(f"{prefix}-a{i}", scale=1, port=None, reserved_cpu=0.05, reserved_memory="32Mi", labels={"c207": prefix})
            for i in range(10)]


def part4(CL: dict, leader: str, data: dict) -> None:
    rng = random.Random(S4)
    rec: dict = {"seed": S4}
    data["part4"] = rec
    # baseline
    entry = rng.choice(CTRL)
    t0 = time.time()
    d0 = CL[entry].deploy(*healthy("c207-h0"))
    t_ans = time.time()
    st0 = d0.wait_ready(timeout="120s")
    T0 = round(time.time() - t_ans, 2)
    rec["baseline"] = {"entry": entry, "call_ms": round((t_ans - t0) * 1000, 1), "wait_s": T0, "state": st0.state,
                       "apps": sorted((a.id, a.state, a.ready_pods) for a in st0.apps), "load": lib.load()}
    say(f"part 4 baseline: batch of 10 ready {T0} s after the answer; {lib.uptime()}")
    # the unrelated crash-looping app
    crash = App(id="c207-crash", image=IMAGE, command=["sh", "-c", "exit 1"], scale=1, port=None, reserved_cpu=0.05,
                reserved_memory="32Mi")
    CL[leader].deploy(crash)

    def crash_view():
        """The crash loop as the API tells it: the app's state and message and the exits counted in the pod's message."""
        st = CL[leader].apps.status("c207-crash")
        exits = []
        for p in CL[leader].apps.pods("c207-crash"):
            m = re.search(r"\((\d+) exits\)", p.message or "")
            exits.append(int(m.group(1)) if m else (1 if p.state == "failed" else 0))
        return {"state": st.state, "ready_pods": st.ready_pods, "message": st.message, "pod_states": [p.state for p in
                CL[leader].apps.pods("c207-crash")], "exits": max(exits, default=0),
                "looping": "crash-looping" in (st.message or "")}

    def n_failed():
        return len([e for e in events(leader, "pod.failed") if event_app(e) == "c207-crash"])

    ok = lib.settle(lambda: crash_view()["looping"] and crash_view()["exits"] >= 3, 120, 1.0)
    cv = crash_view()
    rec["crash"] = {"before": cv, "pod_failed_events_before": n_failed()}
    lib.chk("E4.1", bool(ok) and cv["looping"] and cv["exits"] >= 3,
            f"c207-crash before the batch: state {cv['state']}, message {cv['message']!r}, exits {cv['exits']}, "
            f"pod.failed events {rec['crash']['pod_failed_events_before']}", "p4")
    # the healthy batch, with the crash-looping app present
    entry = rng.choice(CTRL)
    t0 = time.time()
    d1 = CL[entry].deploy(*healthy("c207-h1"))
    t_ans = time.time()
    err, st1 = None, None
    try:
        st1 = d1.wait_ready(timeout="60s")
    except Exception as e:  # noqa: BLE001
        err = repr(e)[:400]
    T1 = round(time.time() - t_ans, 2)
    cv2 = crash_view()
    rec["second"] = {"entry": entry, "call_ms": round((t_ans - t0) * 1000, 1), "wait_s": T1, "error": err,
                     "state": st1.state if st1 else None,
                     "apps": sorted((a.id, a.state, a.ready_pods) for a in st1.apps) if st1 else None, "load": lib.load(),
                     "crash_after": cv2, "pod_failed_events_after": n_failed()}
    want = sorted(f"c207-h1-a{i}" for i in range(10))
    lib.chk("E4.2", err is None and st1 is not None and st1.state == "ready" and T1 <= 60.0,
            f"wait_ready of the batch with c207-crash present: state {st1.state if st1 else None}, {T1} s after the answer, error {err}; "
            f"baseline without it {T0} s", "p4")
    lib.chk("E4.3", st1 is not None and sorted(a.id for a in st1.apps) == want and all(a.ready_pods == 1 and a.state == "ready" for a in st1.apps),
            f"apps in the returned status: {sorted(a.id for a in st1.apps) if st1 else None}", "p4")
    lib.chk("E4.1", cv2["looping"] and cv2["exits"] >= cv["exits"],
            f"c207-crash at the end of the wait: state {cv2['state']}, message {cv2['message']!r}, exits {cv['exits']} -> {cv2['exits']}, "
            f"pod.failed events {rec['crash']['pod_failed_events_before']} -> {rec['second']['pod_failed_events_after']}", "p4")
    say(f"part 4 done: T0 {T0} s, T1 {T1} s; load {lib.load()}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    a = ap.parse_args()
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    lib.open_log(out / "part34.log")
    data: dict = {"uptime_start": lib.uptime(), "load_start": lib.load()}
    say(f"COR-207 parts 3 and 4; {data['uptime_start']}")
    rc = 2
    try:
        CL = lib.clients()
        leader, leader_id = lib.leader_of(CL)
        data["leader"] = leader
        part3(CL, leader, data)
        part4(CL, leader, data)
        per = lib.per_expectation()
        say("---- summary (passed, failed) per expectation: " + json.dumps(per))
        failed = sorted(e for e, (_, f) in per.items() if f)
        say(f"failed expectations: {failed}")
        data["summary"] = {"per": per, "failed": failed}
        rc = 1 if failed else 0
    except Exception:  # noqa: BLE001
        say("HARNESS fault: " + traceback.format_exc()[-1500:])
        rc = 2
    data["uptime_end"] = lib.uptime()
    data["checks"] = lib.CHECKS
    (out / "part34.json").write_text(json.dumps(data, indent=1, default=str))
    say(f"exit {rc}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
