#!/usr/bin/env python3
"""COR-024: read the saved answers of a run again and count what the note quotes.

    python3 analyze.py RUN_DIR > RUN_DIR/analysis.txt

For every compared pair it recomputes the differences with NO field left out, and lists which fields differed, on which
route and in how many pairs, so that the fixed list in ``volatile.json`` can be checked against what actually varies:
every raw difference must be a field of that list. Also: status and header statistics.
"""
import collections
import gzip
import json
import re
import sys
from pathlib import Path

run = Path(sys.argv[1])
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import compare  # noqa: E402

pairs = {p["n"]: p for p in json.loads((run / "pairs.json").read_text())}
rows = [json.loads(l) for l in gzip.open(run / "answers.jsonl.gz", "rt")]
raw = collections.defaultdict(lambda: {"pairs": 0, "examples": []})
status_hist = collections.Counter()
header_names = collections.Counter()
header_value_diff = collections.Counter()
volatile = compare.VOLATILE
total = 0
for row in rows:
    p = pairs.get(row["n"])
    if p is None or "sock" not in row or "tls" not in row:
        continue
    total += 1
    s, t = row["sock"], row["tls"]
    status_hist[(s["status"], t["status"])] += 1
    hs, ht = {}, {}
    for k, v in s["headers"]:
        hs.setdefault(k, []).append(v)
    for k, v in t["headers"]:
        ht.setdefault(k, []).append(v)
    for k in set(hs) | set(ht):
        header_names[k] += 1
        if hs.get(k) != ht.get(k) and k != "content-length":
            header_value_diff[k] += 1
    if p["group"] == "local-only" or s["body"] is None or t["body"] is None:
        continue          # the reserved routes differ by design and are reported apart
    try:
        a, b = json.loads(s["body"]), json.loads(t["body"])
        docs = [(a, b)]
    except ValueError:
        try:
            docs = [(json.loads(x), json.loads(y)) for x, y in zip(s["body"].splitlines(), t["body"].splitlines()) if x and y]
        except ValueError:
            continue
    for a, b in docs:
        out = []
        compare._walk(a, b, "", out, set(), set())
        for d in out:
            key = re.sub(r"\[\d+\]", "[]", d["path"])
            tag = (p["template"], key)
            raw[tag]["pairs"] += 1
            if len(raw[tag]["examples"]) < 1:
                raw[tag]["examples"].append({"sock": str(d["sock"])[:60], "tls": str(d["tls"])[:60]})

print(f"pairs with both answers kept: {total}")
print("status pairs (socket, tls):", dict(sorted(status_hist.items())))
print("header names seen:", dict(header_names))
print("header names whose value differed in some pair (content-length judged with the body):", dict(header_value_diff))
print()
print("raw body differences (no field left out), per route template and field:")
listed = set(volatile["body_paths"])
for (template, key), v in sorted(raw.items()):
    name = key.split(".")[-1]
    declared = key in listed or name in volatile["by_route"].get(template, []) or key.split(".")[-1] in volatile["by_route"].get(template, [])
    print(f"  {template:36s} {key:34s} pairs {v['pairs']:3d}  declared {declared!s:5s}  e.g. {v['examples'][0]}")
