"""VFAST-001: what both parts share. EXPECTED.md fixes what is observed.

The measurement itself is VSTART-001's `measure.py`, imported unchanged. This module adds the
inventory of containers and network sandboxes on a machine and the statistics of the record.
"""

from __future__ import annotations

import sys
from pathlib import Path

VSTART = Path(__file__).resolve().parents[4] / "1.2.4" / "daemon" / "helpers" / "VSTART-001"
sys.path.insert(0, str(VSTART))

import measure  # noqa: E402

P50_BOUND = 0.200
P95_BOUND = 0.400

# The containers NCA runs for the cluster itself (daemon/src/proxy/mod.rs): they belong to no app.
CLUSTER_CONTAINERS = {"nca-caddy", "nca-caddy-dns"}

# Every container, what each one's network is, every network namespace (kept by a file or held by a
# process), every veth end and every directory of the pod runtime, as this machine sees them.
INVENTORY = r"""
docker ps -a --no-trunc --format 'container|{{.Names}}|{{.ID}}|{{.State}}|{{.Label "nca.alloc"}}|{{.Label "nca.ip"}}'
ids=$(docker ps -aq)
[ -z "$ids" ] || docker inspect -f 'net|{{.Name}}|{{.State.Pid}}|{{.HostConfig.NetworkMode}}|{{.NetworkSettings.SandboxKey}}' $ids
echo "host|$(stat -L -c %i /proc/1/ns/net)"
for f in /run/docker/netns/* /run/netns/*; do [ -e "$f" ] && echo "nsfile|$f|$(stat -L -c %i "$f")"; done
lsns -t net -n -r -o NS,NPROCS,PID,COMMAND 2>/dev/null | sed 's/^/lsns|/'
ip -o link show type veth | awk '{sub(/[@:].*/, "", $2); print "veth|" $2}'
for d in /var/lib/nca/runtime/pods/*; do [ -e "$d" ] && echo "podfiles|${d##*/}"; done
true
"""


def inventory(machine: "measure.Machine") -> dict[str, object]:
    out = machine.run("sh", "-c", INVENTORY).stdout.splitlines()
    rows = [line.split("|") for line in out]
    containers = {r[1]: {"id": r[2], "state": r[3], "alloc": r[4], "ip": r[5]} for r in rows if r[0] == "container"}
    nets = {r[1].lstrip("/"): {"pid": r[2], "mode": r[3], "sandbox": r[4]} for r in rows if r[0] == "net"}
    host = next(r[1] for r in rows if r[0] == "host")
    nsfiles = {r[1]: r[2] for r in rows if r[0] == "nsfile"}
    lsns = {}
    for r in rows:
        if r[0] == "lsns":
            fields = r[1].split(None, 3)
            lsns[fields[0]] = " ".join(fields[1:])
    return {"containers": containers, "nets": nets, "host_netns": host, "nsfiles": nsfiles, "lsns": lsns,
            "veths": sorted(r[1] for r in rows if r[0] == "veth"),
            "podfiles": sorted(r[1] for r in rows if r[0] == "podfiles")}


def differences(baseline: dict[str, object], now: dict[str, object]) -> list[str]:
    """What exists now that did not before the first deploy, and what is gone."""
    found = []
    for name, data in now["containers"].items():  # type: ignore[union-attr]
        if name not in CLUSTER_CONTAINERS:
            found.append(f"container {name} {data}")
    for key in ("nsfiles", "lsns"):
        before = set(baseline[key].values()) if key == "nsfiles" else set(baseline[key])  # type: ignore[union-attr]
        for name, value in now[key].items():  # type: ignore[union-attr]
            inode = value if key == "nsfiles" else name
            if inode not in before:
                found.append(f"{key} {name} {value} is new")
    for key in ("veths", "podfiles"):
        for name in sorted(set(now[key]) - set(baseline[key])):  # type: ignore[arg-type]
            found.append(f"{key} {name} is new")
    return found


def foreign_in_baseline(baseline: dict[str, object]) -> list[str]:
    """Containers present before the first deploy that are not the cluster's own."""
    return [n for n in baseline["containers"] if n not in CLUSTER_CONTAINERS]  # type: ignore[union-attr]


def statistics(samples: list[float]) -> dict[str, object]:
    return {
        "samples": len(samples), "min_s": min(samples), "p50_s": measure.rank(samples, 0.50),
        "p95_s": measure.rank(samples, 0.95), "p99_s": measure.rank(samples, 0.99), "max_s": max(samples),
        "over_p50_bound": sum(s > P50_BOUND for s in samples), "over_p95_bound": sum(s > P95_BOUND for s in samples),
        "at_cap": sum(s >= measure.CAP for s in samples),
        "p50_within": measure.rank(samples, 0.50) <= P50_BOUND,
        "p95_within": measure.rank(samples, 0.95) <= P95_BOUND,
    }
