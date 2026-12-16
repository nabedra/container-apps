#!/usr/bin/env python3
"""COR-076, one extra look after the run (not part of the 21): the 7 queries of the record asked by one pod of
``q`` straight to the daemon's resolver on the machine's bridge address, not to the pod's own nameserver
(127.0.0.11, Docker's embedded resolver, which sits between the pod and the daemon). It shows whether the
daemon's answer is the test server's answer byte for byte (apart from the id) and whether the byte
differences of the main set come from the daemon or from Docker's resolver.

Usage: direct.py OUT_DIR   (after run.py; same environment). Writes OUT_DIR/direct.json and prints the comparison.
"""
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

OUT = os.path.abspath(sys.argv[1])
RAW = json.load(open(os.path.join(OUT, "raw.json")))
pod = RAW["chosen"]["q"][0]
m = pod["machine"]
app, slot, alloc = pod["id"].split(":")
cid = live.mx(m, "docker", "ps", "-q", "--no-trunc", "--filter", f"label=nca.alloc={app}/main/{slot}",
              "--filter", f"label=nca.allocated_at={alloc}").split()[0]
resolv = live.mx(m, "docker", "exec", cid, "cat", "/etc/resolv.conf")
gateway = re.search(r"ExtServers: \[([0-9.]+)", resolv).group(1)
out = live.mx(m, "docker", "exec", cid, "python", "/opt/t/dnsq.py", "--server", gateway, "--id-base", hex(5 << 12 | int(m[1:]) << 4),
              "--timeout", "5", *RAW["main_queries"])
direct = json.loads(out)
host = {r["machine"]: r for r in RAW["sets"]["main-q"]["host_runs"]}[m]["data"]["results"]
pod_run = {r["machine"]: r for r in RAW["sets"]["main-q"]["pod_runs"]}[m]["data"]["results"]
rows = []
for i, text in enumerate(RAW["main_queries"]):
    d, h, p = direct["results"][i], host[i], pod_run[i]
    fd, fh, fp = d[d["final"]], h[h["final"]], p[p["final"]]
    rows.append({"query": text, "direct_final": d["final"], "direct_udp_tc": d["udp"]["tc"], "direct_size": fd["size"], "host_size": fh["size"],
                 "via_docker_size": fp["size"], "direct_equals_host_bytes": fd["raw"][4:] == fh["raw"][4:],
                 "via_docker_equals_host_bytes": fp["raw"][4:] == fh["raw"][4:]})
    print(rows[-1])
json.dump({"machine": m, "pod": pod["id"], "server": gateway, "resolv_conf_of_pod": resolv, "rows": rows, "raw": direct}, open(os.path.join(OUT, "direct.json"), "w"), indent=1)
print(f"direct to {gateway} from {pod['id']} on {m}: bytes equal to the host's apart from the id: "
      f"{sum(r['direct_equals_host_bytes'] for r in rows)} of {len(rows)}; through Docker's resolver: {sum(r['via_docker_equals_host_bytes'] for r in rows)} of {len(rows)}")
subprocess.run(["docker", "logs", "--timestamps", f"{live.PREFIX}-dns"], stdout=open(os.path.join(OUT, "server-after-direct.log"), "w"), stderr=subprocess.STDOUT)
