#!/usr/bin/env python3
"""Numbers of a COO-019 run: python3 -I summarize.py OUT_DIR/seeds.jsonl  (prints a table and the counts the note quotes)."""
import collections
import json
import statistics
import sys

rows = [json.loads(line) for line in open(sys.argv[1])]
seeds = [r for r in rows if r["seed"] != 0]
live = [r for r in rows if r["seed"] == 0]


def line(r):
    o = r["obs"]
    w = o.get("write", {})
    lv = o.get("leave", {})
    j = o.get("join", {})
    return (f"seed {r['seed']:>2} init {r['plan']['init']} {r['plan']['mode']:<8} {r['plan']['topology']:<4} "
            f"was_leader {str(o.get('init_was_leader')):<5} restarts {len(o.get('role_restarts') or [])} "
            f"leave rc {lv.get('rc')} {lv.get('seconds')} s  leader_ok {o.get('leader_ok_after_s')} s  "
            f"write {w.get('first', {}).get('status')} x{w.get('attempts')} rev {w.get('revision_before')}->{w.get('answer_revision')}  "
            f"fifth {r['plan']['fifth']} {r['plan']['fifth_role']:<10} join rc {j.get('rc')} {j.get('seconds')} s  "
            f"load {r['load_start']}->{r['load_end']} {r['seconds']} s  " + ("PASS" if not r["fail"] else "FAIL " + " | ".join(r["fail"])[:300]))


print("== per run")
for r in rows:
    print(line(r))
print("== counts")
print("seeds run:", len(seeds), " passed all expectations:", sum(1 for r in seeds if not r["fail"]))
for mode in ("leader", "follower"):
    sub = [r for r in seeds if r["plan"]["mode"] == mode]
    ok_r1 = sum(1 for r in sub if r["obs"].get("R1 init machine is %s when the leave starts" % mode, {}).get("ok"))
    print(f"{mode}: {len(sub)} seeds, R1 holds {ok_r1}, init_was_leader true {sum(1 for r in sub if r['obs'].get('init_was_leader'))}, all pass {sum(1 for r in sub if not r['fail'])}")
for e in ("S1", "E0", "E1", "E2", "E3", "E4", "E5", "E6", "E7", "E8", "E9", "E10", "E11"):
    hold = fail = 0
    for r in seeds:
        for k, v in r["obs"].items():
            if k.startswith(e + " ") and isinstance(v, dict):
                hold += v["ok"]
                fail += not v["ok"]
    print(f"{e}: holds {hold}, fails {fail}")
print("topology:", dict(collections.Counter(r["plan"]["topology"] for r in seeds)),
      " fifth role:", dict(collections.Counter(r["plan"]["fifth_role"] for r in seeds)),
      " init machine:", dict(collections.Counter(r["plan"]["init"] for r in seeds)))


def stat(name, xs):
    xs = [x for x in xs if x is not None]
    if xs:
        print(f"{name}: n {len(xs)} min {min(xs)} median {statistics.median(xs)} max {max(xs)}")


stat("leave seconds", [r["obs"].get("leave", {}).get("seconds") for r in seeds])
stat("leader ok after leave end (s)", [r["obs"].get("leader_ok_after_s") for r in seeds])
stat("first write at after leave end (s)", [r["obs"].get("write", {}).get("first", {}).get("at_after_leave_s") for r in seeds])
stat("write attempts", [r["obs"].get("write", {}).get("attempts") for r in seeds])
stat("fifth listed after join (s, max over controllers)", [max([v["after_join_s"] for v in r["obs"].get("fifth_listed", {}).values()] or [None]) if r["obs"].get("fifth_listed") else None for r in seeds])
stat("longest bad stretch from leave start (s, max over controllers)", [max(v["longest_bad_s"] for v in r["obs"]["leader_gaps"].values()) if r["obs"].get("leader_gaps") else None for r in seeds])
stat("longest bad stretch after leave end (s)", [max(v["longest_bad_s"] for v in r["obs"]["leader_gaps_after_leave_end"].values()) if r["obs"].get("leader_gaps_after_leave_end") else None for r in seeds])
stat("failed status answers in the sampler", [sum(v["failed_answers"] for v in r["obs"]["leader_gaps"].values()) if r["obs"].get("leader_gaps") else None for r in seeds])
stat("seed seconds", [r["seconds"] for r in seeds])
stat("load at start", [r["load_start"] for r in seeds])
print("first write attempt not 200:", [r["seed"] for r in seeds if r["obs"].get("write", {}).get("first", {}).get("status") != 200])
print("role restarts:", {r["seed"]: r["obs"]["role_restarts"] for r in seeds if r["obs"].get("role_restarts")})
print("token fingerprint equals the cluster CA:", sum(1 for r in seeds if r["obs"].get("token", {}).get("fingerprint_equals_cluster_ca")), "of", len(seeds))
print("token lists the init address:", [r["seed"] for r in seeds if f"{r['plan']['init']}" and (f"172.31.241.1{r['plan']['init'][1]}:7400" in (r["obs"].get("token", {}).get("peers") or []))])
