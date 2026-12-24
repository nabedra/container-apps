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
        ov[r["seed"]] = r["rounds"]
allr = [x for s in ov for x in ov[s]]
m = [x["wire_margin_ms"] for x in allr]
print("rounds", len(allr), "all sent before any answer", sum(v is not None and v > 0 for v in m), "margin ms min/max",
      min((v for v in m if v is not None), default=None), max((v for v in m if v is not None), default=None),
      "call-level overlap ms min/max", min((x["overlap_ms"] for x in allr), default=None), max((x["overlap_ms"] for x in allr), default=None),
      "one request each", all(x["requests"] == [1, 1, 1] for x in allr))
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
print("live cluster revision", b.get(301, {}).get("cluster_revision"), "->", a.get(301, {}).get("cluster_revision"))
# scale-down waits
chk = open(d + "/check.log").read()
waits = [(int(s), int(w), int(c), int(l)) for s, w, c, l in re.findall(r"seed (\d+) \[1\] the next scale-down committed.*?\((\d+) ms, to (\d+); last redeploy answered (\d+) ms after\)", chk)]
ss = [w for s, w, c, l in waits if s != 301]
print("scale-down waits seeds", len(ss), min(ss, default=None), max(ss, default=None), "live", [x for x in waits if x[0] == 301], "counts", sorted({c for s, w, c, l in waits if s != 301}), "last redeploy after", min((l for *_, l in waits), default=None), max((l for *_, l in waits), default=None))
roll = [r for r in R if r["what"] == "rollout"]
def gap(x):
    return max((q["t"] - p["t"] for p, q in zip(x, x[1:])), default=0)
for r in sorted(roll, key=lambda r: r["seed"]):
    x, t0 = r["samples"], r["sent"]
    after = [q for q in x if r["done_ms"] and q["t"] >= r["done_ms"]]
    print("rollout seed", r["seed"], "reads", len(x), "desired", sorted({q["desired"] for q in x}), "max gap ms", gap(x),
          "failed reads", len(r["errors"]), "rollout ms", r["done_ms"] and r["done_ms"] - t0,
          "reads after", len(after), "span after ms", after[-1]["t"] - r["done_ms"] if after else 0,
          "clock same", r["clock"][0] == r["clock"][1])
    last = None
    for q in x:
        k = (q["desired"], q["ready"], q["state"], q["generation"], q["scale"], q["image"][:14])
        if r["seed"] >= 300 and k != last:
            print("   ", round((q["t"] - t0) / 1000, 1), k)
            last = k
print("rollouts", len(roll), "reads", sum(len(r["samples"]) for r in roll),
      "desired values", sorted({q["desired"] for r in roll for q in r["samples"]}))
for r in R:
    if r["what"] == "extra":
        t0, last = r["sent"], None
        print("extra load seed", r["seed"], "added at ms", {n[-12:]: t - t0 for n, t in r["loaded"].items()}, "rollout ms",
              r["done_ms"] and r["done_ms"] - t0, "failed reads", len(r["errors"]), "max gap ms", gap(r["samples"]))
        for q in r["samples"]:
            old = sum(p[1] < q["generation"] for p in q["pods"])
            k = (q["desired"], q["ready"], q["state"], old, len(q["pods"]))
            if k != last:
                print("    t", round((q["t"] - t0) / 1000, 1), "desired", k[0], "ready", k[1], k[2], "old pods", k[3], "pods", k[4])
                last = k
w = [r for r in R if r["what"] == "watch"]
for step in sorted({r["step"] for r in w}):
    n = [v["samples"] for r in w if r["step"] == step for v in r["seen"].values()]
    kinds = {tuple(sorted(x.rsplit("|", 1)[0] for x in v["distinct"])) for r in w if r["step"] == step for v in r["seen"].values()}
    print("watch", step, "seeds", sum(1 for r in w if r["step"] == step), "samples", sum(n), "min per controller", min(n), "pairs", kinds, "distinct sizes", {len(v["distinct"]) for r in w if r["step"] == step for v in r["seen"].values()})
for m in re.findall(r"seed (\d+) \[2 next decision\].*?\(count (\d+), (\d+) ms", chk): pass
nd = [(int(s), int(c), int(t)) for s, c, t in re.findall(r"seed (\d+) \[2 next decision\].*?\(count (\d+), (\d+) ms", chk)]
print("next decision", len(nd), sorted({c for s, c, t in nd if s != 301}), min((t for s, c, t in nd), default=None), max((t for s, c, t in nd), default=None), [x for x in nd if x[0] == 301])
S = json.load(open(d + "/summary.json"))
print("summary", {k: v for k, v in S.items() if k != "failures"})
for f in S["failures"]: print("F", f[:200])
