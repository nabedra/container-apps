#!/usr/bin/env python3
"""A table of the trials of one result directory for the evidence note, and the stream profile of each trial.

    summarize.py RESULT_DIR > table.md
"""
import glob
import gzip
import json
import os
import re
import sys


def load1(uptime):
    m = re.search(r"load average: ([\d.]+)", uptime or "")
    return m.group(1) if m else "?"


def conns(path, ip, t_ref):
    rows = json.load(gzip.open(path, "rt"))
    per = {}
    for m, ts, total, peers in rows:
        per.setdefault(m, []).append((ts, peers.get(ip, 0)))
    out = []
    for k in (-1, 5, 10, 20, 30, 40, 45, 50, 55, 60):
        t = t_ref + k
        n = 0
        for rows_m in per.values():
            n += next((c for ts, c in reversed(sorted(rows_m)) if ts <= t), 0)
        out.append(f"{k:+d}s:{n}")
    return " ".join(out)


def main():
    d = sys.argv[1]
    names = sorted((os.path.basename(p)[:-8] for p in glob.glob(os.path.join(d, "r*-*.json.gz"))
                    if not p.endswith(("-observer.json.gz", "-conns.json.gz"))))
    print("| trial | seed | client via | leader | delay s | old pods before/after | 4-pod s | batch s | streams open | release s | load start/end (1 min) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    profiles = []
    for n in names:
        r = json.load(gzip.open(os.path.join(d, n + ".json.gz"), "rt"))
        rolled = r.get("rolled") or {}
        t = r.get("t_commit_obs") or {}
        new = r.get("t_new_obs") or {}
        a4 = round(new["a4"] - t["a4"], 1) if "a4" in new and "a4" in t else None
        ba = round(new["batch"] - t["batch"], 1) if "batch" in new and "batch" in t else None
        how = f" ({r['how']})" if r.get("how") else ""
        print(f"| {n}{how} | {r['seed']} | {r['client_endpoint']} | {r['leader'][-1]} | {r.get('delay')} | "
              f"{r.get('old_pods_before_issue', '-')}/{r.get('old_pods_after_issue', '-')} | {a4} | {ba} | "
              f"{(r.get('conns_streams_open') or {}).get('client', ['?'])[0]} | {r.get('release_s')} | "
              f"{load1(r.get('uptime_start'))}/{load1(r.get('uptime_end'))} |")
        if r["kind"] == "c" and r.get("t_issue"):
            profiles.append((n, conns(os.path.join(d, n + "-conns.json.gz"), r["client_ip"], r["t_issue"])))
    cuts = []
    for n in names:
        r = json.load(gzip.open(os.path.join(d, n + ".json.gz"), "rt"))
        if r["kind"] == "c" and r.get("cut_after_last_item_s"):
            cuts.append((n, r["cut_after_last_item_s"], load1(r.get("uptime_start")), load1(r.get("uptime_end"))))
    if cuts:
        print("\nThe cut of (c): seconds from the last log line or event of each stream to the cut, and the load (1 min) at the start and the end:\n")
        for n, v, l0, l1 in cuts:
            print(f"- {n}: min {min(v.values())} max {max(v.values())}; " + " ".join(f"{k}={x}" for k, x in sorted(v.items())) + f"; load {l0}/{l1}")
    if profiles:
        print("\nConnections from the client's address after the cut (summed over the four machines; second offsets from the cut):\n")
        for n, p in profiles:
            print(f"- {n}: {p}")


if __name__ == "__main__":
    main()
