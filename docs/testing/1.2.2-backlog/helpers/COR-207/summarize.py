#!/usr/bin/env python3
"""COR-207: the numbers of the note from the raw results. Usage: summarize.py part1/results.json [part34/part34.json]"""
import json
import statistics
import sys


def pct(xs, p):
    xs = sorted(xs)
    return xs[int(p * (len(xs) - 1))]


d = json.load(open(sys.argv[1]))
bs = d["batches"]
print(f"part 1: {len(bs)} batches, seed {d['seed']}, leader {d['leader']}, load at start {d['load_start']}, at end {d['load_end']}")
print("uptime start:", d["uptime_start"])
print("uptime end:  ", d["uptime_end"])
tot = {c: 0 for c in d["readers"]}
hist: dict = {}
bad = 0
overlap = []
brackets = []
after_answer = []
for b in bs:
    for c, w in b["window"].items():
        tot[c] += w["observations"]
        bad += w["n_bad"]
        overlap.append(w["overlapping_call"])
        if w["bracket"]:
            brackets.append(w["bracket"]["width_ms"])
            after_answer.append(w["bracket"]["first10_after_answer_ms"])
        for k, v in w["count_histogram"].items():
            hist[k] = hist.get(k, 0) + v
print("observations inside the windows per reader:", tot, "total", sum(tot.values()))
print("count of the batch's apps seen, over all window observations:", dict(sorted(hist.items(), key=lambda kv: int(kv[0]))))
print("observations with 1 to 9 apps (bad):", bad)
print("observations overlapping [call, answer] per batch and reader: min", min(overlap), "median", statistics.median(overlap), "max", max(overlap),
      "total", sum(overlap))
print("0->10 bracket width ms (last 0 start to first 10 end), 60 brackets: min", min(brackets), "median", statistics.median(brackets),
      "p90", pct(brackets, 0.9), "max", max(brackets), "n", len(brackets))
print("first observation of 10 relative to the answer (ms): min", min(after_answer), "median", statistics.median(after_answer), "max", max(after_answer))
print("deploy call ms: min", min(b["call_ms"] for b in bs), "median", statistics.median(b["call_ms"] for b in bs), "max", max(b["call_ms"] for b in bs))
print("entry controllers:", {m: sum(1 for b in bs if b["entry"] == m) for m in ("m1", "m2", "m4")}, "roles:",
      {r: sum(1 for b in bs if b["role"] == r) for r in ("leader", "follower")})
print("revision before/after (leader) per batch:", [(b["R0"], b["R1_leader"]) for b in bs][:3], "...", "increments", sorted({b["R1_leader"] - b["R0"] for b in bs}))
print("deploy entries per batch:", sorted({len(b["raft_entries"]["deploy"]) for b in bs}), "entry types seen:", sorted({t for b in bs for t in b["raft_entries"]["types"]}))
print("other entries (not deploys) per batch: min", min(sum(v for t, v in b["raft_entries"]["types"].items() if t not in ("deploy_resources", "deploy_apps")) for b in bs),
      "max", max(sum(v for t, v in b["raft_entries"]["types"].items() if t not in ("deploy_resources", "deploy_apps")) for b in bs))
print("readers:", json.dumps(d["readers"]))
print("max count of 1-9 apps seen per batch (control):", [max([int(k) for k in w["count_histogram"] if k not in ("0", "10")] or [0]) for b in bs for w in [b["window"]["m1"]]][:20])
print("changes in the answer per batch:", sorted({b["receipt"]["n_changes"] for b in bs if "receipt" in b}))
print("revision increments per batch:", sorted({b["R1_leader"] - b["R0"] for b in bs}))
print("batches with a partial observation, per reader:", {c: sum(1 for b in bs if b["window"][c]["n_bad"]) for c in d["readers"]})
print("partial observations total per reader:", {c: sum(b["window"][c]["n_bad"] for b in bs) for c in d["readers"]})
if len(sys.argv) > 2:
    e = json.load(open(sys.argv[2]))
    print("---- parts 3 and 4:", e["uptime_start"])
    for k in ("part3", "part4"):
        print(k, json.dumps({kk: vv for kk, vv in e[k].items() if kk not in ("before_repeat", "after_repeat", "final")}, default=str)[:3000])
