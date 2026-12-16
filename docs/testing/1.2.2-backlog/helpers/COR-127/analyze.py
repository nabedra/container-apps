#!/usr/bin/env python3
"""Recomputes part B of check.py (the independent cgroup measurement) from the saved raw files of a run.

Usage: analyze.py OUT_DIR   (PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX). Writes OUT_DIR/analysis-B.json.
The first run of check.py computed the window mean with a bracket that needed a cgroup sample after the end of
the poll; the sampler had stopped a moment before, so every mean was null. cg_cpu was changed to use the last sample
at or before the end, and the saved data of both runs are analysed with the same function."""
import gzip
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.abspath(sys.argv[1])
sys.argv = ["check.py", OUT]
sys.path.insert(0, HERE)
import check  # noqa: E402

MIB = check.MIB


def load(name):
    with gzip.open(os.path.join(OUT, "raw", name + ".json.gz"), "rt") as f:
        return json.load(f)


sweeps = [r for r in load("sweeps") if "error" not in r]
series = {k: [tuple(x) for x in v] for k, v in load("cgroup-series").items()}
wall_ready = min(r["t"] - r["since_ready"] for r in sweeps)
t_end = max(r["read_end"] for r in sweeps)
steady_from = wall_ready + 20.0
res = {"wall_ready": wall_ready, "poll_end": t_end, "window_s": round(t_end - steady_from, 1), "containers": {}, "pairs": []}
for label in sorted(series):
    cpu = check.cg_cpu(series, label, steady_from, t_end)
    # the same window cut in 10 s pieces, to see how steady the load is
    pieces = []
    t = steady_from
    while t + 10 <= t_end:
        c = check.cg_cpu(series, label, t, t + 10)
        pieces.append(None if c is None else round(c, 3))
        t += 10
    mems = [x[2] - x[3] for x in series[label] if x[0] >= steady_from]
    anons = [x[4] for x in series[label] if x[0] >= steady_from]
    res["containers"][label] = {
        "cpu_mean_cores": None if cpu is None else round(cpu, 4), "cpu_10s_pieces": pieces,
        "mem_minus_inactive_MiB_min_max": [round(min(mems) / MIB, 1), round(max(mems) / MIB, 1)] if mems else None,
        "anon_max_MiB": round(max(anons) / MIB, 1) if anons else None, "samples": len(series[label])}
prev = {}
for r in sweeps:
    for pid, p in r["pods"].items():
        if p["app"] != "met-burn" or p["cpu"] is None:
            continue
        key = (r["ctrl"], pid)
        if prev.get(key) == (p["cpu"], p["mem"]):
            continue
        prev[key] = (p["cpu"], p["mem"])
        label = f"{p['app']}/main/{p['slot']}"
        cg1 = check.cg_cpu(series, label, r["read_end"] - 3.0, r["read_end"])
        cg10 = check.cg_cpu(series, label, r["read_end"] - 10.0, r["read_end"])
        mem = check.cg_mem(series, label, r["read_end"])
        res["pairs"].append({"ctrl": r["ctrl"], "pod": pid, "since_ready_s": r["since_ready"], "api_cpu": p["cpu"],
                             "cgroup_cpu_3s": None if cg1 is None else round(cg1, 3),
                             "cgroup_cpu_10s": None if cg10 is None else round(cg10, 3),
                             "api_mem_MiB": round(p["mem"] / MIB, 2), "cgroup_mem_MiB": None if mem is None else round(mem[0] / MIB, 2)})
burn = {k: v for k, v in res["containers"].items() if k.startswith("met-burn")}
for k, v in burn.items():
    ok = (v["cpu_mean_cores"] is not None and 0.4 <= v["cpu_mean_cores"] <= 0.6 and v["mem_minus_inactive_MiB_min_max"]
          and 240 <= v["mem_minus_inactive_MiB_min_max"][0] and v["mem_minus_inactive_MiB_min_max"][1] <= 280)
    print("CHECK " + json.dumps({"check": f"B.load_is_real[{k}]", "ok": bool(ok), "required": True, **v}, sort_keys=True))
rel = [abs(x["api_cpu"] - x["cgroup_cpu_3s"]) / max(x["api_cpu"], x["cgroup_cpu_3s"]) for x in res["pairs"]
       if x["cgroup_cpu_3s"] and x["since_ready_s"] > 20]
relm = [abs(x["api_mem_MiB"] - x["cgroup_mem_MiB"]) / max(x["api_mem_MiB"], x["cgroup_mem_MiB"]) for x in res["pairs"]
        if x["cgroup_mem_MiB"] and x["since_ready_s"] > 20]
res["api_vs_cgroup"] = {"cpu_samples": len(rel), "cpu_median_rel": round(sorted(rel)[len(rel) // 2], 3) if rel else None,
                        "cpu_max_rel": round(max(rel), 3) if rel else None, "mem_samples": len(relm),
                        "mem_max_rel": round(max(relm), 4) if relm else None}
print("API_VS_CGROUP " + json.dumps(res["api_vs_cgroup"]))
with open(os.path.join(OUT, "analysis-B.json"), "w") as f:
    json.dump(res, f, indent=1)
