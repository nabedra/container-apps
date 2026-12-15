#!/usr/bin/env python3
"""Pilot, not the check: for every GET case, socket, TLS, socket, TLS in a row; print which fields differ between
the socket and TLS answers, between the two socket answers and between the two TLS answers. Used to see which fields
carry a time of answer, before ``volatile.json`` was fixed."""
import json, sys
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import xport, routes, compare

def main(out):
    fill = json.loads((Path(out) / "fill.json").read_text())
    sock, tls = xport.both()
    xport.prepare_container()
    ids = routes.gather_ids(sock, fill)
    cases = routes.read_cases(ids)
    report = []
    for template, paths in cases.items():
        for p in paths:
            a1, b1, a2, b2 = sock.request("GET", p), tls.request("GET", p), sock.request("GET", p), tls.request("GET", p)
            ab = compare.compare(a1, b1, template)
            aa = compare.compare(a1, a2, template)
            bb = compare.compare(b1, b2, template)
            entry = {"template": template, "path": p, "status": [a1.status, b1.status, a2.status, b2.status],
                     "sock_vs_tls": ab["body_diffs"] + [{"header": h["header"], **{k: v for k, v in h.items() if k != "header"}} for h in ab["header_diffs"]],
                     "sock_vs_sock": [d["path"] for d in aa["body_diffs"]] + [h["header"] for h in aa["header_diffs"]],
                     "tls_vs_tls": [d["path"] for d in bb["body_diffs"]] + [h["header"] for h in bb["header_diffs"]]}
            report.append(entry)
            print(json.dumps(entry)[:700], flush=True)
    Path(out, "pilot.json").write_text(json.dumps(report, indent=1))

main(sys.argv[1])
