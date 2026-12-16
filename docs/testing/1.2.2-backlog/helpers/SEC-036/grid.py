#!/usr/bin/env python3
"""A text grid of one matrix file (``matrix-<tag>.json`` of ``matrix.py``), and the list of its cells that differ from the
expectation. Usage: grid.py MATRIX.json TITLE GRID_OUT [FAILING_OUT]. Public facts only."""

import json
import sys


def main():
    cells = json.load(open(sys.argv[1]))
    title, out = sys.argv[2], sys.argv[3]
    creds, rows = [], []
    for c in cells:
        if c["cred"] not in creds:
            creds.append(c["cred"])
        if c["row"] not in rows:
            rows.append(c["row"])
    by = {(c["row"], c["cred"]): c for c in cells}
    bad = [c for c in cells if not c["match"]]
    lines = [title, f"cells: {len(cells)}, as expected: {len(cells) - len(bad)}", "", "columns:"]
    lines += [f"  c{i + 1:<2} {n}" for i, n in enumerate(creds)]
    lines += ["", "each cell is the HTTP status the request received, TLS = the handshake was refused (no HTTP answer); * = differs from the expectation", ""]
    width = max(len(r) for r in rows) + 2
    lines.append("row".ljust(width) + " ".join(f"c{i + 1:<3}" for i in range(len(creds))))
    for r in rows:
        cs = []
        for n in creds:
            c = by.get((r, n))
            s = "-" if c is None else ("TLS" if c["kind"] != "http" else str(c["status"]))
            cs.append((s + ("*" if c is not None and not c["match"] else "")).ljust(4))
        lines.append(r.ljust(width) + " ".join(cs))
    open(out, "w").write("\n".join(lines) + "\n")
    if len(sys.argv) > 4:
        with open(sys.argv[4], "w") as f:
            for c in bad:
                f.write(f"{c['row']} | {c['cred']} | expected {c['expected']} | observed {c['kind'] if c['kind'] != 'http' else c['status']} {c['message']}\n")


if __name__ == "__main__":
    main()
