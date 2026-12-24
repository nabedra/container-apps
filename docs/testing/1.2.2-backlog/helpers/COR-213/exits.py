#!/usr/bin/env python3
"""For each stopped pod of the first image: when the process wrote its EXIT line, when containerd reported the task's
shim gone (the machine's journal) and when dockerd logged ``die``, in seconds after the stop (the command, or for a
rollout and a restart the pod leaving traffic). Usage: exits.py OUT_DIR"""
import json
import sys

D = sys.argv[1]
R = json.load(open(f"{D}/results.json"))
journal = {m: open(f"{D}/journal-docker-{m}.txt").read().splitlines() for m in ("m1", "m2", "m3")}
print("| run | slot, machine | counted from | EXIT line | containerd shim gone | dockerd die | shim gone to die |")
print("|---|---|---|---|---|---|---|")
for name, r in R["runs"].items():
    if not name.endswith(":exit2"):
        continue
    for p in r["pods"]:
        base, what = r["t_cmd"], "command"
        if name.split(":")[0] in ("rollout", "restart"):
            base, what = p["t_drain_event"], "leaving traffic"
        shim = next((float(x.split()[0]) for x in journal[p["machine"]]
                     if "shim disconnected" in x and f"id={p['cid']}" in x), None)
        line = p["t_sigterm_log"] + p["sigterm_log_to_exit_line"]
        gap = "-" if shim is None else f"{p['t_die'] - shim:.3f}"
        print(f"| {name} | {p['slot']}, {p['machine']} | {what} | {line - base:.3f} | "
              f"{'-' if shim is None else format(shim - base, '.3f')} | {p['t_die'] - base:.3f} | {gap} |")
