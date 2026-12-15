#!/usr/bin/env python3
"""COR-073 diagnosis, run once after run.py failed the maximum-size datagram check (not a criterion of the record).

On the cluster run.py left up: the same 3 sender/receiver pairs, 100 datagrams with IP_PMTUDISC_DO of
(pod MTU - 28 - 30) = 1392 bytes, i.e. IP packets of 1420 bytes (the MTU of the overlay device nca-wg), then
1 datagram of 1393 bytes (1421-byte packet). Usage: diag.py OUT_FILE   (same environment as run.py)."""
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

RING = [("pa", "pb"), ("pb", "pc"), ("pc", "pa")]
HOME = {"pa": "m1", "pb": "m2", "pc": "m3"}


def cid(m, app):
    ids = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", "label=nca.alloc").split()
    for c in json.loads(live.mx(m, "docker", "inspect", *ids)):
        if c["Config"]["Labels"].get("nca.alloc", "").split("/")[0] == app:
            return c["Id"]


def run(m, c, *a):
    return json.loads(live.mx(m, "docker", "exec", c, "python", "-u", "/opt/t/pod.py", *a).strip().splitlines()[-1])


out = []
for s, r in RING:
    sm, rm = HOME[s], HOME[r]
    cs, cr = cid(sm, s), cid(rm, r)
    row = {"pair": f"{s}({sm}) -> {r}({rm})"}
    row["udp_1392"] = run(sm, cs, "udp", f"{r}.internal", f"D14{s[-1]}", "100", "-30")
    row["udp_1393"] = run(sm, cs, "udp", f"{r}.internal", f"D15{s[-1]}", "1", "-29")
    time.sleep(1)
    row["recv_1392"] = run(rm, cr, "report", f"D14{s[-1]}")
    row["recv_1393"] = run(rm, cr, "report", f"D15{s[-1]}")
    out.append(row)
    print(json.dumps(row), flush=True)
json.dump(out, open(sys.argv[1], "w"), indent=1)
