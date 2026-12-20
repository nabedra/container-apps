#!/usr/bin/env python3
"""Summary of one EDGE-004 run directory: python3 summarize.py OUT_DIR"""
import collections
import json
import os
import re
import sys

out = sys.argv[1]
if os.path.exists(os.path.join(out, "results.json")):
    res = json.load(open(os.path.join(out, "results.json")))
else:  # a run that was cut: read the checks back from check.log
    res = []
    for line in open(os.path.join(out, "check.log"), errors="replace"):
        m = re.search(r"\] (PASS|FAIL) (S|L)(?: seed (\d+))? (.*?)(?:: (.*))?$", line.rstrip("\n"))
        if m:
            res.append({"part": m.group(2), "seed": int(m.group(3)) if m.group(3) else None, "name": m.group(4), "ok": m.group(1) == "PASS", "detail": m.group(5) or ""})
seeds = {}
for n in range(1, 21):
    p = os.path.join(out, "seeds", f"{n}.json")
    if os.path.exists(p):
        seeds[n] = json.load(open(p))
print(f"checks {len(res)}, failing {sum(1 for r in res if not r['ok'])}")
by = collections.defaultdict(lambda: [0, 0])
for r in res:
    k = (r["part"], re.sub(r"\b0000000000000\d+\b|\b[0-9a-f]{8}-[0-9a-f-]{27}\b", "#", re.sub(r"\(\d+\)|\bm[1-5]\b|\d+ rows", "#", r["name"])))
    by[k][0 if r["ok"] else 1] += 1
for (part, name), (ok, bad) in sorted(by.items()):
    print(f"  {part} {name}: {ok} pass, {bad} fail")
print("seeds:", len(seeds))
secs = [s.get("seconds") for s in seeds.values() if s.get("seconds")]
if secs:
    print(f"seconds per seed: min {min(secs)} max {max(secs)} sum {round(sum(secs))}")
print("leavers (role, leader at the time of the draw):", collections.Counter((s.get("leave", {}).get("role"), s.get("leader") == s.get("ids", {}).get(s.get("leaver"))) for s in seeds.values()))
print("controllers per seed:", collections.Counter(len(s.get("controllers", [])) for s in seeds.values()))
print("refusal peers: each seed used", collections.Counter(len(set(s.get("refusal_peers", []))) for s in seeds.values()), "different controllers")
print("a1 message has the CIDR value:", collections.Counter(s.get("a1", {}).get("message_has_cidr_value") for s in seeds.values()))
print("a1/a2/a3 seconds:", [round(sum(s[t]["seconds"] for t in ("a1", "a2", "a3") if t in s) / 3, 2) for s in list(seeds.values())[:5]], "...")
print("leave seconds:", sorted(s.get("leave", {}).get("seconds", 0) for s in seeds.values()))
print("messages:", collections.Counter(s.get("a1", {}).get("message") for s in seeds.values()))
print("freed block == m5 block:", sum(1 for s in seeds.values() if s.get("m5_block") == s.get("leaver_block")), "of", len(seeds))
print("load at start/end of the seeds:", [(s.get("uptime_start", "").split()[0], s.get("uptime_end", "").split()[0]) for s in seeds.values()][:3], "...")
lv = os.path.join(out, "live.json")
if os.path.exists(lv):
    d = json.load(open(lv))
    print("live:", {k: d.get(k) for k in ("blocks", "leader", "m2_seen_left_after", "leave", "seconds", "uptime_start", "uptime_end")})
    print("live a_leaving:", {k: d.get("a_leaving", {}).get(k) for k in ("rc", "code", "message", "seconds", "listed_after_attempt")})
    print("live a1..a3:", [(t, d[t]["peer"], d[t]["rc"], d[t]["seconds"], d[t]["message_has_cidr_value"]) for t in ("a1", "a2", "a3")])
for r in res:
    if not r["ok"]:
        print("FAIL", r["part"], r["seed"], r["name"], str(r["detail"])[:160])
