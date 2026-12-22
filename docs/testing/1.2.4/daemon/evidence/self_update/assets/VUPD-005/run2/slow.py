import gzip, json, pathlib, sys

def read(path):
    p = pathlib.Path(path)
    op = gzip.open if p.suffix == ".gz" else open
    with op(p, "rt") as f:
        return [json.loads(l) for l in f if l.startswith("{")]

def kv(path):
    return dict(l.split("=", 1) for l in pathlib.Path(path).read_text().splitlines() if "=" in l)

for d in sys.argv[1:]:
    d = pathlib.Path(d)
    f = d / "route.jsonl"
    rows = read(f if f.exists() else d / "route.jsonl.gz")
    kill = kv(d / "kill.txt") if (d / "kill.txt").exists() else {}
    start = float(kv(d / "meta.txt")["start"].split()[0])
    k = float(kill["kill_t"]) if "kill_t" in kill else None
    slow = [r for r in rows if r["ms"] > 500]
    print(d, "sent", len(rows), "failed", sum(not r["ok"] for r in rows),
          "max_ms", max(r["ms"] for r in rows),
          ">500ms", len(slow), ">1000ms", sum(r["ms"] > 1000 for r in rows),
          "max_late_ms", max(r.get("late_ms") or 0 for r in rows))
    if k:
        print("  kill at %.3f s after start" % (k - start))
    for r in slow:
        print("   sent %.3f s after start (%+.3f s from kill) ms %s status %s error %s" % (
            r["wall"] - start, r["wall"] - k if k else 0, r["ms"], r["status"], r["error"]))
