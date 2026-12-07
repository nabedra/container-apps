"""Summarise an ft036_live.py JSONL: per phase and machine the calls, failures, slowest call and missing fields, and the
view-age growth between consecutive calls on the cut-off member (m5, phase 2)."""
import collections
import json
import sys

rows = [json.loads(l) for l in open(sys.argv[1])]
samples = [r for r in rows if r.get("kind") == "sample"]
by = collections.defaultdict(list)
for r in samples:
    by[(r["phase"], r["machine"])].append(r)
for (phase, m), rs in sorted(by.items()):
    bad_rc = [r for r in rs if r["rc"] != 0]
    slow = [r for r in rs if r["ms"] is None or r["ms"] > 2000]
    nofield = [r for r in rs if not r.get("role") or r.get("view_age_ms") is None or not (r.get("leader") or r.get("leader_addr"))]
    mx = max((r["ms"] for r in rs if r["ms"] is not None), default=None)
    roles = sorted({r.get("role") for r in rs if r.get("role")})
    print(f"{phase} {m}: calls={len(rs)} rc!=0={len(bad_rc)} over2s={len(slow)} missing_field={len(nofield)} max_ms={mx} roles={roles}")
for m in ("m5", "m4", "m1"):
    rs = [r for r in by.get(("phase2", m), []) if r.get("view_age_ms") is not None]
    d = []
    for a, b in zip(rs, rs[1:]):
        d.append(round((b["view_age_ms"] - a["view_age_ms"]) / 1000.0, 2))
    inside = sum(1 for x in d if 8.0 <= x <= 12.0)
    print(f"phase2 {m} view_age growth per call (s): n={len(d)} within 10+-2 s: {inside}; min={min(d, default=None)} max={max(d, default=None)}")
    if m == "m5":
        print("  deltas:", d)
        print("  first/last view_age_ms:", rs[0]["view_age_ms"] if rs else None, rs[-1]["view_age_ms"] if rs else None)
for r in rows:
    if r.get("kind") == "event":
        print("event", r["t"], r["what"], {k: v for k, v in r.items() if k not in ("kind", "t", "what")})
