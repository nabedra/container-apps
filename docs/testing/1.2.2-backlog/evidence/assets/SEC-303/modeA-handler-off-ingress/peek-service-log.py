import json, collections, datetime
import sys
O = sys.argv[1]
marks = {m["name"]: m["t"] for m in json.load(open(f"{O}/marks.json"))}
w0, w1 = marks["A.start"], marks["A.end"]
for m in ("m3", "m4"):
    rows = []
    try:
        for l in open(f"{O}/machines/{m}/imds-A.log"):
            try: rows.append(json.loads(l))
            except Exception: pass
    except OSError: continue
    print(m, "service log lines", len(rows), "keys", sorted(rows[0].keys()) if rows else None)
    allc = collections.Counter((r["client"], r["listener"], r["method"], r["status"]) for r in rows)
    inw = collections.Counter((r["client"], r["listener"], r["method"], r["status"]) for r in rows if w0 <= r["t"] <= w1)
    print(" whole run by source/listener/method/status:", dict(allc))
    print(" window A:", dict(inw))
    print(" roles in window:", dict(collections.Counter(r["role"] for r in rows if w0 <= r["t"] <= w1)))
