"""Summarise a cor019_live_drain.py JSONL: attempt stop time, second attempt start, 0 allocations on the drained machine."""
import json
import sys

rows = [json.loads(l) for l in open(sys.argv[1])]
cmd = next(r for r in rows if r["step"] == "drain_issued")["wall_cmd"]
samples = [r for r in rows if r["step"] == "sample"]
first_stop = first_attempt2 = first_zero = first_other = None
for r in samples:
    el = r["wall"] - cmd
    old_running = any(c[1] == "running" for c in r["containers"]["m4"])
    if first_stop is None and not old_running:
        first_stop = el
    if first_attempt2 is None and (r["run"] or {}).get("attempt", 0) >= 2:
        first_attempt2 = el
    if first_other is None and any(c[1] == "running" for m in ("m1", "m2", "m3") for c in r["containers"][m]):
        first_other = el
    if first_zero is None and not r["instances"]:
        first_zero = el
print("samples:", len(samples), "last sample elapsed:", round(samples[-1]["wall"] - cmd, 1))
print("attempt 1 container no longer running on target (first sample, s after command):", first_stop and round(first_stop, 1))
print("run attempt>=2 first seen:", first_attempt2 and round(first_attempt2, 1))
print("a running container on m1-m3 first seen:", first_other and round(first_other, 1))
print("target instances empty first seen:", first_zero and round(first_zero, 1))
last = samples[-1]
print("last sample: run", last["run"], "instances", last["instances"], "machine", last["machine"])
print("containers at end:", {m: [(c[1], c[2]) for c in v] for m, v in last["containers"].items()})
for r in rows:
    if r["step"] in ("end", "job_runs"):
        print(r["step"], json.dumps(r)[:600])
