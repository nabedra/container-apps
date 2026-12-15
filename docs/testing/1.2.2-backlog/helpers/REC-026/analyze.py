#!/usr/bin/env python3
"""REC-026, after the run: a second look at readings.json (the saved answers). Not part of the check and it
changes no verdict; it reads files only.

    analyze.py readings.json

1. the baseline: the differences check.py found between the source at the backup and the restored cluster,
2. the same with the volume's read-time `message` left out (a post-hoc view, named as such),
3. the negative controls with the baseline taken away: what the wrong input adds,
4. the events the restore added after the backup's newest event.
"""
import json
import sys

R = json.load(open(sys.argv[1]))
SRC, SRC_LATE, RES0, RES1 = R["source_at_backup"], R["source_after_late_writes"], R["restored_first"], R["restored_settled"]


def normalize(r):
    n = {}
    for k, v in r.items():
        if k == "cluster":
            n[k] = {"id": v["id"], "revision": v["revision"]}
        elif k == "deployments":
            n[k] = {d: ({"deployment_id": b.get("deployment_id"), "revision": b.get("revision")} if "deployment_id" in b else b) for d, b in v.items()}
        elif k in ("machines", "tokens"):
            continue
        elif k == "sdk":
            n[k] = {a: b for a, b in v.items() if a not in ("machines.list", "tokens.list")}
        else:
            n[k] = v
    return n


def jdiff(a, b, path=""):
    if type(a) is not type(b):
        return [(path or ".", a, b)]
    if isinstance(a, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            if k not in a:
                out.append((f"{path}.{k}", "<absent>", b[k]))
            elif k not in b:
                out.append((f"{path}.{k}", a[k], "<absent>"))
            else:
                out += jdiff(a[k], b[k], f"{path}.{k}")
        return out
    if isinstance(a, list):
        out = [(f"{path}[len]", len(a), len(b))] if len(a) != len(b) else []
        for i, (x, y) in enumerate(zip(a, b)):
            out += jdiff(x, y, f"{path}[{i}]")
        return out
    return [] if a == b else [(path, a, b)]


def compare(ref, got):
    newest = ref["events"][-1]["id"]
    g = normalize(got)
    tail = [e for e in g["events"] if e["id"] > newest]
    g["events"] = [e for e in g["events"] if e["id"] <= newest]
    return jdiff(normalize(ref), g), tail


def paths(diff):
    return {p for p, _, _ in diff}


base, tail = compare(SRC, RES0)
print(f"1. restored (first reading) vs source at the backup: {len(base)} differences")
for p, a, b in base:
    print(f"   {p}: {json.dumps(a)} | {json.dumps(b)}")
rest = [d for d in base if not d[0].endswith(".message") or "volumes" not in d[0]]
print(f"2. the same, leaving out the read-time `message` of the retained volume (post hoc, not the check): {len(rest)} differences")

cut = json.loads(json.dumps(SRC))
cut["history:web"] = cut["history:web"][1:]
d2, _ = compare(cut, RES0)
d1, _ = compare(SRC_LATE, RES0)
d3, t3 = compare(dict(SRC, events=SRC["events"][:-1]), RES0)
print(f"3. controls without the baseline's {len(base)} differences:")
print(f"   later writes (source read after the 5 writes): {len(d1) - len(paths(base) & paths(d1))} differences beyond the baseline ({len(d1)} in all)")
print(f"   one revision of `web` removed: {len([d for d in d2 if d[0] not in paths(base)])} beyond the baseline ({len(d2)} in all)")
print(f"   newest event removed: {len([d for d in d3 if d[0] not in paths(base)])} differences beyond the baseline, {len(t3)} events after its newest (the 10 added by the restore and the removed one)")
print(f"4. events after the backup's newest event ({SRC['events'][-1]['id']}), first reading of the restored cluster:")
for e in tail:
    print(f"   {e['id']} {e['type']} machine {e['machine_id']} app {e['app_id']} {json.dumps(e['data'], sort_keys=True)[:140]}")
print(f"   settled reading: {len([e for e in RES1['events'] if e['id'] > SRC['events'][-1]['id']])} events after it")
print("5. the restored cluster's reading up to event", SRC["events"][-1]["id"], "equals the source's event by event:",
      RES0["events"][:len(SRC["events"])] == SRC["events"])

mid = json.loads(json.dumps(SRC))
del mid["events"][30]
d4, _ = compare(mid, RES0)
print(f"6. control: one event in the middle (index 30, id {SRC['events'][30]['id']}) removed from the saved answers: "
      f"{len([d for d in d4 if d[0] not in paths(base)])} differences beyond the baseline ({len(d4)} in all)")
