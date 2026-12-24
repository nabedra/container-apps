#!/usr/bin/env python3
"""EDGE-010: table and counts from ``records.json``. Usage: ``summary.py OUT_DIR DIR [DIR...]``: the records of the first DIR, with the cases
that a later DIR ran again (the rerun) taken from the later one. Writes ``table.tsv`` and ``summary.txt`` into OUT_DIR."""

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

out = Path(sys.argv[1])
by_case = {}
source = {}
for d in sys.argv[2:]:
    recs = json.loads((Path(d) / "records.json").read_text())
    got = defaultdict(list)
    for r in recs:
        got[r["case"]].append(r)
    for n, rs in got.items():
        by_case[n] = rs
        source[n] = Path(d).name

LAYERS = ("raw", "cli", "sdk")
rows, lines = [], []
cnt = Counter()
classes = defaultdict(Counter)
for n in sorted(by_case):
    rs = {r["layer"]: r for r in by_case[n] if "layer" in r}
    first = next(iter(rs.values()))
    cells = [str(n), first.get("cls", ""), first.get("label", ""), source[n]]
    for layer in LAYERS:
        r = rs.get(layer)
        if not r:
            cells += ["", "", "", ""]
            continue
        a = r["answer"]
        cells += [f"{a.get('status')}/{a.get('code')}" if a["kind"] == "refused" else "ACCEPTED", str(a.get("path")), "yes" if r["path_named"] else "NO",
                  "ok" if r["ok"] else "FAIL"]
        cnt[layer, "invocations"] += 1
        cnt[layer, "refused invalid"] += a["kind"] == "refused" and a.get("code") == "invalid"
        cnt[layer, "path named"] += bool(r["path_named"])
        cnt[layer, "path exact"] += bool(r.get("path_exact"))
        cnt[layer, "no API or stored change"] += not r["api_changed"] and not r["stored_changed"]
        cnt[layer, "revision equal"] += r["revision_before"] == r["revision_after"]
        cnt[layer, "lists equal"] += bool(r["lists_equal"])
        cnt[layer, "no foreground event"] += r["foreground_events"] == 0
        cnt[layer, "no container start"] += r["container_starts"] == 0
        cnt[layer, "meets every rule"] += bool(r["ok"])
        classes[first["cls"]][layer, "ok"] += bool(r["ok"])
        classes[first["cls"]][layer, "n"] += 1
    t = rs.get("twin") or next((r for r in by_case[n] if r.get("layer") == "twin"), None)
    if t:
        cnt["twin", "invocations"] += 1
        cnt["twin", "accepted"] += t["answer"]["kind"] == "accepted"
        cnt["twin", "meets every rule"] += bool(t["ok"])
        cells += ["accepted" if t["answer"]["kind"] == "accepted" else "REFUSED", f"{t['revision_before']}->{t['revision_after']}", "ok" if t["ok"] else "FAIL"]
    rows.append("\t".join(cells))
(out / "table.tsv").write_text("case\tclass\tdefect\tsource\t" + "\t".join(f"{l} answer\t{l} path\t{l} named\t{l} rule" for l in LAYERS)
                               + "\ttwin\ttwin revision\ttwin rule\n" + "\n".join(rows) + "\n")
lines.append(f"cases {len(by_case)}")
for layer in (*LAYERS, "twin"):
    lines.append(layer + ": " + ", ".join(f"{k[1]} {v}" for k, v in sorted(cnt.items()) if k[0] == layer))
lines.append("by class (invocations meeting every rule / invocations): " + "; ".join(
    f"{c} " + " ".join(f"{l} {v[(l, 'ok')]}/{v[(l, 'n')]}" for l in LAYERS) for c, v in sorted(classes.items())))
(out / "summary.txt").write_text("\n".join(lines) + "\n")
print("\n".join(lines))
