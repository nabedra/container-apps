import gzip, json, sys
d = sys.argv[1]
rows = [json.loads(l) for l in gzip.open(f"{d}/requests.jsonl.gz", "rt")]
faults = {}
import os
for f in sorted(os.listdir(f"{d}/faults")):
    j = json.load(open(f"{d}/faults/{f}"))
    faults[j["name"]] = (j["t_issue"], j.get("t_end", j["t_issue"]))
d1_start = None
bad = [x for x in rows if x["m"] == "m2" and not (200 <= x.get("code", 0) < 300 and x.get("body", "").startswith("route-%s " % x["r"]))]
for x in sorted(bad, key=lambda x: x["t"]):
    where = "outside any window"
    for n, (a, b) in faults.items():
        if a - 12 <= x["t"] <= b + 6:
            where = "%s %+.1f s" % (n, x["t"] - a)
    print(round(x["t"], 1), x["r"], x.get("code"), x.get("err"), x["ms"], where)
print(len(bad), "failures of", len([x for x in rows if x["m"] == "m2"]))
