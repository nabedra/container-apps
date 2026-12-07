"""Hosted PERF-010 diagnostic using the public Python SDK and HTTPS endpoint."""

import argparse
import csv
import json
import os
import platform
import subprocess
import sys
import time
from pathlib import Path


def select_member(ca_file, hosts):
    from perf_cluster import Fleet
    from perf_workloads import wait_for

    fleet = Fleet(ca_file, hosts)
    expected_role = "standby" if len(hosts) == 4 else "plain"
    expected_standbys = min(len(hosts) - 3, 2)

    def settled_roles():
        if not fleet.all_ready():
            return None
        roles = fleet.roles()
        if list(roles.values()).count("voter") != 3:
            return None
        if list(roles.values()).count("standby") != expected_standbys:
            return None
        return roles

    try:
        roles = wait_for(settled_roles, "three voters and normal standby selection", timeout=180)
        target = next(machine for machine, role in sorted(roles.items()) if role == expected_role)
        return {"roles": roles, "target": target, "role": roles[target], "host": fleet.hosts[target]}
    finally:
        fleet.driver.close()


def blueprint(sdk, marker, padding=0):
    apps = []
    for i in range(10):
        name = f"sdk-perf-{i}"
        env = {"PADDING": "x" * padding}
        if i == 0:
            env["CHANGE"] = marker
        apps.append(sdk.App(
            name=name,
            pods=[sdk.Pod("web", "busybox:stable", replicas=0, env=env, ports=[80]),
                  sdk.Pod("worker", "busybox:stable", replicas=0, ports=[80])],
            routes=[sdk.Route("web", f"{name}.example.test", "web:80", https=False)],
            connections=[sdk.Connection(f"{name}/web", f"{name}/worker", [80])],
        ))
    return sdk.Blueprint(apps=apps)


def wire_size(bp):
    return len(json.dumps(bp.to_dict(), separators=(",", ":"), allow_nan=False).encode())


def payload(sdk, marker):
    baseline = wire_size(blueprint(sdk, marker))
    result = blueprint(sdk, marker, (20 * 1024 - baseline) // 10)
    assert 20 * 1024 - 9 <= wire_size(result) <= 20 * 1024
    return result


def connect(sdk, host, ca_file):
    credentials = sdk.Credentials.from_token(os.environ["NCA_PERF_ADMIN"], ca=ca_file)
    return sdk.Cluster.connect(f"https://{host}:7400", credentials)


def apply_once(cluster, bp, previous):
    started = time.perf_counter()
    observed = cluster.apply(bp).revision
    elapsed = time.perf_counter() - started
    assert observed == previous + 1, (previous, observed)
    return observed, 1000 * elapsed


def cold(host, ca_file, marker, previous):
    import nabedra_container_apps as sdk

    bp = payload(sdk, marker)
    started = time.perf_counter()
    with connect(sdk, host, ca_file) as cluster:
        observed, apply_ms = apply_once(cluster, bp, previous)
        connection_and_apply_ms = 1000 * (time.perf_counter() - started)
    print(json.dumps({"revision": observed, "apply_ms": apply_ms, "cold_ms": connection_and_apply_ms}))


def measure(host, ca_file, artifact):
    import nabedra_container_apps as sdk
    from bench import pct

    assert platform.python_implementation() == "CPython" and platform.python_version() == "3.13.5"
    payloads = [payload(sdk, marker) for marker in ("a", "b")]
    marker = 0
    warm, first = [], []
    with Path(artifact).open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("series", "sample", "revision", "apply_ms", "connect_and_apply_ms", "whole_process_ms"))
        with connect(sdk, host, ca_file) as cluster:
            versions = {machine.daemon_version for machine in cluster.machines.list()}
            print(f"PERF-010 client_os={platform.platform()} python={platform.python_version()} "
                  f"machine_type={platform.machine()} daemon_versions={','.join(sorted(versions))} "
                  f"payload_wire_bytes={wire_size(payloads[0])}", flush=True)
            revision = cluster.status().revision
            for i in range(320):
                revision, ms = apply_once(cluster, payloads[marker], revision)
                marker = 1 - marker
                if i < 20:
                    writer.writerow(("warmup", i + 1, revision, ms, "", ""))
                else:
                    warm.append(ms)
                    writer.writerow(("warm", i - 19, revision, ms, "", ""))
        for i in range(10):
            started = time.perf_counter()
            child = subprocess.run([sys.executable, __file__, "cold", host, ca_file,
                                    "ab"[marker], str(revision)],
                                   check=True, stdout=subprocess.PIPE, text=True, timeout=30)
            whole_ms = 1000 * (time.perf_counter() - started)
            result = json.loads(child.stdout)
            assert result["revision"] == revision + 1, result
            revision = result["revision"]
            marker = 1 - marker
            first.append(result["cold_ms"])
            writer.writerow(("cold", i + 1, revision, result["apply_ms"], result["cold_ms"], whole_ms))
    p50, p99 = pct(warm, .50), pct(warm, .99)
    print(f"PERF-010 warm_n={len(warm)} warm_p50_ms={p50:.6f} warm_p99_ms={p99:.6f} "
          f"cold_n={len(first)} cold_max_ms={max(first):.6f} final_revision={revision}", flush=True)
    assert p50 <= 40 and p99 <= 80 and max(first) <= 300, "hosted latency bounds exceeded"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="mode", required=True)
    select = modes.add_parser("select")
    select.add_argument("ca")
    select.add_argument("hosts", nargs="+")
    benchmark = modes.add_parser("measure")
    benchmark.add_argument("host")
    benchmark.add_argument("ca")
    benchmark.add_argument("csv")
    first = modes.add_parser("cold")
    first.add_argument("host")
    first.add_argument("ca")
    first.add_argument("marker")
    first.add_argument("previous", type=int)
    args = parser.parse_args()
    if args.mode == "select":
        print(json.dumps(select_member(args.ca, args.hosts)))
    elif args.mode == "measure":
        measure(args.host, args.ca, args.csv)
    else:
        cold(args.host, args.ca, args.marker, args.previous)


if __name__ == "__main__":
    main()