#!/usr/bin/env python3
"""EDGE-306: the answers table of one run, from its records.json. Usage: table.py RUN_DIR > table.tsv"""
import json
import sys
from pathlib import Path

recs = json.loads((Path(sys.argv[1]) / "records.json").read_text())
cols = ["row", "name", "layer", "mode", "expected", "answer", "stage", "http", "code", "path", "revision_before", "revision_after",
        "target_version_before", "target_version_after", "second_version_before", "second_version_after", "api_keys_changed",
        "stored_tables_changed", "apps_list_same", "met"]
print("\t".join(cols))
for r in recs:
    a = r.get("answer") or {}
    n = r["row"]
    vb, va = r.get("versions_before") or {}, r.get("versions_after") or {}
    t, s = f"r{n}", f"s{n}"
    ch = r.get("api_changed")
    st = r.get("stored_changed")
    print("\t".join(str(x) for x in [
        n, r.get("name", ""), r["layer"], r["mode"], r.get("expect", ""), a.get("kind", a.get("error", "")), a.get("stage", ""),
        a.get("status", ""), a.get("code", ""), a.get("path", ""), r.get("revision_before", ""), r.get("revision_after", ""),
        vb.get(t, ""), va.get(t, ""), vb.get(s, ""), va.get(s, ""), len(ch) if ch is not None else "unreadable",
        ",".join(sorted({tb for v in st.values() for tb in v})) if st else (0 if st is not None else "unreadable"),
        r.get("apps_list_unchanged", ""), "yes" if r.get("ok") else "no: " + "; ".join(r.get("problems", []))[:120]]))
