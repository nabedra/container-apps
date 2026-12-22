import csv, gzip, json, sys, collections, re
d = sys.argv[1]
rows = list(csv.DictReader(open(d + "/table.tsv"), delimiter="\t"))
print("rows", len(rows), "bad", [(r["seed"], r["step"], r["status_desired"]) for r in rows if r["expected"] != r["status_desired"]])
steps = collections.OrderedDict()
for r in rows:
    k = re.sub(r" (sequential deploy|concurrent round) \d+", r" \1 N", r["step"])
    steps.setdefault((k, r["seed"] == "301"), []).append(r)
for (k, live), v in steps.items():
    print("LIVE" if live else "SEEDS", "|", k, "| n", len(v), "| expected", sorted({x["expected"] for x in v}), "read", sorted({x["status_desired"] for x in v}),
          "ready", sorted({x["ready"] for x in v}), "scale", sorted({x["get_scale"] for x in v}), "img", sorted({x["image"][:14] for x in v}))
R = [json.loads(l) for l in gzip.open(d + "/raw.jsonl.gz", "rt")]
ov = {}
for r in R:
    if r["what"] == "rounds":
        ov[r["seed"]] = [x["overlap_ms"] for x in r["rounds"]]
allv = [v for s in ov for v in ov[s] if s != 301]
print("rounds seeds", len(allv), "overlapping", sum(v >= 0 for v in allv), "negative", [(s, i + 1, v) for s in sorted(ov) for i, v in enumerate(ov[s]) if v < 0])
print("zero-ms overlaps", sum(v == 0 for v in allv), "live", ov.get(301))
print("seeds with all 5 overlapping", sorted(s for s in ov if s != 301 and min(ov[s]) >= 0))
# deploy durations
dur = [r["answered"] - r["sent"] for r in R if r["what"] == "deploy" and r["action"] == "unchanged"]
dur.sort(); print("identical deploys", len(dur), "ms median", dur[len(dur)//2], "max", dur[-1])
print("actions", collections.Counter((r["action"]) for r in R if r["what"] == "deploy"))
# before / after
b = {(r["seed"]): r for r in R if r["what"] == "before"}
a = {(r["seed"]): r for r in R if r["what"] == "after"}
print("seeds with before/after", len(b), len(a))
print("ids equal", all(b[s]["pods"] == a[s]["pods"] for s in b), "containers equal", all(b[s]["containers"] == a[s]["containers"] for s in b),
      "clock equal", all(b[s]["clock"] == a[s]["clock"] for s in b), "rev equal", all(b[s]["revision"] == a[s]["revision"] and b[s]["history"] == a[s]["history"] for s in b),
      "events", sum(len(a[s]["events"]) for s in a), "samples", sum(len(a[s]["samples"]) for s in a), "sample values", sorted({x[2] for s in a for x in a[s]["samples"]}))
print("live cluster revision", b[301]["cluster_revision"], "->", a[301]["cluster_revision"])
# scale-down waits
chk = open(d + "/check.log").read()
waits = [(int(s), int(w), int(c), int(l)) for s, w, c, l in re.findall(r"seed (\d+) \[1\] the next scale-down committed.*?\((\d+) ms, to (\d+); last redeploy answered (\d+) ms after\)", chk)]
ss = [w for s, w, c, l in waits if s != 301]
print("scale-down waits seeds", len(ss), min(ss), max(ss), "live", [x for x in waits if x[0] == 301], "counts", sorted({c for s, w, c, l in waits if s != 301}), "last redeploy after", min(l for *_, l in waits), max(l for *_, l in waits))
roll = [r for r in R if r["what"] == "rollout"]
print("rollouts", len(roll), "samples seeds", sum(len(r["samples"]) for r in roll if r["seed"] != 301), "desired values seeds", sorted({x[1] for r in roll if r["seed"] != 301 for x in r["samples"]}))
for r in roll:
    if r["seed"] == 301:
        s = r["samples"]; t0 = s[0][0]; last = None
        for x in s:
            k = tuple(x[1:])
            if k != last: print("  live rollout", round((x[0]-t0)/1000, 1), k); last = k
w = [r for r in R if r["what"] == "watch"]
for step in sorted({r["step"] for r in w}):
    n = [v["samples"] for r in w if r["step"] == step for v in r["seen"].values()]
    kinds = {tuple(sorted(x.rsplit("|", 1)[0] for x in v["distinct"])) for r in w if r["step"] == step for v in r["seen"].values()}
    print("watch", step, "seeds", sum(1 for r in w if r["step"] == step), "samples", sum(n), "min per controller", min(n), "pairs", kinds, "distinct sizes", {len(v["distinct"]) for r in w if r["step"] == step for v in r["seen"].values()})
for m in re.findall(r"seed (\d+) \[2 next decision\].*?\(count (\d+), (\d+) ms", chk): pass
nd = [(int(s), int(c), int(t)) for s, c, t in re.findall(r"seed (\d+) \[2 next decision\].*?\(count (\d+), (\d+) ms", chk)]
print("next decision", len(nd), sorted({c for s, c, t in nd if s != 301}), min(t for s, c, t in nd), max(t for s, c, t in nd), [x for x in nd if x[0] == 301])
S = json.load(open(d + "/summary.json"))
print("summary", {k: v for k, v in S.items() if k != "failures"})
for f in S["failures"]: print("F", f[:200])
