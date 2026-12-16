#!/usr/bin/env python3
"""SEC-001: prints the socket table of every stored inventory, one line per listener.
    table.py RUN_DIR STATE...   (reads RUN_DIR/STATE/inv-m*.txt)
Columns: namespace, proto, address (wildcard, gateway or literal), port, process. Ephemeral ports are kept as seen."""
import glob
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import inv as I  # noqa: E402

run, states = sys.argv[1], sys.argv[2:]
for st in states:
    for p in sorted(glob.glob(os.path.join(run, st, "inv-m*.txt"))):
        m = os.path.basename(p)[4:-4]
        v = I.load(p)
        print(f"== {st} {m}: {len(v.ns)} namespaces {sorted(v.ns.values())}; gateway {I.gateway_of(v)}; host-network containers {v.hostnet}")
        for scope, label, proto, addr, port, procs in sorted(I.listeners(v), key=lambda r: (r[0] != "root", r[1], r[2], str(r[3]), r[4])):
            print(f"   {label:38} {proto} {addr}:{port} {','.join(procs) or '-'}")
