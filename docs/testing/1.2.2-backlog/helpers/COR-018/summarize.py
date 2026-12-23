#!/usr/bin/env python3
"""Summary of COR-018 runs: python3 summarize.py OUT_DIR [OUT_DIR ...]. Reads the CHECK lines of each run.log and each
results.jsonl; the dirs are the parts of one counted run (a run that resumed after a harness fault)."""
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

# DIR counts everything of that part; DIR@N counts only the seeds 1..N of it (the part ran on after seed N in a state a
# failed leave had left behind, see the note).
parts = []
for a in sys.argv[1:]:
    d, _, n = a.partition("@")
    parts.append((Path(d), int(n) if n else None))
dirs = [d for d, _ in parts]


def counted(seed, limit):
    return limit is None or 1 <= seed <= limit


checks = []
for d, limit in parts:
    res = {r["seed"]: r for r in map(json.loads, (d / "results.jsonl").read_text().splitlines())}
    cur = None
    for line in (d / "run.log").read_text().splitlines():
        m = re.search(r"\] === seed (\d+):", line)
        if m:
            cur = int(m.group(1))
        if "] CHECK {" not in line:
            continue
        text = line.split("] CHECK ", 1)[1]
        try:
            c = json.loads(text)
        except ValueError:
            # The log line was cut at 900 characters. Name, seed and verdict are read from it; when the verdict was cut
            # off, it is read from results.jsonl (the first-true time of the sub-check S4a..S4f).
            name = re.search(r'"check": "([^"]*)"', text).group(1)
            ok = re.search(r'"ok": (true|false)', text)
            seed = re.search(r'"seed": (\d+)', text)
            seed = int(seed.group(1)) if seed else cur
            if ok:
                ok = ok.group(1) == "true"
            else:
                k = name[2] if name.startswith("S4") and len(name) > 2 and name[2] in "abcdef" else None
                ft = (res.get(seed, {}).get("leave", {}).get("first_true_s") or {}).get(k)
                ok = ft is not None and ft <= 120
            c = {"check": name, "ok": ok, "seed": seed}
        if counted(c["seed"], limit):
            checks.append(c)
by = defaultdict(lambda: [0, 0, []])
for c in checks:
    key = c["check"].split(" ")[0]
    if key == "S4d" and "samples" in c["check"]:
        key = "S4d-samples"
    elif key == "S4" and c["check"].startswith("S4 all"):
        key = "S4-all"
    d = by[key]
    d[0] += 1
    d[1] += 1 if c["ok"] else 0
    if not c["ok"]:
        d[2].append(c["seed"])
print("check: true/total  [seeds where false]")
for k in sorted(by):
    t, ok, bad = by[k]
    print(f"  {k}: {ok}/{t}  {bad if bad else ''}")
rows = [r for d, limit in parts for r in map(json.loads, (d / "results.jsonl").read_text().splitlines())
        if counted(r["seed"], limit)]
t_all = [r["leave"]["t_all_s"] for r in rows if r.get("leave") and r["leave"]["t_all_s"] is not None]
secs = [r["leave"]["seconds"] for r in rows if r.get("leave")]
worst = [r["events"]["worst_s"] for r in rows if r.get("events") and r["events"]["worst_s"] is not None]
pods = [r["events"]["pods"] for r in rows if r.get("events")]
roles = defaultdict(int)
for r in rows:
    if r.get("leaver"):
        roles[(r["leaver"]["role"], r["leaver"]["raft_role"])] += 1
leaders = defaultdict(int)
for r in rows:
    if r.get("leave"):
        leaders[r["leave"]["leader"]] += 1


def stats(name, xs):
    if xs:
        xs = sorted(xs)
        print(f"{name}: n={len(xs)} min={xs[0]} median={statistics.median(xs)} max={xs[-1]}")


stats("S4 first cycle with a..f all true (s from command start)", t_all)
stats("command duration (s)", secs)
stats("worst kill-to-die per seed (s)", worst)
stats("pod containers on machine 4 per seed", pods)
print("machine 4 role / raft_role over seeds:", dict(roles))
print("leader at the command:", dict(leaders))
loads = [float(r["leave"]["load_at_command"].split()[0]) for r in rows if r.get("leave")]
stats("load1 at the command", loads)
over = [(r["seed"], r["leave"]["t_all_s"], r["leave"]["load_at_command"].split()[0]) for r in rows
        if r.get("leave") and (r["leave"]["t_all_s"] is None or r["leave"]["t_all_s"] > 120)]
print("seeds with S4 above 120 s or never:", over)
sub = defaultdict(list)
for r in rows:
    for k, v in (r.get("leave", {}).get("first_true_s") or {}).items():
        sub[k].append(v)
for k in sorted(sub):
    stats(f"first true of S4{k}", sub[k])
