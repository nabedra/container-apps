#!/usr/bin/env python3
"""COR-074 side observation: which pods can resolve web.internal. One pod of `web` (busybox httpd, ready), and
the querier app `qry` (4 pods, one per machine) WITHOUT `connects_to`. Each querier asks web.internal every
200 ms for about 20 s; the script prints, per querier machine, the answers it got (a machine's view lists only the
endpoints of apps its pods host or reach through `connects_to` or an ingress route: daemon/src/machine/view.rs).
Usage: reach_demo.py OUT_DIR   (needs PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX)
"""
import collections
import json
import os
import sys
import time

sys.argv = [sys.argv[0], sys.argv[1]]
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run as R  # noqa: E402  (its main is guarded)

live = R.live
OUT = sys.argv[1]
os.makedirs(OUT, exist_ok=True)
cluster = R.cluster_at("m2")
qry = R.App("qry", image=R.IMG_QRY, port=None, scale=4, command=R.qry_command(),
            reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="1s")
cluster.deploy(R.web(1), qry).wait_ready(timeout="300s")
web_pod = cluster.apps.pods("web")[0]
qry_pods = cluster.apps.pods("qry")
print("web pod on", R.machine_of(web_pod), web_pod.addresses, "; qry pods on", sorted(R.machine_of(p) for p in qry_pods))
time.sleep(25)
rows = {}
for m, cid in R.containers_of("qry/").values():
    lines = [json.loads(l) for l in live.mx(m, "docker", "exec", cid, "cat", "/tmp/q.jsonl").splitlines()]
    q = [l for l in lines if l.get("kind") != "meta"]
    rows[m] = collections.Counter((l["rcode"], tuple(l["addrs"])) for l in q[-80:])
    print(m, "last", min(80, len(q)), "answers:", {f"rcode={k[0]} addrs={list(k[1])}": v for k, v in rows[m].items()})
json.dump({m: {f"{k[0]} {list(k[1])}": v for k, v in c.items()} for m, c in rows.items()}, open(os.path.join(OUT, "reach-demo.json"), "w"), indent=1)
