#!/usr/bin/env python3
"""Ordinary cluster enrollment, placement, and leave on a disposable two-machine cluster."""

import ipaddress
import json
import subprocess
import time

from concurrency_live import emit
from followup_core import signature, wait
from followup_state import path
from followup_workloads import expect, main


def create_join_token(f, uses=2):
    reply = f.process(1, "nca", "--json", "token", "create", "--scope", "join",
                      "--max-uses", str(uses), "--ttl", "10m")
    reply.check_returncode()
    return json.loads(reply.stdout)


def join(f, node, token):
    guest = f"{f.prefix}-m{node}"
    target = f"172.31.229.{50 + node}"
    return subprocess.run(
        ["docker", "exec", "-i", guest, "nca", "--json", "join", "--token-stdin",
         "--peer", f"{f.hosts[0]}:7400", "--advertise", f"{target}:7400"],
        text=True, input=token, capture_output=True, timeout=22)


def cluster_pair(f):
    state = f.status(1)
    rows = f.machine_list(1)
    assert len(state["voters"]) == 1 and len(rows) == 2, state
    voter = next(row for row in rows if row["voter"])
    member = next(row for row in rows if not row["voter"])
    assert f.endpoint_for(voter["id"]) == 1 and f.endpoint_for(member["id"]) == 2
    return voter, member


def placement(f, name):
    voter, member = cluster_pair(f)
    four = f.sleeping_pod(4, name="spread")
    two = f.sleeping_pod(2, placement={"strategy": "spread", "distinct_machines": True})
    f.apply(name, [four, two])
    ready = f.ready(path(name), 2, 45)
    spread = f.ready(path(name, name="spread"), 4, 45)
    ids = {voter["id"], member["id"]}
    expect({row["machine_id"] for row in ready} == ids and all(
        sum(row["machine_id"] == machine for row in spread) == 2 for machine in ids),
        {"distinct": ready, "spread": spread})
    emit(id="EDGE-002", stage="actual_replica_spread", distinct=ready, spread=spread)
    endpoint = path(name)
    write = f.request(2, "POST", endpoint + ":scale", {"replicas": 1})
    forwarded = f.api("GET", endpoint, node=2)
    direct = f.api("GET", endpoint, node=1)
    expect(signature(write) == (200, None) and forwarded == direct and
           direct["spec"]["replicas"] == 1, {"scale": signature(write), "member": forwarded, "voter": direct})
    return {"voters": [voter["id"]], "member": member["id"], "member_scale": signature(write), "reads_equal": True}


def already_enrolled(f, name):
    voter, member = cluster_pair(f)
    token = create_join_token(f)
    status = f.status(1)
    before = f.api("GET", f"/v1/tokens/{token['id']}")
    files = ("sha256sum /etc/nca/config.json /var/lib/nca/tls/ca.pem; "
             "find /var/lib/nca/tls -maxdepth 1 -type f -print | sort | xargs -r sha256sum")
    hashes = [f.bash(node, files) for node in (1, 2)]
    initialised = f.process(1, "nca", "--json", "init", "--name", name,
                            "--advertise", f"{f.hosts[0]}:7400")
    enrolled = join(f, 2, token["token"])
    final = f.status(1)
    uses = f.api("GET", f"/v1/tokens/{token['id']}")
    final_hashes = [f.bash(node, files) for node in (1, 2)]
    result = {"init_exit": initialised.returncode,
              "init_error": json.loads(initialised.stdout or initialised.stderr).get("error"),
              "join_exit": enrolled.returncode,
              "join_error": json.loads(enrolled.stdout or enrolled.stderr).get("error"),
              "cluster": final["id"], "cluster_name": final["name"], "machine_ids": [voter["id"], member["id"]],
              "token_uses": [before["uses_left"], uses["uses_left"]], "cluster_unchanged": status == final,
              "file_hashes_unchanged": hashes == final_hashes}
    emit(id="EDGE-003", stage="refused_enrollment", **result)
    expect(initialised.returncode == enrolled.returncode == 1 and before == uses and hashes == final_hashes and
           status == final, result)
    expect(all(final["name"] in json.dumps(result[k]) for k in ("init_error", "join_error")), result)
    return result


def exhausted_join(f, _):
    cluster_pair(f)
    token = create_join_token(f)
    before = f.api("GET", f"/v1/tokens/{token['id']}")
    machines = f.machine_list(1)
    result = []
    for _ in range(2):
        trial = join(f, 3, token["token"])
        after = f.api("GET", f"/v1/tokens/{token['id']}")
        observed = {"exit": trial.returncode, "reply": json.loads(trial.stdout or trial.stderr),
                    "token_uses_before": before["uses_left"], "token_uses_after": after["uses_left"],
                    "machines_unchanged": [r["id"] for r in machines] == [
                        r["id"] for r in f.machine_list(1)]}
        result.append(observed)
        emit(id="EDGE-004", stage="join_with_all_blocks_occupied", **observed)
        expect(trial.returncode == 1 and after == before and observed["machines_unchanged"], observed)
    return {"attempts": result, "pod_pool": "100.64.0.0/28", "machine_prefix": 29}


def ip_exhaustion(f, name):
    _, _ = cluster_pair(f)
    f.apply(name, [f.sleeping_pod(11)])
    endpoint = path(name)

    def instances():
        return f.api("GET", endpoint + "/instances")["items"]

    observed = wait(instances, lambda rows: len(rows) == 11 and sum(bool(r["ip"]) for r in rows) == 10, 52)
    assigned = {ipaddress.ip_address(row["ip"]) for row in observed if row["ip"]}
    expected = {ipaddress.ip_address(f"100.64.0.{address}") for address in (2, 3, 4, 5, 6, 10, 11, 12, 13, 14)}
    pending = [row for row in observed if row["status"] == "Pending"]
    expect(assigned == expected and len(pending) == 1 and pending[0]["ip"] is None,
           {"addresses": sorted(map(str, assigned)), "pending": pending})
    emit(id="EDGE-022", stage="all_usable_addresses_allocated", assigned=sorted(map(str, assigned)),
         pending=pending[0]["id"])
    f.api("POST", endpoint + ":scale", {"replicas": 9})
    down = wait(instances, lambda rows: len(rows) == 9 and all(r["ip"] for r in rows), 48)
    f.api("POST", endpoint + ":scale", {"replicas": 10})
    again = wait(instances, lambda rows: len(rows) == 10 and all(r["ip"] for r in rows), 48)
    expect({ipaddress.ip_address(row["ip"]) for row in again} == expected, again)
    return {"unique_addresses": len(assigned), "pending_after_scale_down": sum(not r["ip"] for r in down),
            "addresses_released_and_reused": True}


def cordon(f, name):
    voter, member = cluster_pair(f)
    endpoint = path(name)
    f.apply(name, [f.sleeping_pod(2)])
    f.ready(endpoint, 2, 45)
    original = f.container_rows(name)
    routes = [f"/v1/machines/{row['id']}" for row in (voter, member)]
    try:
        for route in routes:
            f.api("POST", route + ":cordon")
        f.api("POST", endpoint + ":scale", {"replicas": 3})
        samples = []
        began = time.monotonic()
        while time.monotonic() - began < 60:
            entries = f.api("GET", endpoint + "/instances")["items"]
            containers = f.container_rows(name)
            samples.append({"elapsed_s": time.monotonic() - began, "states": sorted(r["status"] for r in entries),
                            "same_containers": original == containers})
            expect(samples[-1]["states"] == ["Pending", "Ready", "Ready"] and
                   samples[-1]["same_containers"], samples[-1])
            time.sleep(2)
        f.api("POST", routes[0] + ":uncordon")
        ready = f.ready(endpoint, 3, 55)
        return {"paused_samples": samples, "old_containers": original, "placed_after_uncordon": ready}
    finally:
        for route in routes:
            f.request(f.leader, "POST", route + ":uncordon")


def own_leave(f, name):
    voter, member = cluster_pair(f)
    endpoint = path(name)
    f.apply(name, [f.sleeping_pod(4)])
    before = f.ready(endpoint, 4, 54)
    expect(sum(row["machine_id"] == member["id"] for row in before) >= 2, before)
    start = time.monotonic()
    leave = f.process(2, "nca", "--json", "machine", "leave", member["id"], timeout=14)
    accepted_at = time.monotonic() - start
    emit(id="EDGE-006", stage="leave_from_own_local_socket", id_leaving=member["id"],
         local_cli_exit=leave.returncode, acceptance_s=accepted_at, hosted=before,
         response=json.loads(leave.stdout or leave.stderr))
    expect(leave.returncode == 0 and accepted_at <= 5, leave.stdout or leave.stderr)
    wait(lambda: f.machine_list(1), lambda rows: not any(row["id"] == member["id"] for row in rows), 114)
    after = f.ready(endpoint, 4, 24)
    expect(all(row["machine_id"] == voter["id"] for row in after), after)
    return {"departed": member["id"], "acceptance_s": accepted_at, "complete_s": time.monotonic() - start,
            "remaining_voter": voter["id"], "placed_elsewhere": after}


if __name__ == "__main__":
    main({"EDGE-002": placement, "EDGE-003": already_enrolled, "EDGE-004": exhausted_join,
          "EDGE-006": own_leave, "EDGE-007": cordon, "EDGE-022": ip_exhaustion})
