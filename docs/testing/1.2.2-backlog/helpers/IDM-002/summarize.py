#!/usr/bin/env python3
"""Tables of an IDM-002 run for the note: python3 summarize.py ASSET_DIR > summary.txt"""
import collections
import gzip
import json
import statistics
import sys
from pathlib import Path

d = Path(sys.argv[1])
seeds = [json.loads(line) for line in gzip.open(d / "seeds.jsonl.gz", "rt")]
rows = [line.rstrip("\n").split("\t", 3) for line in open(d / "cases.tsv")][1:]
by = collections.OrderedDict()
for seed, name, ok, detail in rows:
    by.setdefault(name, [0, 0])[0 if ok == "PASS" else 1] += 1
print("expectation rows (pass, fail):", dict(by), "total", len(rows))
fails = [(s, n) for s, n, ok, _ in rows if ok != "PASS"]
print("failing rows:", fails)


def q(xs):
    xs = sorted(xs)
    return f"min {xs[0]:.3f} median {statistics.median(xs):.3f} max {xs[-1]:.3f}" if xs else "none"


print("seeds:", len(seeds))
print("time to live of the token (s):", dict(collections.Counter(s["ttl_s"] for s in seeds)))
print("controller of the first request:", dict(collections.Counter(s["first"] for s in seeds)))
print("controller that issued the invite:", dict(collections.Counter(s["issuer"] for s in seeds)))
print("members of the 250 retries:", dict(collections.Counter(m for s in seeds for m in s["retry_members"])))
print("members of retry 5 (after expiry):", dict(collections.Counter(s["retry_members"][4] for s in seeds)))
print("seeds whose retries cover m1, m2 and m4:", sum(1 for s in seeds if set(s["retry_members"]) == {"m1", "m2", "m4"}))
print("seeds whose retries do not use the first request's member:", sum(1 for s in seeds if s["first"] not in s["retry_members"]))
print("seeds in which retry 1 is through the first request's member:", sum(1 for s in seeds if s["retry_members"][0] == s["first"]))
seen = [v for s in seeds for v in (s.get("commit_seen_after_first_s") or {}).values()]
print("commit seen on a controller after the first request (s):", q(seen))
late = [r["t_send"] - int(s["before"]["m1"]["token"]["expires_at"]) / 1000 for s in seeds if s.get("retries") for r in s["retries"][4:5]]
print("retry 5 sent after the token's expires_at (s):", q(late))
early = [int(s["before"]["m1"]["token"]["expires_at"]) / 1000 - r["t_send"] for s in seeds if s.get("retries") for r in s["retries"][:4]]
print("retries 1 to 4 sent before expires_at, margin (s):", q(early))
rl = []
for s in seeds:
    for e in s.get("relay_entries", []):
        if e.get("t_answer") and e.get("t_forward"):
            rl.append(e["t_answer"] - e["t_forward"])
print("controller's time to answer a join request, as seen by the relay (s):", q(rl))
print("first request, answers not delivered:", sum(1 for s in seeds if s.get("relay_entries") and s["relay_entries"][0].get("delivered") is False),
      "; client bytes received:", sum(s["first_request"]["received"] for s in seeds if s.get("first_request")))
print("relay entries per seed:", dict(collections.Counter(len(s.get("relay_entries", [])) for s in seeds)))
print("statuses of the 6 requests of each seed:", dict(collections.Counter(
    tuple([e.get("status") for e in s.get("relay_entries", [])]) for s in seeds)))
print("machine ids in the 6 answers (distinct per seed):", dict(collections.Counter(len({a["machine"] for a in s.get("answers", [])}) for s in seeds)))
print("blocks in the 6 answers (distinct per seed):", dict(collections.Counter(len({a["block"] for a in s.get("answers", [])}) for s in seeds)))
print("certificate subjects (distinct per seed):", dict(collections.Counter(len({a["subject"] for a in s.get("answers", [])}) for s in seeds)))
print("certificate serials (distinct per seed):", dict(collections.Counter(len({a["serial"] for a in s.get("answers", [])}) for s in seeds)))
print("uses_left on 3 controllers, before / after first / after retries:", dict(collections.Counter(
    (s["before"]["m1"]["token"]["uses_left"],
     "".join(sorted({s["after_first"][m]["token"]["uses_left"] for m in s["after_first"]})),
     "".join(sorted({s["final"][m]["token"]["uses_left"] for m in s["final"]}))) for s in seeds if s.get("final"))))
print("API lists the token after expiry:", dict(collections.Counter(
    tuple(bool(v) for v in s["api"]["token_after_expiry"].values()) for s in seeds if s.get("api"))))
print("load average at the start / end of a seed:", q([float(s["uptime_start"]) for s in seeds]), "/", q([float(s["uptime_end"]) for s in seeds]))
errs = [(s["seed"], s["errors"]) for s in seeds if s["errors"]]
inv = sorted(((s["invite_s"] if "invite_s" in s else round(s["issued_at"] - (int(s["expires_at_issue"]) / 1000 - s["ttl_s"]), 2), s["seed"])
              for s in seeds if s.get("issued_at")), reverse=True)
print("invite and confirm took (s; measured around the two calls, or for the first run from the token's expires_at minus its time to live "
      "to the end of the confirm), 4 longest (s, seed):", inv[:4], "median", inv[len(inv) // 2][0] if inv else None)
print("seeds with a harness exception:", errs)
print()
print("seed first retries ttl machine block uses(before/first/final)")
for s in sorted(seeds, key=lambda x: x["seed"]):
    a = (s.get("answers") or [{}])[0]
    print(s["seed"], s["first"], ",".join(s["retry_members"]), s["ttl_s"], a.get("machine"), a.get("block"),
          s["before"]["m1"]["token"]["uses_left"] if s.get("before") else None)
