#!/usr/bin/env python3
"""Figures of a run for the note: stats.py seeds.jsonl"""
import collections
import json
import sys

rows = [json.loads(l) for l in open(sys.argv[1])]
rows = [r for r in rows if "cases" in r]
print("seeds", len(rows), "first", rows[0]["seed"], "last", rows[-1]["seed"])
for kind in ("label", "drain", "leave"):
    cs = [c for r in rows for c in r["cases"] if c["kind"] == kind]
    voters = sum(c["target_was_voter"] for c in cs)
    pods = collections.Counter(c["target_pods_at_start"] for c in cs)
    leader = sum(1 for c in cs if c.get("leader") == "m" + str(int(c["target"], 16)))
    secs = sorted(c["seconds"] for c in cs)
    print(f"{kind}: cases {len(cs)}, target a voter {voters}, target the leader {leader}, pods on target at start {dict(sorted(pods.items()))}, "
          f"case seconds min {secs[0]} median {secs[len(secs)//2]} max {secs[-1]}")
    b = [c["notes"].get("B_at_s_after_first_call_start") for c in cs if c["notes"].get("B_at_s_after_first_call_start") is not None]
    if b:
        print(f"   B reached {min(b)} to {max(b)} s after the first call started (median {sorted(b)[len(b)//2]})")
    # repeats: gaps, overlap with the first call
    g1 = [c["calls"][1]["t_start"] - c["calls"][0]["t_start"] for c in cs]
    g2 = [c["calls"][2]["t_start"] - c["calls"][1]["t_start"] for c in cs]
    print(f"   second call {min(g1):.2f} to {max(g1):.2f} s after the first, third {min(g2):.2f} to {max(g2):.2f} s after the second")
    ov = sum(1 for c in cs if c["calls"][1]["t_start"] < c["calls"][0]["t_end"])
    ov3 = sum(1 for c in cs if c["calls"][2]["t_start"] < c["calls"][0]["t_end"])
    print(f"   second call started before the first call had ended in {ov} cases, the third in {ov3}")
    through = sum(1 for c in cs if len(set(c["callers"])) > 1 and c["callers"][0] != c["callers"][1])
    if kind != "leave":
        print(f"   second call through another machine than the first: {through} of {len(cs)}")
leaves = [c for r in rows for c in r["cases"] if c["kind"] == "leave"]
acc = sum(1 for c in leaves for x in c["calls"][1:] if x["rc"] == 0)
print("leave repeats exit 0:", acc, "of", 2 * len(leaves), "; exit 1:", sum(1 for c in leaves for x in c["calls"][1:] if x["rc"] == 1))
texts = collections.Counter()
for c in leaves:
    for x in c["calls"][1:]:
        o = x["out"]
        texts[(x["rc"], "is leaving the cluster already" if "is leaving the cluster already" in o else
               "is leaving the cluster:" if "is leaving the cluster:" in o else "already left cluster" if "already left cluster" in o else
               "left cluster" if "left cluster" in o else (x["err"] or o)[:60])] += 1
print("leave repeats by (exit code, output):", dict(texts))
print("first call of leave: exit codes", collections.Counter(c["calls"][0]["rc"] for c in leaves), "all three calls exit 0 in",
      sum(1 for c in leaves if all(x["rc"] == 0 for x in c["calls"])), "of", len(leaves))
kinds = collections.Counter()
for c in leaves:
    for x in c["calls"][1:]:
        if x["rc"] != 0:
            txt = x["err"] or x["out"]; kinds[("read barrier" if "read barrier" in txt else "knows no leader" if "knows no leader" in txt else txt[:50])] += 1
print("refusals:", dict(kinds))
print("every refusal is `error: unavailable:`:", all((x["err"] or x["out"]).startswith("error: unavailable:") for c in leaves for x in c["calls"][1:] if x["rc"] != 0))
print("promotes per leave case:", collections.Counter(len([j for j in c["journal"] if "action=Promote" in j["line"] and "ok=true" in j["line"]]) for c in leaves))
print("leave cases where a standby promoted, voters after = 3:", sum(1 for c in leaves if all(k["ok"] for k in c["checks"] if k["check"].startswith("J2"))))
print("J7 ok:", sum(1 for c in leaves if c.get("J7", {}).get("ok")), "of", len(leaves))
print("J7 leave again outputs:", collections.Counter(c["J7"]["leave_again_out"][:12] for c in leaves))
drains = [c for r in rows for c in r["cases"] if c["kind"] == "drain"]
print("drain calls exit codes:", collections.Counter(x["rc"] for c in drains for x in c["calls"]))
print("label calls exit codes:", collections.Counter(x["rc"] for c in [c for r in rows for c in r["cases"] if c["kind"] == "label"] for x in c["calls"]))
print("rejoin seconds (median):", sorted(v for r in rows for v in r.get("rejoin_seconds", {}).values())[len(rows)])
print("uptime/loads at seed start: min", min(float(r["load_start"]) for r in rows), "max", max(float(r["load_start"]) for r in rows))
