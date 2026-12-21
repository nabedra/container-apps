#!/usr/bin/env python3
"""One line per round with the load beside it, and for each round of kind (b) both Ready times: python3 perround.py OUTDIR

Reads OUTDIR/results.json and OUTDIR/rounds/seedNNN/round.json (written by run.py; gunzip results.json.gz first). It changes no
check and judges nothing: it prints values that run.py already saved. Times are seconds after the daemon's start.
  probe   first sample at which the instance's container is running and, for a kind-H app, its health path answered 2xx/3xx
          (first / last instance of the round), as in the CACHE (b) check
  report  the daemon's own report: the first sample at which the row of `pending_report` for the instance read Ready
          (first / last instance of the round), as `daemon_pending_reports_ready_s` of the CACHE (b) check
"""
import json
import os
import sys


def main(out):
    results = json.load(open(os.path.join(out, "results.json")))
    print("seed mode member pods how | load1 start>end (1/5/15 min at start; at end) | probe first/last s | report first/last s (b) | bound 41.19 s | held s (b)")
    for seed in sorted({r["seed"] for r in results}):
        rd = json.load(open(os.path.join(out, "rounds", f"seed{seed:03d}", "round.json")))
        cs = [r for r in results if r["seed"] == seed]
        plan = rd["plan"]
        pods = sum(a["scale"] for a in plan["apps"])
        how = "stop,change,start" if rd["split"] else "docker restart"
        ls, le = rd["load_start"], rd["load_end"]
        cache = next(c for c in cs if c["check"].startswith("CACHE"))
        if plan["mode"] == "b":
            po = sorted(cache["ready_offsets_s"].values())
            pr = sorted(cache["daemon_pending_reports_ready_s"].values())
            cut = next(c for c in cs if c["check"].startswith("CUT"))
            print(f"{seed:3d} b {plan['member']} {pods} {how} | {'/'.join(ls)} > {'/'.join(le)} | {po[0]}/{po[-1]} | {pr[0] if pr else None}/{pr[-1] if pr else None} (n={len(pr)} of {cache['instances']}) | {'ok' if (po[-1] <= 41.19 and (pr[-1] if pr else 0) <= 41.19) else 'OVER'} | {cut['held_s']}")
        else:
            po = sorted(cache["ready_offsets_s"].values())
            print(f"{seed:3d} a {plan['member']} {pods} {how} | {'/'.join(ls)} > {'/'.join(le)} | {po[0]}/{po[-1]} | - | - | -")


if __name__ == "__main__":
    main(sys.argv[1])
