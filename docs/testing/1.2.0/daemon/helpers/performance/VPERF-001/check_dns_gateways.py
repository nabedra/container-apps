#!/usr/bin/env python3
"""Compare each fixture gateway's internal DNS answer with the Ready replica addresses."""

import argparse
import ipaddress
import json
from pathlib import Path
import subprocess
import time

import nabedra_container_apps as sdk
from nabedra_container_apps._key import ApiKey

from benchmark import HTTP, MACHINES, PREFIX, SUBNET, emit, machine_exec


def query(node, name):
    link = json.loads(machine_exec(node, "ip", "-j", "-4", "addr", "show", "dev", "nca0"))
    gateway, = [address["local"] for address in link[0]["addr_info"]]
    reply = subprocess.run(
        ["docker", "exec", f"{PREFIX}-{node}", "docker", "run", "--rm", "--pull=never",
         "--network", "host", "busybox:stable", "nslookup", "-type=A", name + ".internal", gateway],
        text=True, capture_output=True, timeout=10,
    )
    addresses = set()
    for line in reply.stdout.splitlines():
        if line.startswith("Address:"):
            address = line.split()[1]
            if ":" not in address:  # Skip BusyBox's resolver address, which includes its port.
                addresses.add(address)
    return gateway, reply, addresses


def check(cluster, image, name, replicas, settle):
    app = sdk.App(name, image=image, command=HTTP, scale=replicas, health="/",
                  stop_timeout="5s", reserved_cpu=0.05, reserved_memory="32Mi")
    deployment = cluster.deploy(app)
    try:
        deployment.wait_ready(timeout="60s")
        time.sleep(settle)
        pods = cluster.apps.pods(name)
        owners = {f"m{int(pod.machine_id, 16)}" for pod in pods if pod.ready and pod.machine_id}
        expected = {address for pod in pods for address in pod.addresses
                    if ipaddress.ip_address(address).version == 4}
        if len(pods) != replicas or len(owners) != replicas or len(expected) != replicas:
            raise RuntimeError(f"expected {replicas} Ready replicas on distinct machines")
        emit("ready", addresses=sorted(expected), machines=sorted(owners), settle_seconds=settle,
             utc_ns=time.time_ns())

        passed = True
        for node in MACHINES:
            gateway, reply, addresses = query(node, name)
            matches = reply.returncode == 0 and addresses == expected
            emit("reply", machine=node, has_replica=node in owners, gateway=gateway,
                 stdout=reply.stdout, stderr=reply.stderr, returncode=reply.returncode,
                 matches_ready_addresses=matches)
            if node in owners and not matches:
                passed = False
        return passed
    finally:
        cluster.apps.remove(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=Path("/tmp/nca-v3batch-vperf"))
    parser.add_argument("--name", default="count-dns-settled")
    parser.add_argument("--replicas", type=int, choices=range(1, len(MACHINES) + 1), default=3)
    parser.add_argument("--settle", type=int, default=12)
    args = parser.parse_args()
    key = (args.work / "api_key").read_text().strip()
    auth = ApiKey.parse(key)
    try:
        images = dict(row.split() for row in (args.work / "images.txt").read_text().splitlines())
        with sdk.Cluster(f"https://{SUBNET}.11:7400", api_key=key) as cluster:
            passed = check(cluster, images["busybox:stable"], args.name, args.replicas, args.settle)
        return 0 if passed else 1
    except Exception as error:
        emit("error", type=type(error).__name__, message=auth.redact(str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
