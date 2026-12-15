#!/usr/bin/env python3
"""COR-070: a pod's address comes from the pod block of its machine. Live cluster of three machines.

Deploys app.json (one app, scale 9) and, for every pod, compares the address from independent sources:

  api      Pod.addresses of GET /v3/apps/addr/pods
  cli      the same pod in `nca --json app pods addr` run on m1
  runtime  `docker inspect` on the pod's machine: NetworkSettings.Networks.nca.IPAddress
  netns    the IPv4 addresses of the container's network namespace (`nsenter -t PID -n ip -4 -o addr`)
  bridge   `docker network inspect nca` on the pod's machine_id: Subnet and Gateway
  route    the default route in the container's namespace (`ip -4 route show default`)
  block    the machine's block as committed in the daemon's state.db (`machine.block`), read on every
           machine. The v3 API does not carry the block, so this is the only reading of it.

Per pod the criteria are: api == cli == runtime == the one netns address; the address is a host address
inside the bridge subnet of its machine (not network, broadcast or gateway); the netns prefix length is
the bridge's; the default route is the bridge gateway; the bridge subnet equals the machine's block.
A pod with any false criterion is one mismatch. Cluster level: three machines, every machine hosts at
least 2 of the 9 pods, blocks are disjoint /<prefix> subnets of the pod CIDR, all addresses distinct.
The second sample, WAIT seconds later, must show the same pod ids, addresses and containers.

Usage (on the WSL host, LIVE_PREFIX and LIVE_SUBNET_PREFIX set):
    python3 check.py --mode product|mutant --label NAME --pod-cidr 100.64.0.0/10 --machine-prefix 24 \
        --out DIR [--wait 300] [--settle 60]
Exit 0 when product: zero mismatches in both samples and the cluster checks hold; when mutant: at
least 6 mismatches in the first sample (the check detected the fault).
"""

import argparse
import ipaddress
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import api  # noqa: E402
import live  # noqa: E402

APP = "addr"
MACHINES = ["m1", "m2", "m3"]
LOG = []


def say(line):
    print(line, flush=True)
    LOG.append(line)


def machine_name(machine_id):
    """m<N> of machine id 000...N (the fixture numbers its machines 1..7 and the ids follow)."""
    return f"m{int(machine_id, 16)}"


def deploy():
    text = open(os.path.join(HERE, "app.json")).read().replace("@REGISTRY@", f"{live.SUBNET}.29:5000")
    status, body = api.call("m2", "POST", "/v3/deploy", json.loads(text))
    assert status == 200, (status, body)
    return json.loads(text)


def api_pods():
    status, body = api.call("m2", "GET", f"/v3/apps/{APP}/pods")
    assert status == 200, (status, body)
    return body["items"]


def cli_pods():
    out = live.cli("m1", "app", "pods", APP)
    return out["items"]


def docker_json(machine, *args):
    return json.loads(live.mx(machine, "docker", *args))


def sample():
    """Everything the comparison needs, from every source, as plain data."""
    s = {"at": time.time(), "uptime": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    s["api_machines"] = {m["id"]: m["address"] for m in api.call("m2", "GET", "/v3/machines")[1]["items"]}
    s["api"] = {p["id"]: {"machine_id": p["machine_id"], "slot": p["slot"], "state": p["state"],
                          "addresses": p["addresses"]} for p in api_pods()}
    s["cli"] = {p["id"]: {"machine_id": p["machine_id"], "addresses": p["addresses"]} for p in cli_pods()}
    s["machine"] = {}
    for m in MACHINES:
        net = docker_json(m, "network", "inspect", "nca")[0]
        cfg = net["IPAM"]["Config"]
        iface = live.mx(m, "ip", "-4", "-o", "addr", "show", net["Options"].get("com.docker.network.bridge.name", "nca0"))
        rows = live.mx(m, "sqlite3", "-readonly", "/var/lib/nca/state.db", "select id, block from machine order by id").split()
        containers = []
        ids = live.mx(m, "docker", "ps", "-aq", "--filter", "label=nca.alloc").split()
        for c in (docker_json(m, "inspect", *ids) if ids else []):
            lab = c["Config"]["Labels"]
            pid = c["State"]["Pid"]
            ns_addr = ns_route = None
            if pid:
                ns_addr = live.mx(m, "nsenter", "-t", str(pid), "-n", "ip", "-4", "-o", "addr", "show", check=False)
                ns_route = live.mx(m, "nsenter", "-t", str(pid), "-n", "ip", "-4", "route", "show", "default", check=False)
            nets = c["NetworkSettings"]["Networks"]
            containers.append({
                "id": c["Id"][:12], "name": c["Name"].lstrip("/"), "state": c["State"]["Status"], "pid": pid,
                "alloc": lab.get("nca.alloc"), "allocated_at": lab.get("nca.allocated_at"),
                "networks": sorted(nets), "runtime_addr": (nets.get("nca") or {}).get("IPAddress"),
                "runtime_gateway": (nets.get("nca") or {}).get("Gateway"),
                "ns_addr": ns_addr, "ns_route": ns_route})
        s["machine"][m] = {"subnet": cfg[0]["Subnet"], "gateway": cfg[0].get("Gateway"), "bridge_iface": iface.strip(),
                           "blocks": {r.split("|")[0]: r.split("|")[1] for r in rows}, "containers": containers}
    return s


def parse_ns(c):
    """(set of (address, prefix) of non-loopback interfaces, default gateway or None) of one container."""
    addrs = set()
    for line in (c["ns_addr"] or "").splitlines():
        m = re.match(r"\d+:\s+(\S+)\s+inet\s+(\S+)", line)
        if m and m.group(1) != "lo":
            ip, plen = m.group(2).split("/")
            addrs.add((ip, int(plen)))
    gw = None
    m = re.search(r"default via (\S+)", c["ns_route"] or "")
    if m:
        gw = m.group(1)
    return addrs, gw


def evaluate(s):
    """Per pod: {criterion: bool}. A pod with a false criterion is a mismatch."""
    results = {}
    for pid, pod in sorted(s["api"].items(), key=lambda kv: kv[1]["slot"]):
        r = {}
        mname = machine_name(pod["machine_id"]) if pod["machine_id"] else None
        mach = s["machine"].get(mname)
        addrs = pod["addresses"]
        ip = addrs[0] if len(addrs) == 1 else None
        r["api_has_one_address"] = ip is not None
        r["cli_equals_api"] = s["cli"].get(pid, {}).get("addresses") == addrs and s["cli"].get(pid, {}).get("machine_id") == pod["machine_id"]
        cont = None
        if mach:
            key = (f"{APP}/main/{pod['slot']}", pid.split(":")[2])
            found = [c for c in mach["containers"] if (c["alloc"], c["allocated_at"]) == key]
            cont = found[0] if len(found) == 1 else None
        r["container_found_once_on_machine"] = cont is not None
        r["runtime_equals_api"] = bool(cont) and ip is not None and cont["runtime_addr"] == ip
        if cont:
            ns, gw = parse_ns(cont)
        else:
            ns, gw = set(), None
        r["netns_has_exactly_the_api_address"] = ip is not None and {a for a, _ in ns} == {ip}
        if mach:
            subnet = ipaddress.ip_network(mach["subnet"])
            r["address_in_bridge_subnet_as_host"] = (ip is not None and ipaddress.ip_address(ip) in subnet
                                                     and ipaddress.ip_address(ip) not in (subnet.network_address, subnet.broadcast_address)
                                                     and ip != mach["gateway"])
            r["netns_prefix_is_bridge_prefix"] = bool(ns) and all(p == subnet.prefixlen for _, p in ns)
            r["default_route_is_bridge_gateway"] = gw is not None and gw == mach["gateway"]
            blocks = mach["blocks"]
            r["bridge_subnet_equals_machine_block"] = blocks.get(pod["machine_id"]) == mach["subnet"]
            r["address_in_machine_block"] = ip is not None and blocks.get(pod["machine_id"]) is not None and \
                ipaddress.ip_address(ip) in ipaddress.ip_network(blocks[pod["machine_id"]])
        else:
            for k in ("address_in_bridge_subnet_as_host", "netns_prefix_is_bridge_prefix", "default_route_is_bridge_gateway",
                      "bridge_subnet_equals_machine_block", "address_in_machine_block"):
                r[k] = False
        results[pid] = r
    return results


def cluster_checks(s, args):
    out = {}
    pods = s["api"]
    per = {}
    for p in pods.values():
        per[p["machine_id"]] = per.get(p["machine_id"], 0) + 1
    out["nine_pods"] = len(pods) == 9
    out["three_machines"] = len(s["api_machines"]) == 3
    out["every_machine_hosts_at_least_2"] = len(per) == 3 and min(per.values()) >= 2
    out["pods_per_machine"] = {machine_name(k): v for k, v in sorted(per.items())}
    cidr = ipaddress.ip_network(args.pod_cidr)
    blocks = {mid: ipaddress.ip_network(b) for mid, b in s["machine"]["m1"]["blocks"].items()}
    out["blocks_equal_on_all_three_replicas"] = all(s["machine"][m]["blocks"] == s["machine"]["m1"]["blocks"] for m in MACHINES)
    out["blocks_are_subnets_of_pod_cidr_with_machine_prefix"] = len(blocks) == 3 and all(
        b.subnet_of(cidr) and b.prefixlen == args.machine_prefix for b in blocks.values())
    bl = list(blocks.values())
    out["blocks_disjoint"] = all(not a.overlaps(b) for i, a in enumerate(bl) for b in bl[i + 1:])
    out["bridge_iface_is_gateway_and_prefix_on_every_machine"] = all(
        f"{s['machine'][m]['gateway']}/{ipaddress.ip_network(s['machine'][m]['subnet']).prefixlen}" in s["machine"][m]["bridge_iface"]
        for m in MACHINES)
    addrs = [a for p in pods.values() for a in p["addresses"]]
    out["addresses_distinct"] = len(addrs) == len(set(addrs)) == 9
    out["containers_on_machines_total"] = sum(len(s["machine"][m]["containers"]) for m in MACHINES)
    out["nine_containers"] = out["containers_on_machines_total"] == 9
    return out


def report(label, s, args):
    res = evaluate(s)
    cl = cluster_checks(s, args)
    say(f"-- {label}: {len(res)} pods; {s['uptime']}")
    say("   machine block (state.db) / bridge subnet / gateway: " + "; ".join(
        f"{m} {machine_id(m)} {s['machine'][m]['blocks'].get(machine_id(m))} / {s['machine'][m]['subnet']} / {s['machine'][m]['gateway']}"
        for m in MACHINES))
    comparisons_failed = 0
    mism = 0
    for pid, r in res.items():
        pod = s["api"][pid]
        bad = [k for k, v in r.items() if not v]
        comparisons_failed += len(bad)
        mism += bool(bad)
        cont = next((c for m in MACHINES for c in s["machine"][m]["containers"]
                     if (c["alloc"], c["allocated_at"]) == (f"{APP}/main/{pod['slot']}", pid.split(":")[2])
                     and machine_name(pod["machine_id"]) == m), None)
        ns = parse_ns(cont) if cont else (set(), None)
        say(f"   {pid} {machine_name(pod['machine_id'])} state={pod['state']} api={pod['addresses']} "
            f"cli={s['cli'].get(pid, {}).get('addresses')} runtime={cont and cont['runtime_addr']} "
            f"netns={sorted(ns[0])} route={ns[1]} -> {'MATCH' if not bad else 'MISMATCH ' + ','.join(bad)}")
    say(f"   cluster: {json.dumps(cl, sort_keys=True)}")
    cl_bad = [k for k, v in cl.items() if v is False]
    say(f"   {label}: {mism} mismatching pods of {len(res)}; {comparisons_failed} false criteria of {len(res) * len(next(iter(res.values())))}; "
        f"cluster checks false: {cl_bad or 'none'}")
    return res, cl, mism, comparisons_failed, cl_bad


def machine_id(m):
    return f"{int(m[1:]):016x}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["product", "mutant"], required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--pod-cidr", default="100.64.0.0/10")
    ap.add_argument("--machine-prefix", type=int, default=24)
    ap.add_argument("--out", required=True)
    ap.add_argument("--wait", type=int, default=300, help="seconds before the second sample (product)")
    ap.add_argument("--settle", type=int, default=60, help="seconds to let pods try to start (mutant)")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    say(f"COR-070 {args.label} {args.mode}: pod_cidr {args.pod_cidr} machine_prefix {args.machine_prefix}")
    doc = deploy()
    say("app file: " + json.dumps(doc["resources"][0]["spec"]))
    t0 = time.monotonic()
    if args.mode == "product":
        live.wait_until("9 ready pods", lambda: len(api_pods()) == 9 and all(p["state"] == "ready" for p in api_pods()), 300, 3)
    else:
        live.wait_until("9 pod rows", lambda: len(api_pods()) == 9, 120, 3)
        time.sleep(args.settle)
    say(f"pods settled after {time.monotonic() - t0:.0f} s")
    s1 = sample()
    res1, cl1, mism1, comp1, cl_bad1 = report("sample 1", s1, args)
    json.dump({"sample": s1, "results": res1, "cluster": cl1}, open(os.path.join(args.out, f"{args.label}-{args.mode}-sample1.json"), "w"), indent=1)

    ok = True
    if args.mode == "mutant":
        say(f"CONTROL {args.label}: {mism1} mismatching pods of 9 (needs >= 6); {comp1} false criteria")
        ok = mism1 >= 6
    else:
        ok = mism1 == 0 and not cl_bad1
        say(f"waiting {args.wait} s for the second sample")
        time.sleep(args.wait)
        s2 = sample()
        res2, cl2, mism2, comp2, cl_bad2 = report("sample 2", s2, args)
        json.dump({"sample": s2, "results": res2, "cluster": cl2}, open(os.path.join(args.out, f"{args.label}-{args.mode}-sample2.json"), "w"), indent=1)
        same_ids = set(s1["api"]) == set(s2["api"])
        same_addr = same_ids and all(s1["api"][p]["addresses"] == s2["api"][p]["addresses"] and s1["api"][p]["machine_id"] == s2["api"][p]["machine_id"] for p in s1["api"])
        c1 = {(m, c["name"]): c["id"] for m in MACHINES for c in s1["machine"][m]["containers"]}
        c2 = {(m, c["name"]): c["id"] for m in MACHINES for c in s2["machine"][m]["containers"]}
        say(f"second sample {s2['at'] - s1['at']:.0f} s after the first: same 9 pod ids {same_ids}; "
            f"same address and machine for every pod {same_addr}; same 9 containers (id and name) {c1 == c2 and len(c1) == 9}; "
            f"mismatches {mism2}")
        ok = ok and mism2 == 0 and not cl_bad2 and same_addr and c1 == c2 and len(c1) == 9
    say(f"RESULT {args.label} {args.mode}: {'OK' if ok else 'NOT OK'}")
    with open(os.path.join(args.out, f"{args.label}-{args.mode}.log"), "w") as f:
        f.write("\n".join(LOG) + "\n")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
