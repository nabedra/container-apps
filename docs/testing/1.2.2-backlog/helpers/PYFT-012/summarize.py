"""Aggregates of one run for the PYFT-012 note: python summarize.py DIR (DIR holds rows.json.gz written by check.py)."""
import gzip, json, sys, collections
d = sys.argv[1]
rows = sorted(json.load(gzip.open(d + "/rows.json.gz", "rt")), key=lambda r: r["case"])
print("cases", len(rows), "harness errors", sum(1 for r in rows if r["harness_error"]))
vc = collections.Counter()
for r in rows:
    for k, (ok, _) in r["verdicts"].items():
        vc[(k, ok)] += 1
print(sorted(vc.items()))
ev = [r for r in rows if r["kind"] not in ("ref-new", "ref-update")]
pre_started = [r["close"].get("pre_read_started_before_close_s") for r in ev if r["close"].get("pre_read_started_before_close_s") is not None]
pre_done = collections.Counter(r["close"].get("pre_read_done_before_close") for r in ev if r["point"] in ("P2","P3","P4","P5"))
print("pre read start before close min/max", min(pre_started), max(pre_started), "done before close", dict(pre_done))
print("max event pages", max(r["final"]["event_pages"] for r in rows), "total events", sum(len(r["events"]) for r in rows))
conts = [(r["case"], c) for r in rows for c in r["containers"].values()]
newc = [(case, c) for case, c in conts if c.get("inspect")]
print("containers of committed generation inspected", len(newc), "restart_count==0", sum(1 for _, c in newc if c["inspect"].get("restart_count") == 0), "running", sum(1 for _, c in newc if c["inspect"].get("running")))
print("containers total", len(conts), "with bad actions", sum(1 for _, c in conts if set(c["actions"]) & {"die","kill","stop","restart","destroy","oom"} and c["generation"] == next((r["gen_c"] for r in rows if r["case"] == _), None)))
# B1 frames
fr = collections.Counter()
for r in ev:
    c = r["close"]
    f = c["child"]["frames"] if "child" in c else c["frames"]
    for n, v in f.items():
        fr[(r["point"], n, v["func"], v["blocked"])] += 1
for k, v in sorted(fr.items()): print("frames", k, v)
print("P5 frames_age", [round(r["close"]["child"]["frames_age"], 2) for r in ev if r["point"] == "P5"], "exit", [r["close"]["child"]["exit"] for r in ev if r["point"] == "P5"])
print("P5 child lines", [r["close"]["child"]["child_lines"][:2] for r in ev if r["point"] == "P5"][:1])
print("follow open after answer", [round(r["follow_opened_after_answer_s"], 2) for r in ev if r.get("follow_opened_after_answer_s")])
print("watch items before close", sorted(set(r.get("watch_items_before_close") for r in ev if "watch_items_before_close" in r)))
print("worker outcomes", collections.Counter((r["point"], n, w["outcome"][:60]) for r in ev if r["point"] != "P5" for n, w in r["close"]["workers"].items()))
print("requests after close non-deploy", sum(len(r["requests_after_close"]) for r in ev), "stop requests", sum(len(r["stop_requests"]) for r in ev))
print("ready at close pre/post", collections.Counter((r["point"], r["kind"], (r["close"]["pre"].get("deployment") or {}).get("state"), (r["close"]["post"].get("deployment") or {}).get("state")) for r in ev))
print("max load_end", max(r["load_end"][0] for r in rows), "max load_start", max(r["load_start"][0] for r in rows))
print("events types per case new", collections.Counter(tuple(sorted(collections.Counter(e["type"] for e in r["events"]).items())) for r in rows if r["kind"] == "new").most_common(3))
print("events types per case update", collections.Counter(tuple(sorted(collections.Counter(e["type"] for e in r["events"]).items())) for r in rows if r["kind"] == "update").most_common(3))
print("KR", [ (r["case"], r["verdicts"]["KR"]) for r in rows if "KR" in r["verdicts"]])
