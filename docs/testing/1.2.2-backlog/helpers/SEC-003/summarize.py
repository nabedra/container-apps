#!/usr/bin/env python3
"""SEC-003: tables from the seeds.jsonl and run.log of one run.   summarize.py RUN_DIR > summary.txt"""
import collections
import gzip
import json
import os
import re
import statistics
import sys

d = sys.argv[1]
path = os.path.join(d, "seeds.jsonl.gz") if os.path.exists(os.path.join(d, "seeds.jsonl.gz")) else os.path.join(d, "seeds.jsonl")
opener = gzip.open if path.endswith(".gz") else open
rows = [json.loads(line) for line in opener(path, "rt")]


def stats(xs):
    xs = [x for x in xs if x is not None]
    return f"n={len(xs)} min {min(xs):.2f} median {statistics.median(xs):.2f} max {max(xs):.2f}" if xs else "n=0"


for phase in ("main", "control", "second"):
    rs = sorted((r for r in rows if r["phase"] == phase), key=lambda r: r["seed"])
    if not rs:
        continue
    print(f"== phase {phase}: {len(rs)} seeds")
    if phase in ("main", "control"):
        print("seed role       first-via retry-via flavor retry-exit retry-s  record           cut-at       revoke-at    gone-s  replays          reach(before,after) uptime(start)")
        for r in rs:
            p = r["plan"]
            rp = r.get("replays")
            rps = "/".join(str(v["status"]) for v in rp.values()) if rp else "-"
            rb = r.get("reachable_before_after") or {}
            reach = next(iter(rb.values()), None)
            print(f"{r['seed']:>4} {p['role']:10s} {p['first_via']:9s} {p['retry_via']:9s} {r.get('flavor','-'):6s} {str(r.get('retry_exit')):10s} {r.get('retry_seconds','-'):<7} "
                  f"{r.get('record','-')} {r.get('cut_at','-'):12s} {r.get('revoke_at','-'):12s} {str(r.get('token_gone_everywhere_s','-')):7s} {rps:16s} {str(reach):12s} "
                  f"{re.sub(r'.*load average: ', '', r['uptime_start'])}")
        print("retry seconds (release of the retry to the end of `nca join`):", stats([r.get("retry_seconds") for r in rs]))
        print("flavor:", dict(collections.Counter(r.get("flavor") for r in rs)), " retry controller:", dict(sorted(collections.Counter(r["plan"]["retry_via"] for r in rs).items())),
              " first controller:", dict(sorted(collections.Counter(r["plan"]["first_via"] for r in rs).items())), " roles:", dict(collections.Counter(r["plan"]["role"] for r in rs)))
        print("leader at start/end:", dict(collections.Counter((r.get("leader_start"), r.get("leader_end")) for r in rs)))
        if phase == "main":
            n = 0
            for r in rs:
                keys = (r.get("disk_after_retry") or {}).get("identity_keys")
                n += 1 if keys == ["install_id", "key.pem", "reserve"] else 0
            print(f"joiner identity keys after the retry equal [install_id, key.pem, reserve]: {n} of {len(rs)}")
            print("token gone from all 5 controllers, seconds after tokens.revoke returned:", stats([r.get("token_gone_everywhere_s") for r in rs]))
            ps = [p for r in rs for p in r.get("polls", [])]
            print(f"looks: {len(ps)} (7 per seed); joined values seen: {sorted({v for p in ps for v in p['joined'].values()})}; API states seen: {sorted({v for p in ps for v in p['api_state'].values()})};"
                  f" raft roles seen: {sorted({str(v) for p in ps for v in p['api_raft_role'].values()})}; allocations seen: {sorted({v for p in ps for v in p['alloc'].values()})};"
                  f" joined events seen: {sorted({v for p in ps for v in p['joined_events'].values()})}")
            print("reachable at the last look:", dict(collections.Counter(v for r in rs for v in r["polls"][-1].get("reachable", {}).values())))
            print("looks at (s after the refusal):", sorted({round(p["at"]) for p in ps}))
            print("removed afterwards:", dict(collections.Counter(str(r.get("removed")) for r in rs)))
        else:
            print("record joined, seconds after the retry ended:", stats([r.get("joined_after_s") for r in rs]))
    else:
        print("seed role       join-via revoke-via join-exit join-s record           looks")
        for r in rs:
            p = r["plan"]
            ps = r.get("polls", [])
            st = {v for q in ps for v in q["state"].values()}
            re_ = {v for q in ps for v in q["reachable"].values()}
            print(f"{r['seed']:>4} {p['role']:10s} {p['second_join_via']:8s} {p['second_revoke_via']:11s} {str(r.get('join_exit')):9s} {r.get('join_seconds'):<6} {r.get('record')} "
                  f"{len(ps)} looks, states {sorted(st)}, reachable {sorted(re_)}, last_seen {ps[0]['last_seen'] if ps else None} -> {ps[-1]['last_seen'] if ps else None}")
        print("join seconds:", stats([r.get("join_seconds") for r in rs]))
        adv = [(q[-1]["last_seen"] - next(x["last_seen"] for x in q if x["last_seen"] is not None)) / 1000 for q in (r["polls"] for r in rs) if q]
        print("last_seen advance between the first look that has one and the last look, seconds:", stats(adv))
        print("removed afterwards:", dict(collections.Counter(str(r.get("removed")) for r in rs)))
    print("uptime at the first seed:", rs[0]["uptime_start"])
    print("uptime at the end of the last seed:", rs[-1].get("uptime_end"))
    print()

log = os.path.join(d, "run.log")
if os.path.exists(log):
    res = collections.defaultdict(lambda: [0, 0])
    for line in open(log):
        m = re.match(r".*?\] (PASS|FAIL) \[(\S+) (\S+)\]", line)
        if m:
            res[(m.group(2), m.group(3))][0 if m.group(1) == "PASS" else 1] += 1
    print("== expectations (phase, id: held, failed)")
    for k in sorted(res):
        print(f"  {k[0]:8s} {k[1]:3s} {res[k][0]:4d} {res[k][1]:4d}")
    print("  total held", sum(v[0] for v in res.values()), "failed", sum(v[1] for v in res.values()))
