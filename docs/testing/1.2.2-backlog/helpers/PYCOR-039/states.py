import sys, csv
for name in sys.argv[1:]:
    rows=[r for r in csv.DictReader(open(name), delimiter="\t") if r["desired"]]
    runs=[]; cur=None
    for r in rows:
        if r["state"]!="ready":
            if cur is None: cur=[r["t0"], r["t0"], r["state"], set(), r["phase"]]
            cur[1]=r["t0"]; cur[3].add((r["desired"], r["ready"], r["gen"]))
        else:
            if cur: runs.append(cur); cur=None
    if cur: runs.append(cur)
    print(name)
    for a,b,s,ds,ph in runs: print("  ", a, b, s, sorted(ds), ph)
