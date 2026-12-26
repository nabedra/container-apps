#!/usr/bin/env python3
"""Final VRLT-003 attempt: observe the signed update of an occupied worker."""

import math
import re
import subprocess
import time

import check as fixture
from nabedra_container_apps import Cluster, MachineScale, Updates, aws
from nabedra_container_apps.errors import TransportError, UnavailableError

TARGET = "1.2.10"
BASE = "1.2.9"
WAIT_SECONDS = 50 * 60


def prepare():
    key = fixture.cli("m1", "setup", "--name", "vrlt003", "--advertise",
                      f"{fixture.live.ip_of('m1')}:7400")["api_key"]
    fixture.CLIENT = Cluster(f"https://{fixture.live.ip_of('m1')}:7400", api_key=key, timeout="20s")
    del key
    fixture.enrolled("m1")
    client = fixture.CLIENT
    client.deploy(Updates(automatic=False, source=f"https://{fixture.live.SUBNET}.40:8443"))
    for alias in ("m2", "m3", "m4"):
        fixture.join(alias)
    client.deploy(MachineScale(min=0, max=6, zones=fixture.ZONES),
                  aws.Machines("t3.small", subnets=fixture.SUBNETS))
    if not fixture.wait("verified inventory", lambda: client.machine_scale.get().zones == fixture.ZONES
                        and not client.machine_scale.get().impaired_zones, 120):
        raise RuntimeError("could not establish update fixture zone policy")
    workers = [m for m in fixture.refresh() if m.role == "worker"]
    cpu = math.floor(min(m.resources.allocatable.cpu for m in workers) * 450) / 1000
    client.deploy(fixture.app("spread", 3, cpu))

    def covered():
        pods = fixture.snapshot()
        return len(pods) == 3 and fixture.distribution(pods) == dict.fromkeys(fixture.ZONES, 1)

    if not fixture.wait("update workload ready", covered, 180):
        raise RuntimeError("could not establish three ready copies for update")
    for alias in ("m5", "m6", "m7"):
        fixture.join(alias)
    if not fixture.wait("spare workers ready", lambda: client.machine_scale.get().workers == 6 and
                        not client.machine_scale.get().impaired_zones, 120):
        raise RuntimeError("could not establish spare capacity for update")
    baseline = fixture.snapshot()
    if len(baseline) != 3 or fixture.distribution(baseline) != dict.fromkeys(fixture.ZONES, 1):
        raise RuntimeError("coverage changed during fixture setup")
    machines = fixture.refresh()
    if len(machines) != 7 or any(m.state != "active" or m.daemon_version != BASE for m in machines):
        raise RuntimeError("not all fixture machines are active on the base version")
    for zone in fixture.ZONES:
        spare = [m for m in machines if m.role == "worker" and m.zone == zone and m.ingress
                 and fixture.MACHINES[m.id][0] not in {p["machine"] for p in baseline}]
        if not any(m.resources.available.cpu >= cpu for m in spare):
            raise RuntimeError(f"missing a free worker slot in {zone}")
    fixture.record("update fixture ready", pods=baseline, per_copy_cpu=cpu,
                   machines=[{"alias": fixture.MACHINES[m.id][0], "zone": m.zone, "role": m.role,
                              "state": m.state, "version": m.daemon_version,
                              "available_cpu": m.resources.available.cpu} for m in machines])
    return baseline, fixture.baseline_cursor(baseline)


def analyze_timeline(baseline, events):
    """Use committed events to prove replacement readiness, retirement, stop and update order."""
    original = {p["id"]: p for p in baseline if p["ready"]}
    ready = {p["id"]: {"id": p["id"], "zone": p["zone"], "machine": p["machine"], "ready_at": None}
             for p in original.values()}
    retired = {}
    completed = {}
    minimum = dict.fromkeys(fixture.ZONES, 1)
    for event_id, kind, data in events:
        pod = data.get("pod_id")
        alias, zone = fixture.MACHINES.get(data.get("machine_id"), (None, None))
        if kind == "pod.ready":
            ready[pod] = {"id": pod, "zone": zone, "machine": alias, "ready_at": event_id}
        elif kind in ("pod.draining", "pod.stopped", "pod.failed"):
            if pod in original and pod not in retired:
                slot = pod.rsplit(":", 1)[0]
                replacements = [p for ident, p in ready.items() if ident != pod and
                                ident.rsplit(":", 1)[0] == slot and p["ready_at"] is not None]
                coverage = sorted({p["zone"] for ident, p in ready.items() if ident != pod and p["zone"]})
                retired[pod] = {"old": pod, "worker": original[pod]["machine"], "zone": original[pod]["zone"],
                                "retired_at": event_id, "retirement": kind, "replacements": replacements,
                                "coverage": coverage, "stopped_at": None}
            if kind == "pod.stopped" and pod in retired:
                retired[pod]["stopped_at"] = event_id
            ready.pop(pod, None)
        elif kind == "update.machine_updated" and data.get("version") == TARGET:
            completed[alias] = event_id
        for z in fixture.ZONES:
            minimum[z] = min(minimum[z], sum(p["zone"] == z for p in ready.values()))
    for item in retired.values():
        item["updated_at"] = completed.get(item["worker"])
    return list(retired.values()), minimum


def safely_updated(item, versions):
    return (item["retirement"] == "pod.draining"
            and bool(item["replacements"])
            and item["coverage"] == list(fixture.ZONES)
            and item["stopped_at"] is not None and item["updated_at"] is not None
            and all(p["ready_at"] < item["retired_at"] for p in item["replacements"])
            and item["retired_at"] < item["stopped_at"] < item["updated_at"]
            and versions.get(item["worker"]) == TARGET)


def update(baseline, start_cursor):
    client = fixture.CLIENT
    started = client.updates.start()
    fixture.record("update started", target=started.target, state=started.state)
    if started.target != TARGET:
        raise RuntimeError("signed release was not accepted as the update target")
    deadline = time.monotonic() + WAIT_SECONDS
    last = None
    retired, minimum, versions, timeline = [], {}, {}, []
    observed_state = started.state
    while time.monotonic() < deadline:
        try:
            status = client.updates.status()
            machines = fixture.refresh()
            versions = {fixture.MACHINES[m.id][0]: m.daemon_version for m in machines}
            observed_state = status.state
            state = {"state": status.state, "target": status.target, "reason": status.reason,
                     "machines": sorted([{"alias": fixture.MACHINES[m.machine_id][0], "role": m.role,
                                          "state": m.state, "version": m.version, "reason": m.reason}
                                         for m in status.machines], key=lambda m: m["alias"])}
            if state != last:
                fixture.record("update state", **state)
                last = state
            timeline = fixture.events(start_cursor)
            retired, minimum = analyze_timeline(baseline, timeline)
            if any(safely_updated(item, versions) for item in retired):
                break
            if status.state in ("stopped", "idle"):
                break
        except (TransportError, UnavailableError) as error:
            if last != {"unavailable": type(error).__name__}:
                fixture.record("update status unavailable during restart", error=type(error).__name__)
                last = {"unavailable": type(error).__name__}
        time.sleep(2)

    complete = [item for item in retired if safely_updated(item, versions)]
    safe_retirements = all(r["retirement"] == "pod.draining" and r["replacements"] and
                           r["coverage"] == list(fixture.ZONES) for r in retired)
    fixture.record("committed update events", events=[{"event": sequence, "kind": kind,
                   "machine": fixture.MACHINES.get(data.get("machine_id"), (None, None))[0],
                   "pod": data.get("pod_id"), "version": data.get("version")}
                   for sequence, kind, data in timeline])
    fixture.check("occupied worker safely updated", bool(complete) and safe_retirements and
                  minimum == dict.fromkeys(fixture.ZONES, 1), target=TARGET, update_state=observed_state,
                  versions=versions, complete=complete, retired=retired, minimum_ready=minimum)


def local_versions():
    observed = []
    for alias in fixture.EXPECTED_ZONES:
        container = fixture.live.container(alias)
        try:
            binary = subprocess.run(["docker", "exec", container, "nca", "--version"],
                                    capture_output=True, text=True, timeout=15)
            match = re.search(r"\b\d+\.\d+\.\d+\b", binary.stdout) if binary.returncode == 0 else None
            service = subprocess.run(["docker", "exec", container, "systemctl", "is-active", "nca"],
                                     capture_output=True, text=True, timeout=15)
            state = service.stdout.strip()
            observed.append({"alias": alias, "binary_version": match.group() if match else None,
                             "service": state if state in ("active", "inactive", "failed", "activating", "deactivating")
                             else "unknown"})
        except (OSError, subprocess.TimeoutExpired):
            observed.append({"alias": alias, "binary_version": None, "service": "unknown"})
    fixture.record("local daemon versions", machines=observed)


if __name__ == "__main__":
    try:
        update(*prepare())
    except Exception as error:
        fixture.record("update check interrupted", error=type(error).__name__, detail=str(error)[:200])
        fixture.FAILURES.append("update check interrupted")
    finally:
        local_versions()
    fixture.record("summary", result="FAIL" if fixture.FAILURES else "PASS", failures=fixture.FAILURES)
    raise SystemExit(bool(fixture.FAILURES))
