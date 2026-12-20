#!/usr/bin/env python3
"""Summary of a COR-038 run: python3 summarize.py OUT_DIR  (reads results.json and rounds.jsonl)."""
import json
import os
import statistics
import sys

out = sys.argv[1]
res = json.load(open(os.path.join(out, "results.json")))
rounds = [json.loads(line) for line in open(os.path.join(out, "rounds.jsonl"))]
meta = res["meta"]
print("binary", os.path.basename(meta.get("nca_bin", "")), "| prefix", meta.get("prefix"), "| load at start", meta.get("load_start"), "| at end", meta.get("load_end"))
print("constants", meta.get("constants"))
seq = res.get("sequences", {})
print("\nSEQUENCES")
for k in ("seeds_run", "scale_changes_sent", "rounds_judged", "sequence_minutes", "batch_minutes", "unsettled_apps", "impatient_seeds"):
    print(" ", k, seq.get(k))
seeds = seq.get("seeds", [])
print("  seeds", f"{min(seeds)}..{max(seeds)}" if seeds else None, "count", len(seeds))

batch = [r for r in rounds if str(r.get("label", "")).startswith("batch")]
single = [r for r in batch if len(r["steps"]) == 1]
imp = [r for r in batch if len(r["steps"]) == 2]
print("\nROUNDS judged", len(batch), "| single-step", len(single), "| two scale changes in a row (impatient)", len(imp))
kinds = {"up": 0, "down": 0, "same": 0, "to_zero": 0, "from_zero": 0}
for r in single:
    m, n = r["m"], r["steps"][0]
    kinds["up" if n > m else "down" if n < m else "same"] += 1
    kinds["to_zero"] += n == 0 and m != 0
    kinds["from_zero"] += m == 0 and n != 0
print("  transitions", kinds)
ups = [r["settle_s"] for r in single if r["steps"][0] > r["m"] and "settle_s" in r]
downs = [r["settle_s"] for r in single if r["steps"][0] < r["m"] and "settle_s" in r]
sames = [r["settle_s"] for r in single if r["steps"][0] == r["m"] and "settle_s" in r]
imps = [r["settle_s"] for r in imp if "settle_s" in r]


def dist(name, v, bound):
    if not v:
        print(f"  {name}: none")
        return
    v = sorted(v)
    print(f"  {name}: n {len(v)}, median {statistics.median(v):.1f} s, p95 {v[int(0.95 * (len(v) - 1))]:.1f} s, max {v[-1]:.1f} s, over {bound} s: {sum(1 for x in v if x > bound)}")


print("SETTLE TIMES (end of the last deploy call to the first of two agreeing polls)")
dist("up", ups, 120)
dist("down", downs, 60)
dist("same", sames, 60)
dist("two changes", imps, 120)
print("  unsettled in 300 s:", sum(1 for r in batch if r.get("settled") is False), "| deploy refused:", sum(1 for r in batch if r.get("deploy_failed")))
deploy_errors = [r for r in batch if r.get("deploy_errors")]
print("  rounds with a retried deploy call:", len(deploy_errors))

print("\nSLOTS: largest N seen", max([r["steps"][-1] for r in batch] or [0]), "| rounds with N=0", sum(1 for r in batch if r["steps"][-1] == 0))
loads = [float(t["load"]) for t in res["timeline"] if "load" in t]
print("LOAD (1 min) seen in timeline: min", min(loads), "max", max(loads), "median", statistics.median(loads))

print("\nAGGREGATES (evaluated / failed)")
for name, a in sorted(res.get("aggregate", {}).items()):
    print(f"  {a['evaluated']:6d} {a['failed']:4d}  {name}")
    for e in a["examples"]:
        print("            e.g.", e)

print("\nSIGTERM to die", res.get("sigterm_to_die"))
print("\nCHECKS not from the aggregates")
aggs = set(res.get("aggregate", {}))
for c in res["checks"]:
    if c["check"] in aggs:
        continue
    extra = {k: v for k, v in c.items() if k in ("settle_s", "seconds_after_deleting_health_file", "generation", "g", "generation_before", "generation_after", "error")}
    print(" ", "ok  " if c["ok"] else "FAIL", c["check"], extra)
failed = [c for c in res["checks"] if c["required"] and not c["ok"]]
print("\nREQUIRED FAILED", len(failed), "of", len(res["checks"]))
for c in failed:
    print("  FAILED", c["check"])
if res.get("unsettled"):
    print("UNSETTLED", list(res["unsettled"]))
print("release order of web (kill events):", res.get("release_kill_order_web"))
