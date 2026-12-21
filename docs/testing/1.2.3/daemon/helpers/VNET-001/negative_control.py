#!/usr/bin/env python3
"""VNET-001 negative control: step 2 only (a client outside the cluster downloads 50 MiB from sink through its
route), against machines that run the build of `every-peer-is-a-pod.patch`. The cluster, its pods and its receiver are
those of `run.sh up` / `run.sh check`; with the unmutated build the same step gave egress_bytes of sink in 50..55 MiB
and private_bytes below 1 MiB. Run: VNET_WORK=... VNET_OUT=<dir> VNET_PREFIX=nca-rel-vnet VNET_SUBNET=172.31.236 python3 negative_control.py
"""

import time

import vnet001 as v


def main():
    v.say("negative control: step 2 on the build that classifies every peer as a pod")
    v.mx("m2", "nca", "--version", check=False)
    for m in v.IPS:
        v.say(f"{m}: nca binary sha256 " + v.mx(m, "sh", "-c", "sha256sum /usr/local/bin/nca").stdout.split()[0])
    v.CL.deploy(*v.declarations(["src"]))
    v.wait_for(240, "sink ready", lambda: len(v.pods_of("sink")) == 1)
    sink = v.pod_container("sink")
    v.say(f"sink pod {sink[3]} on {sink[0]} container {sink[1]} address {sink[2]}")
    v.wait_for(120, "reports with sink", v._first_reports)
    time.sleep(2 * v.EVERY_S + 2)
    before = v.snapshot()
    x = v.run_xfer(None, "get", f"http://{v.IPS['m1']}/down?mib=50", 50, v.ROUTE_HOST)
    v.wait_reports(int(time.time() * 1000), apps=("sink",))
    g, new = v.growth(before, apps=("sink",))
    spec = [("sink", "egress_bytes", "window", 50, 55), ("sink", "private_bytes", "below", 0, 1)]
    v.record(2, "(negative control, every peer a pod) a client outside the cluster downloads 50 MiB from sink through its route", [
        f"transfer: {x['bytes']} bytes read in {x['secs']} s, answer {x['status']}",
        *v.report_growth(g, spec), *v.other_quantities(g, {(a, q) for a, q, *_ in spec})])
    v.nft_state("mutant-step2")
    v.save("nft-meter-mutant-rules-m2.txt", v.mx("m2", "nft", "list", "chain", "inet", "nca_meter", "sent").stdout
           + v.mx("m2", "nft", "list", "chain", "inet", "nca_meter", "received").stdout)
    rows, batches, recs = v.received()
    v.save("negative-control-batches.ndjson", "".join(__import__("json").dumps(r) + "\n" for r in rows))
    v.CL.close()


if __name__ == "__main__":
    main()
