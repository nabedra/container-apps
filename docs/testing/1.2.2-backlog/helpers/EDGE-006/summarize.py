#!/usr/bin/env python3
"""EDGE-006: read the raw files of one run (the OUT_DIR of run.py) and print the numbers of the note: the
timeline of each leave (voter set, leader, machine record, pods, SIGTERM), the sampling gaps, the read loops, the
quorum flag. Usage: summarize.py OUT_DIR > OUT_DIR/summary.txt. Standard library only."""
import json
import sys
from pathlib import Path

D = Path(sys.argv[1])
NAME = {f"{i:016d}": f"m{i}" for i in range(1, 8)}


def jl(name):
    out = []
    for line in (D / name).read_text().splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


R = json.loads((D / "results.json").read_text())
S1, S2 = jl("s1-cluster-machines.jsonl"), jl("s2-pods.jsonl")
EV = []
for r in jl("events-follow.jsonl"):
    try:
        e = json.loads(r["line"])
    except ValueError:
        continue
    EV.append((r["t"], e))


def rel(t, t0):
    return round(t - t0, 2)


print(f"mode {R['mode']}; uptime/load at start: {R['uptime_start']}; at end: {R['uptime_end']}")
for tag in ("L1", "L2"):
    f = R["leave_facts"][tag]
    t0 = f["t_start"]
    a = R["analysis"][tag]
    print(f"\n=== leave {tag} on {f['machine']}  (t0 = command start, wall {t0:.3f}; load {f['load_start']} -> {f['load_end']})")
    print(f"command: exit {f['rc']}, {f['seconds']} s; output lines (s after start):")
    for l in f["lines"]:
        print(f"   {l['dt']:7.3f}  {l['line'][:150]}")
    print(f"machine list through another machine: first shows the machine as 'left' at +{f['t_left_seen']} s; record removed at +{a['t_leaver_record_gone']} s")
    print(f"all {18} pods ready elsewhere, none on it: +{f['t_pods_ready_elsewhere']} s (CLI poll) / +{a['t_all_pods_ready_elsewhere']} s (sampler)")
    print("voter set (from the sampler, each line a change; the sample before the change is given):")
    cs = [r for r in S1 if "voters" in r["cs"] and t0 - 2 <= r["t"] <= (t0 + f["seconds"]) + 3]
    last, prev = None, None
    for r in cs:
        v = tuple(r["cs"]["voters"])
        if v != last:
            print(f"   +{rel(r['t'], t0):7.2f}  voters {list(v)} leader {r['cs']['leader']}  (previous sample +{rel(prev['t'], t0) if prev else None})")
            last = v
        prev = r
    last, prev = None, None
    for r in cs:
        if r["cs"]["leader"] != last:
            print(f"   +{rel(r['t'], t0):7.2f}  leader {r['cs']['leader']}  (previous sample +{rel(prev['t'], t0) if prev else None})")
            last = r["cs"]["leader"]
        prev = r
    print("machine record of the leaver (state, raft role):")
    for x in a["leaver_record_transitions"]:
        print(f"   +{x['dt']:7.2f}  {x['state_role']}")
    gaps = [(rel(b["t"], t0), round(b["t"] - a_["t"], 3)) for a_, b in zip(cs, cs[1:]) if b["t"] - a_["t"] > 0.5]
    print(f"cluster-status sampler in the window: {a['samples_cs']} samples, median gap {a['cs_median_gap']} s, max gap {a['cs_max_gap']} s; gaps over 0.5 s: {gaps}")
    print(f"samples with quorum_available false: {[x for x in a['quorum_false_samples']]}")
    print("pods (sampler on another controller; ready/draining/... on the leaver and in total):")
    for x in a["pod_state_transitions"]:
        print(f"   +{x['dt']:7.2f}  on leaver {x['on_leaver']}  all {x['all']}")
    pg = [(rel(b["t"], t0), round(b["t"] - a_["t"], 2)) for a_, b in zip(S2, S2[1:]) if t0 <= a_["t"] <= (t0 + f["seconds"]) and b["t"] - a_["t"] > 1.0]
    print(f"pod sampler: {a['pods_samples']} samples, max gap {a['pods_max_gap']} s; gaps over 1 s: {pg}")
    # SIGTERM table: pod.draining event (receive time) -> kill (docker event) -> die
    drain = {}
    for t, e in EV:
        if e.get("type") == "pod.draining" and NAME.get((e.get("data") or {}).get("machine_id")) == f["machine"]:
            if t0 - 1 <= t <= (t0 + f["seconds"]) + 5:
                drain[e["data"]["pod_id"]] = t
    stopped = {e["data"]["pod_id"]: t for t, e in EV if e.get("type") == "pod.stopped" and NAME.get((e.get("data") or {}).get("machine_id")) == f["machine"] and t0 - 1 <= t <= (t0 + f["seconds"]) + 5}
    kills = {}
    for r in jl(f"dockerevents-{tag}.jsonl"):
        try:
            e = json.loads(r["line"])
        except ValueError:
            continue
        at = e.get("Actor", {}).get("Attributes", {})
        if e.get("Type") == "container" and "busybox" in at.get("image", ""):
            k = kills.setdefault(at.get("name"), {})
            if e["Action"] == "kill":
                k.setdefault("kill", []).append((e["timeNano"] / 1e9, at.get("signal")))
            if e["Action"] == "die":
                k["die"] = (e["timeNano"] / 1e9, at.get("exitCode"))
    print("pods of the leaver: retirement event -> SIGTERM -> exit (s after start):")
    for pid in sorted(drain):
        app, slot = pid.split(":")[0], pid.split(":")[1]
        k = kills.get(f"nca-{app}-main-{slot}-g1", {})
        kt = k.get("kill", [(None, None)])[0]
        dt = k.get("die", (None, None))
        print(f"   {pid:10s} draining +{rel(drain[pid], t0):6.2f}  SIGTERM(signal {kt[1]}) +{'-' if kt[0] is None else rel(kt[0], t0):>6}  die(exit {dt[1]}) +{'-' if dt[0] is None else rel(dt[0], t0):>6}  pod.stopped +{rel(stopped[pid], t0) if pid in stopped else '-'}")
    print("cluster events (machine.*) received on the observer controller:")
    for t, e in EV:
        if str(e.get("type", "")).startswith("machine.") and t0 - 1 <= t <= (t0 + f["seconds"]) + 5:
            print(f"   +{rel(t, t0):7.2f}  {e['type']} {NAME.get(e.get('machine_id'), e.get('machine_id'))} (event timestamp +{round(e['timestamp'] / 1000 - t0, 2)})")
    lo = f["leftovers"]
    print(f"left over on {f['machine']}: unit {lo['unit_active']}, containers {lo['containers_all']}, nca devices {lo['nca_devices']}, nft nca tables {lo['nftables_nca_tables']}, dirs {lo['dirs']}")
    print(f"   own nca status: rc {lo['status_rc']}; left object {lo['status_left_object']}")
    print(f"   own nca status text: {lo['status_text'][:300]!r}")
    print(f"   after the leave: cluster status voters {f['voters_after']}; machines {f['machines_cli_after_left']}")

print("\n=== read loops (every 250 ms), from 2 s before leave 1 to 5 s after leave 2")
for k, v in R["analysis"]["reads"].items():
    print(f"  {k}: {v['requests']} requests, {len(v['failures'])} failures {v['failures']}, max {v['max_secs']} s, p99 {v['p99_secs']} s, over 1 s: {v['slow_over_1s']}, max gap {v['max_gap']} s")
t0 = R["leave_facts"]["L1"]["t_start"]
t1 = R["leave_facts"]["L2"]["t_start"]
for fn in ("read-loop-1.jsonl", "read-loop-2.jsonl"):
    slow = [(rel(x["t"], t0), x["secs"]) for x in jl(fn) if x["secs"] > 0.5]
    print(f"  {fn} answers over 0.5 s (seconds after the start of leave 1): {slow}")
print("\n=== refusal and last leave")
for k in ("R1", "R2"):
    p = D / f"{k}-result.json"
    if p.exists():
        j = json.loads(p.read_text())
        print(f"  {k}: exit {j['rc']}, {j['seconds']} s: {[l['line'][:220] for l in j['lines']]}")
for c in R["checks"]:
    if c["check"].startswith(("R1", "R2")):
        print("  check:", c["check"][:100], "->", c["ok"], {k: v for k, v in c.items() if k in ("voters", "machine_listed", "pods_ready", "pods_total", "leaver_state")})
