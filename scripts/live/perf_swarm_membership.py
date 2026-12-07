"""Measure default Swarm worker-down observations on three managers and two workers."""

import csv
import os
import sys
import time
from pathlib import Path

from bench import pct
from perf_cluster import Fleet, docker
from perf_workloads import wait_for


MANAGERS = ("m1", "m2", "m3")
WORKERS = ("m4", "m5")


def engine(machine, *args, data=None):
    return docker("exec", "-i", Fleet.container(machine), "docker", *args, data=data).stdout.strip()


def swarm(hosts):
    assert len(hosts) == 5
    endpoint = hosts[0] + ":2377"
    engine("m1", "swarm", "init", "--advertise-addr", hosts[0])
    for role, machines in [("manager", MANAGERS[1:]), ("worker", WORKERS)]:
        token = engine("m1", "swarm", "join-token", "-q", role)
        for name, addr in zip((*MANAGERS, *WORKERS), hosts):
            if name in machines:
                # Credential stays in subprocess stdin and never enters runner argv/logs.
                docker("exec", "-i", Fleet.container(name), "sh", "-ec",
                       'IFS= read -r token; docker swarm join --token "$token" --advertise-addr "$1" "$2"',
                       "sh", addr, endpoint, data=token + "\n")
    print("PERF-005 Swarm server_version=" + engine("m1", "version", "--format", "{{.Server.Version}}"),
          flush=True)


def node_states(manager):
    return dict(line.split(maxsplit=1) for line in engine(
        manager, "node", "ls", "--format", "{{.Hostname}} {{.Status}}").splitlines())


def measure(hosts):
    swarm(hosts)
    target = WORKERS[-1]
    path = Path(os.environ["PERF_ARTIFACTS"]) / "perf005-swarm.csv"
    results = []
    with path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("run", "target", "last_not_down_s", "first_down_s"))
        for repetition in range(8):
            wait_for(lambda: all(node_states(manager) == dict.fromkeys((*MANAGERS, *WORKERS), "Ready")
                                 for manager in MANAGERS), "all five Swarm nodes Ready", timeout=120)
            docker("kill", "-s", "KILL", Fleet.container(target))
            stopped = time.monotonic()
            last_up = 0
            while True:
                assert time.monotonic() - stopped < 90, "Swarm worker was not reported Down"
                state = node_states("m1")[target]
                observed = time.monotonic() - stopped
                if state == "Down":
                    break
                last_up = observed
                time.sleep(.1)
            writer.writerow((repetition, target, last_up, observed))
            file.flush()
            if repetition:
                results.append(observed)
            print(f"PERF-005 product=swarm run={repetition} last_not_down_s={last_up:.6f} "
                  f"first_down_s={observed:.6f}", flush=True)
            docker("start", Fleet.container(target))
        wait_for(lambda: node_states("m1")[target] == "Ready", "worker available after final restart", timeout=120)
    assert len(results) == 7
    print(f"PERF-005 product=swarm n=7 min_s={min(results):.6f} "
          f"median_s={pct(results, .5):.6f} max_s={max(results):.6f}", flush=True)


if __name__ == "__main__":
    measure(sys.argv[1:])