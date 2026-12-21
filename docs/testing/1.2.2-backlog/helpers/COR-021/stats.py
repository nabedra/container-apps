"""COR-021: counts from the raw logs of a walk run (requests.jsonl.gz and results.json.gz in DIR).

    python3 -I stats.py DIR
"""
import collections
import gzip
import json
import sys

a = sys.argv[1].rstrip("/") + "/"
rows = [json.loads(l) for l in gzip.open(a + "requests.jsonl.gz", "rt")]
# seed, route, limit, walk, page, machine, status, start_ms, dur_ms, n_items, has_token
walks = collections.defaultdict(list)
for r in rows:
    if r[3] in ("A", "B", "N") and r[2] != 1000:
        walks[(r[0], r[1], r[2], r[3])].append(r)
print("walk instances", len(walks))
cross = sum(len(v) - 1 for v in walks.values())
print("pages fetched with a token (page>0) in the A/B/N walks:", cross)
bad = sum(1 for v in walks.values() for i in range(1, len(v)) if v[i][5] == v[i - 1][5])
print("consecutive same-controller:", bad)
per = collections.defaultdict(lambda: collections.Counter())
for (s, route, lim, w), v in walks.items():
    per[(route, lim)]["pages"] += len(v)
    per[(route, lim)]["walks"] += 1
for route in ("machines", "apps", "events", "pods"):
    print(route, {str(k[1]): (dict(c)) for k, c in per.items() if k[0] == route})
tot_pages = sum(len(v) for v in walks.values())
print("pages in A/B/N walks:", tot_pages)
# by limit
bl = collections.Counter()
for (s, route, lim, w), v in walks.items():
    bl[str(lim)] += len(v)
print(dict(bl))
d = [r[8] for r in rows]
d.sort()
print("duration ms median/p99/max", d[len(d)//2], d[int(len(d)*.99)], d[-1])
# events default pages
ev = [v for (s, route, lim, w), v in walks.items() if route == "events" and w == "N"]
print("events no-limit walks", len(ev), "page sizes of first", [r[9] for r in ev[0]])
last_null = all(v[-1][10] is False and all(r[10] for r in v[:-1]) for v in walks.values())
print("every walk: last token null, others present:", last_null)
sizes_ok = True
for (s, route, lim, w), v in walks.items():
    eff = 100 if lim == "none" else lim
    if any(r[9] != eff for r in v[:-1]):
        sizes_ok = False
print("every non-last page holds exactly the limit:", sizes_ok)
# pairs of requests in the logs for X
x = [r for r in rows if r[3] == "X"]
print("X rows", len(x))
# overlap: not needed
res = json.load(gzip.open(a + "results.json.gz", "rt"))
print("retries", sum(s["retries"] for s in res["seeds"]), "quiet", all(s["quiet"] for s in res["seeds"]))
print("events before/after per seed:", {(s["newest_event_before"], s["newest_event_after"]) for s in res["seeds"]})
print("seeds:", [s["seed"] for s in res["seeds"]], "route order seed1:", res["seeds"][0]["route_order"])
print("started/ended seed 1", res["seeds"][0]["started"], res["seeds"][0]["ended"])
