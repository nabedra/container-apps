#!/usr/bin/env python3
"""Direct fixture probes for the frozen December 7 daemon follow-up cohort."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import time
import uuid

from concurrency_live import Fixture, emit


def signature(reply):
    return reply.status, reply.body.get("error", {}).get("code")


class Lab(Fixture):
    def __init__(self, args):
        super().__init__(args)
        self.tag = f"fup-{uuid.uuid4().hex[:6]}"

    def status(self, node):
        return self.request(node, "GET", "/v1/status").require(200)

    def machine_list(self, node):
        return self.request(node, "GET", "/v1/machines").require(200)["items"]

    def endpoint_for(self, machine):
        row = next(row for row in self.machine_list(1) if row["id"] == machine)
        return self.hosts.index(row["info"]["advertise"].rsplit(":", 1)[0]) + 1

    def cleanup(self, app, leader=1):
        result = self.request(leader, "DELETE", f"/v1/apps/{app}")
        result.require(200, 204, 404)

    def process(self, node, *args, timeout=15):
        return subprocess.run(["docker", "exec", f"{self.prefix}-m{node}", *args],
                              capture_output=True, text=True, timeout=timeout)


def forwarding(lab):
    """Compare live admin writes over all five ingress paths with leader controls."""
    root = "/v1/apps"
    leader = lab.endpoint_for(lab.status(1)["leader"])
    all_machines = lab.machine_list(leader)
    assert len(lab.hosts) == len(all_machines) == 5
    assert len(lab.status(leader)["voters"]) == 3

    def app(node, name):
        return lab.request(node, "POST", root, {"name": name}).require(200, 201)

    def prep(name, kind):
        path = f"{root}/{name}"
        pod_path = f"{path}/pods/web"
        pod = lab.pod("web", lab.image, "original", 0)
        if kind not in ("create-app", "scale-missing"):
            app(leader, name)
        if kind in ("replace-pod", "scale-pod", "delete-pod"):
            lab.request(leader, "POST", f"{path}/pods", pod).require(200, 201)
        if kind == "start-app":
            lab.request(leader, "POST", path + ":stop").require(200)
        definitions = {
            "create-app": ("POST", root, {"name": name}, None, path),
            "replace-app": ("PUT", path, {"name": name, "env": {"FIXTURE": "updated"}}, None, path),
            "create-pod": ("POST", f"{path}/pods", pod, None, pod_path),
            "replace-pod": ("PUT", pod_path, {**pod, "env": {"FIXTURE": "updated"}}, None, pod_path),
            "scale-pod": ("POST", pod_path + ":scale", {"replicas": 1}, None, pod_path),
            "delete-pod": ("DELETE", pod_path, None, None, pod_path),
            "stop-app": ("POST", path + ":stop", None, None, path),
            "start-app": ("POST", path + ":start", None, None, path),
            "stale-app": ("PUT", path, {"name": name, "env": {"FIXTURE": "stale"}}, '"999999"', path),
            "scale-missing": ("POST", pod_path + ":scale", {"replicas": 1}, None, pod_path),
            "invalid-pod": ("POST", f"{path}/pods", {**pod, "replicas": -1}, None, path),
        }
        return definitions[kind]

    def observe(path):
        reply = lab.request(leader, "GET", path)
        return {"status": reply.status, "etag": reply.headers.get("etag"),
                "spec": reply.body.get("spec"), "stopped": reply.body.get("stopped")}

    expected_errors = {"stale-app": (409, "conflict"), "invalid-pod": (400, "invalid"),
                       "scale-missing": (404, "not_found")}
    kinds = ("create-app", "replace-app", "create-pod", "replace-pod", "scale-pod", "delete-pod",
             "stop-app", "start-app", "stale-app", "scale-missing", "invalid-pod")
    measured = []
    for node in range(1, 6):
        for index, kind in enumerate(kinds):
            visible = f"{lab.tag}-{node}-{index}a"
            control = f"{lab.tag}-{node}-{index}b"
            try:
                method, endpoint, data, etag, resource = prep(visible, kind)
                cm, cp, cd, ce, _ = prep(control, kind)
                key = uuid.uuid4().hex
                before = observe(resource)
                forwarded = lab.request(node, method, endpoint, data, etag, idempotency_key=key)
                before_replay = observe(resource)
                replay = lab.request(leader, method, endpoint, data, etag, idempotency_key=key)
                after = observe(resource)
                baseline = lab.request(leader, cm, cp, cd, ce)
                qualified = (signature(forwarded) == signature(replay) == signature(baseline)
                             and (signature(forwarded) == expected_errors[kind] if kind in expected_errors
                                  else 200 <= forwarded.status < 300)
                             and before_replay == after)
                measurement = {"node": node, "leader": leader, "kind": kind, "forwarded": signature(forwarded),
                               "same_request_leader_replay": signature(replay), "isolated_leader_baseline": signature(baseline),
                               "old_version": before["etag"], "new_version": before_replay["etag"],
                               "unchanged_after_replay": before_replay == after,
                               "forwarded_ms": forwarded.elapsed_ms, "qualified": qualified}
                measured.append(measurement)
                emit(stage="forwarding_assertion", **measurement)
                if not qualified:
                    raise AssertionError(measurement)
            finally:
                lab.cleanup(visible, leader)
                lab.cleanup(control, leader)
    return {"operations": len(measured), "nodes": [{"id": row["id"], "voter": row["voter"]}
                                                   for row in all_machines]}


def wait(sample, condition, seconds):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = sample()
        if condition(value):
            return value
        time.sleep(0.25)
    raise TimeoutError(f"precondition or condition not observed in {seconds} s: {value}")


def peer_confirmation(lab, caller, endpoint):
    script = r'''
    umask 077
    hold=$(mktemp -d)
    trap 'rm -f "$hold/cert" "$hold/key" "$hold/ca"; rmdir "$hold"' EXIT
    db=/var/lib/nca/local.db
    sqlite3 -readonly "$db" "SELECT CAST(value AS TEXT) FROM identity WHERE key='cert.pem'" > "$hold/cert"
    sqlite3 -readonly "$db" "SELECT CAST(value AS TEXT) FROM identity WHERE key='key.pem'" > "$hold/key"
    sqlite3 -readonly "$db" "SELECT CAST(value AS TEXT) FROM identity WHERE key='ca.pem'" > "$hold/ca"
    curl --silent --show-error --max-time 2 --cacert "$hold/ca" --cert "$hold/cert" --key "$hold/key" \
      --write-out '\n%{http_code}' "https://$1:7400/peer/v1/view?confirm=1"
    '''
    started = time.monotonic()
    process = lab.process(caller, "sh", "-ec", script, "fixture", lab.hosts[endpoint - 1], timeout=5)
    content, _, status = process.stdout.rpartition("\n")
    if process.returncode == 0:
        reply = json.loads(content)
        content = {"status": int(status), "to": reply.get("to"), "error": reply.get("error", {}).get("code")}
    else:
        content = {"transport_exit": process.returncode}
    return {"node": endpoint, "elapsed_ms": (time.monotonic() - started) * 1000, **content}


def voter_removal(lab):
    original = lab.status(1)
    leader = lab.endpoint_for(original["leader"])
    rows = lab.machine_list(leader)
    old = next(row for row in rows if row["voter"] and row["id"] != original["leader"] and not row["instances"])
    old_node = lab.endpoint_for(old["id"])
    member = rows[-1]
    member_node = lab.endpoint_for(member["id"])
    assert not member["voter"] and member["status"] == "ready", member
    still_healthy = peer_confirmation(lab, member_node, old_node)
    assert still_healthy.get("status") == 200, still_healthy

    def votes():
        current = lab.status(leader)
        peers = {row["id"]: lab.hosts.index(row["info"]["advertise"].rsplit(":", 1)[0]) + 1
                 for row in lab.machine_list(leader)}
        terms = {machine: json.loads(lab.cli(peers[machine], "sqlite3", "-readonly", "/var/lib/nca/raft.db",
                                           "SELECT CAST(value AS TEXT) FROM meta WHERE key='vote'"))["leader_id"]["term"]
                 for machine in current["voters"]}
        return {"leader": current["leader"], "voters": current["voters"], "terms": terms,
                "departed_service": lab.process(old_node, "systemctl", "is-active", "nca").stdout.strip(),
                "revision": current["revision"]}

    marker = f"{lab.tag}-after-leave"
    baseline = votes()
    start = time.monotonic()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(lab.request, leader, "POST", f"/v1/machines/{old['id']}:leave", {"force": False})
            samples = []
            removed = False
            while time.monotonic() - start <= 20:
                outcome = peer_confirmation(lab, member_node, old_node)
                outcome["since_leave_s"] = time.monotonic() - start
                removed = all(row["id"] != old["id"] for row in lab.machine_list(leader))
                outcome["removed_visible"] = removed
                samples.append(outcome)
                if removed:
                    break
            future.result().require(200)
        assert removed, samples
        last = peer_confirmation(lab, member_node, old_node)
        healthy = peer_confirmation(lab, member_node, leader)
        emit(id="COO-017", stage="confirmation_reply", old_before=still_healthy,
             old_after=last, survivor_after=healthy, samples=samples,
             elapsed_s=time.monotonic() - start,
             observation="The still-enrolled machine used its ordinary authenticated boot-confirmation request.")
        assert healthy.get("status") == 200, healthy
        observed_after = votes()
        consensus_start = time.monotonic()
        snapshots = []
        while time.monotonic() - consensus_start < 60:
            reply = lab.request(leader, "PUT", "/v1/blueprint", {"apps": [
                {"name": marker, "env": {"FIXTURE_SEQUENCE": str(len(snapshots))}}
            ]})
            reply.require(200)
            sample = votes()
            sample["elapsed_s"] = time.monotonic() - consensus_start
            snapshots.append(sample)
            time.sleep(2)
        emit(id="COO-018", stage="post_removal_consensus", before=baseline,
             after=observed_after, elapsed_s=time.monotonic() - consensus_start, samples=snapshots,
             departed=old["id"], distinct_leaders=sorted({row["leader"] for row in snapshots}),
             term_stable=all(row["terms"] == observed_after["terms"] for row in snapshots),
             departed_active_samples=sum(row["departed_service"] == "active" for row in snapshots),
             accepted_writes=len(snapshots))
        return {"observed_rows": ["COO-017", "COO-018"]}
    finally:
        lab.cleanup(marker, leader)


def drain_job(lab):
    leader = lab.endpoint_for(lab.status(1)["leader"])
    rows = lab.machine_list(leader)
    target = next(row for row in rows if not row["voter"] and row["status"] == "ready")
    worker = lab.endpoint_for(target["id"])
    tag = lab.tag
    name = f"{tag}-drainjob"
    base = f"/v1/apps/{name}"
    selector = {"selector": {"labels": {"fixture-job": tag}}}
    workload = {"name": name, "placement": selector,
                "jobs": [{"name": "long", "image": lab.image, "retries": 0,
                          "command": ["sh", "-ec", "while :; do sleep 3600; done"]}]}

    def label(row, value):
        lab.cli(leader, "nca", "machine", "label", row["id"], value)

    def workloads_on(node):
        result = lab.cli(node, "docker", "ps", "--no-trunc", "--filter", "label=nca.alloc",
                         "--format", '{{.ID}} {{.Label "nca.alloc"}}')
        return [line for line in result.splitlines() if f"{name}/" in line]

    try:
        label(target, f"fixture-job={tag}")
        lab.request(leader, "PUT", "/v1/blueprint", {"apps": [workload]}).require(200)
        started = lab.request(leader, "POST", f"{base}/jobs/long:run").require(200)
        run = started["id"]
        path = f"{base}/jobs/{run}"
        original = wait(lambda: workloads_on(worker), lambda values: len(values) == 1, 45)
        for row in rows:
            if row["id"] != target["id"]:
                label(row, f"fixture-job={tag}")
        emit(stage="ready_job", machine=target["id"], original=original,
             run=run, observed=lab.request(leader, "GET", path).require(200))
        start = time.monotonic()
        lab.request(leader, "POST", f"/v1/machines/{target['id']}:drain").require(200)
        while time.monotonic() - start <= 720:
            state = lab.request(leader, "GET", path).require(200)
            home = lab.request(leader, "GET", f"/v1/machines/{target['id']}").require(200)
            elapsed = time.monotonic() - start
            sample = {"elapsed_s": elapsed, "run": state, "allocations_on_target": home.get("instances"),
                      "old_container_running": workloads_on(worker) == original}
            emit(stage="job_drain_observation", **sample)
            if not sample["allocations_on_target"] and state.get("attempt", 0) >= 2:
                return sample
            time.sleep(8)
        return {"elapsed_s": time.monotonic() - start, "last": sample, "deadline_reached": True}
    finally:
        lab.cleanup(name, leader)
        lab.request(leader, "POST", f"/v1/machines/{target['id']}:uncordon").require(200)
        for row in rows:
            label(row, "fixture-job-")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cases = {"COO-006": forwarding, "COO-017": voter_removal, "COR-019": drain_job}
    parser.add_argument("row", choices=cases)
    parser.add_argument("--prefix", required=True)
    parser.add_argument("--hosts", required=True, nargs="+")
    parser.add_argument("--ca", required=True, type=Path)
    parser.add_argument("--admin-file", required=True, type=Path)
    parser.add_argument("--image", required=True)
    args = parser.parse_args()
    args.alt_image = args.image
    lab = Lab(args)
    start = time.monotonic()
    emit(id=args.row, started_utc=datetime.now(timezone.utc).isoformat())
    try:
        outcome = cases[args.row](lab)
        emit(result="observed", **outcome)
    finally:
        emit(elapsed_s=time.monotonic() - start)


if __name__ == "__main__":
    main()
