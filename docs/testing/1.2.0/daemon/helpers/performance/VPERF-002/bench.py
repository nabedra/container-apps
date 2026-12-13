#!/usr/bin/env python3
"""VPERF-002 benchmark from a Linux host with the shared live.sh fixture."""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from http.client import HTTPSConnection
import json
import math
import os
from pathlib import Path
import platform
import secrets
import subprocess
import time
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Job, Price, PriceSheet, Secret, Webhook
from nabedra_container_apps._key import ApiKey
from nabedra_container_apps.errors import NotFoundError


FIXTURE = os.getenv("LIVE_PREFIX", "nca-v3check")
SUBNET = os.getenv("LIVE_SUBNET_PREFIX", "172.31.238")
WORK = Path(os.getenv("LIVE_WORK", f"/tmp/{FIXTURE}"))
VOTERS = ("m1", "m2", "m4")
MACHINES = (*VOTERS, "m3")
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
PREFIX = f"vperf-{uuid4().hex[:8]}"
DEPLOY_COMMANDS = ("deploy_resources", "deploy_apps", "deploy_decl")
SAMPLES = 20
BUDGET_SECONDS = 30


def emit(check, **data):
    print(json.dumps({"check": check, **data}, sort_keys=True, separators=(",", ":")), flush=True)


def docker(machine, *args):
    return subprocess.check_output(
        ["docker", "exec", f"{FIXTURE}-{machine}", *args], text=True, timeout=30
    ).strip()


def sql(machine, database, query):
    return docker(machine, "sqlite3", "-bail", "-readonly", "-json", "-cmd",
                  ".timeout 5000", f"/var/lib/nca/{database}.db", query)


def status(machine):
    return json.loads(docker(machine, "nca", "--json", "cluster", "status"))


def health():
    statuses = {machine: status(machine) for machine in VOTERS}
    for data in statuses.values():
        assert data["quorum_available"] and data["machine_count"] == 4, data
        assert [int(voter) for voter in data["voter_ids"]] == [1, 2, 4], data
    leaders = {data["leader_id"] for data in statuses.values()}
    assert len(leaders) == 1 and None not in leaders, statuses
    leader = f"m{int(leaders.pop())}"
    machines = json.loads(docker(leader, "nca", "--json", "machines"))["items"]
    assert len(machines) == 4 and all(machine["state"] == "active" for machine in machines)
    return leader, statuses


class State:
    """Consistent read transactions and committed command kinds, without row contents."""

    def __init__(self, leader):
        self.leader = leader
        rows = json.loads(sql(leader, "state", """
            SELECT name FROM sqlite_schema
             WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name
        """))
        tables = [row["name"] for row in rows]
        assert all(name.replace("_", "").isalnum() for name in tables), tables
        self.tables = tables
        parts = [
            f"SELECT '{name}' AS name, count(*) AS n, "
            f"hex(sha3_query('SELECT * FROM {name} ORDER BY rowid')) AS fingerprint FROM {name}"
            for name in tables if name not in ("applied", "raft_meta")
        ]
        table_query = " UNION ALL ".join(parts)
        self.snapshot_query = f"""
            SELECT json_object(
                'applied', (SELECT log_idx FROM applied),
                'meta', (SELECT json_group_object(key,value) FROM state_meta
                          WHERE key IN ('cluster_revision','event_seq')),
                'tables', (SELECT json_group_object(name,json_array(n,fingerprint)) FROM ({table_query}))
            ) AS snapshot;
        """

    def snapshot(self):
        row, = json.loads(sql(self.leader, "state", self.snapshot_query))
        return json.loads(row["snapshot"])

    @staticmethod
    def commands(machine, low, high):
        assert high >= low, (machine, low, high)
        if low == high:
            return {}
        rows = json.loads(sql(machine, "raft", f"""
            SELECT COALESCE(json_extract(CAST(entry AS TEXT), '$.payload.Normal.command.type'),
                            'raft_internal') AS command, count(*) AS n
              FROM log WHERE idx > {low} AND idx <= {high} GROUP BY command;
        """) or "[]")
        counts = {row["command"]: row["n"] for row in rows}
        assert sum(counts.values()) == high - low, (machine, low, high, "incomplete Raft interval")
        return counts

    @staticmethod
    def applied(machine):
        return json.loads(sql(machine, "state", "SELECT log_idx FROM applied;"))[0]["log_idx"]


def resources(size, change, digest):
    count = (size - 2) // 2 if size > 1 else 1
    label = {"variant": f"{change:03}"}
    apps = [App(f"{PREFIX}-app-{i:02}", image=digest, port=None, scale=0, labels=label)
            for i in range(count)]
    jobs = [Job(f"{PREFIX}-job-{i:02}", image=digest, labels=label)
            for i in range(count)] if size > 1 else []
    webhook = Webhook(f"{PREFIX}-hook", url=f"https://{SUBNET}.30:8443/{change:03}",
                      events=["run.failed"], secret=Secret(f"{PREFIX}-key"))
    prices = PriceSheet(rules=[Price(cpu_core_hour=f"0.{change:03}")])
    groups = {"app": apps}
    if size > 1:
        groups.update(job=jobs, webhook=[webhook], prices=[prices])
    entries = [{"kind": kind, "spec": spec.to_dict()}
               for kind, group in groups.items() for spec in group]
    return entries, apps, jobs, webhook, prices


def endpoint(machine):
    return f"{SUBNET}.{10 + int(machine[1:])}"


def count_deploys(commands):
    return sum(commands.get(command, 0) for command in DEPLOY_COMMANDS)


def sample(connection, auth, state, size, change, digest, phase):
    entries, *_ = resources(size, change, digest)
    preview = phase == "preview"
    payload = json.dumps({"resources": entries, "dry_run": preview}, separators=(",", ":")).encode()
    request_id = f"vperf_{uuid4().hex}"
    headers = {
        "Authorization": f"Bearer {auth}", "X-NCA-API-Version": "3",
        "Content-Type": "application/json", "Idempotency-Key": request_id, "X-Request-Id": request_id,
    }
    before = state.snapshot()
    started = time.monotonic_ns()
    http_status, response = None, b""
    problems = []
    try:
        connection.request("POST", "/v3/deploy", payload, headers)
        reply = connection.getresponse()
        http_status = reply.status
        response = reply.read()
    except (OSError, EOFError) as error:
        problems.append(type(error).__name__)
        connection.close()
    elapsed = time.monotonic_ns() - started
    after = state.snapshot()
    commands = state.commands(state.leader, before["applied"], after["applied"])
    changed = [name for name, value in before["tables"].items() if after["tables"][name] != value]
    delta = {name: after["tables"][name][0] - value[0] for name, value in before["tables"].items()
             if after["tables"][name][0] != value[0]}
    if elapsed > BUDGET_SECONDS * 10**9:
        problems.append("over_30s")
    if http_status == 200:
        result = json.loads(response)
        expected = {(entry["kind"], entry["spec"].get("id", "prices")) for entry in entries}
        actual = {(item["kind"], item["resource_id"]) for item in result["changes"]}
        if actual != expected:
            problems.append("unexpected_change_set")
        if preview:
            pins = {f"{kind}/{name}": {digest: digest} for kind, name in expected
                    if kind in ("app", "job")}
            if not result.get("review_token") or result.get("resolved_images") != pins:
                problems.append("invalid_review")
        elif result["revision"] != before["meta"]["cluster_revision"] + 1:
            problems.append("wrong_response_revision")
    else:
        problems.append(f"http_{http_status}")
    if preview:
        if changed or after["meta"] != before["meta"]:
            problems.append("durable_preview_change")
        if count_deploys(commands):
            problems.append("preview_deploy_entry")
    else:
        if count_deploys(commands) != 1 or commands.get("deploy_resources") != 1:
            problems.append("wrong_deploy_entry_count")
        if after["meta"]["cluster_revision"] != before["meta"]["cluster_revision"] + 1:
            problems.append("wrong_committed_revision")
        if delta.get("deployment") != 1:
            problems.append("wrong_deployment_row_count")
    emit("sample", phase=phase, size=size, variant=change, http_status=http_status,
         elapsed_ns=elapsed, request_bytes=len(payload), response_bytes=len(response),
         request_id=request_id, state_before=before["meta"], state_after=after["meta"],
         applied_before=before["applied"], applied_after=after["applied"],
         applied_commands=commands, changed_tables=changed, count_delta=delta, problems=problems)
    return elapsed, problems


def run(connection, auth, state, digest):
    failures = 0
    for size, base in ((1, 100), (10, 200), (100, 300)):
        composition = Counter(item["kind"] for item in resources(size, base, digest)[0])
        assert sum(composition.values()) == size
        for phase in ("preview", "write"):
            initial = state.snapshot()
            emit("phase", phase=phase, size=size, composition=composition,
                 applied=initial["applied"], counts={name: row[0] for name, row in initial["tables"].items()})
            timings = []
            for index in range(1, SAMPLES + 1):
                timing, problems = sample(connection, auth, state, size, base + index, digest, phase)
                timings.append(timing)
                failures += bool(problems)
            timings.sort()
            emit("percentiles", phase=phase, size=size, samples=len(timings),
                 p50_ns=timings[math.ceil(0.50 * len(timings)) - 1],
                 p95_ns=timings[math.ceil(0.95 * len(timings)) - 1], max_ns=timings[-1])

    before = state.applied(state.leader)
    for change in (901, 902):
        _, problems = sample(connection, auth, state, 1, change, digest, "split_control")
        failures += bool(problems)
    commands = state.commands(state.leader, before, state.applied(state.leader))
    ok = count_deploys(commands) == commands.get("deploy_resources") == 2
    emit("split_control", applied_commands=commands, ok=ok)
    return failures + (not ok)


def restore(cluster, apps, jobs, webhook, old_prices):
    for collection, entries in ((cluster.webhooks, [webhook]), (cluster.jobs, jobs), (cluster.apps, apps)):
        for entry in entries:
            try:
                collection.remove(entry.id)
            except NotFoundError:
                pass
    if old_prices is None:
        cluster.prices.remove()
    elif cluster.prices.get() != old_prices:
        cluster.deploy(old_prices)
    cluster.secrets.remove(webhook.secret.name)


def main():
    auth = (WORK / "api_key").read_text().strip()
    leader, statuses = health()
    cached = {machine: json.loads(docker(machine, "docker", "image", "inspect",
                                        "--format", "{{json .RepoDigests}}", IMAGE))
              for machine in MACHINES}
    digest, = set.intersection(*(set(values) for values in cached.values()))
    assert digest.startswith(IMAGE.rsplit(":", 1)[0] + "@sha256:")
    versions = {machine: docker(machine, "nca", "--version") for machine in MACHINES}
    binaries = {machine: docker(machine, "sha256sum", "/usr/local/bin/nca").split()[0]
                for machine in MACHINES}
    assert len(set(binaries.values())) == 1, binaries
    inspect = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.HostConfig.NanoCpus}} {{.HostConfig.Memory}}",
         *(f"{FIXTURE}-{machine}" for machine in MACHINES)], text=True,
    )
    limits = {}
    for machine, limit in zip(MACHINES, inspect.splitlines(), strict=True):
        nanocpus, memory_bytes = map(int, limit.split())
        limits[machine] = {"nanocpus": nanocpus, "memory_bytes": memory_bytes}
    emit("fixture", leader=leader, statuses=statuses, prefix=PREFIX, os=platform.release(),
         versions=versions, binary_sha256=binaries, image=digest, sqlite=docker(leader, "sqlite3", "--version"),
         docker_limits=limits)
    state = State(leader)
    _, apps, jobs, webhook, prices = resources(100, 0, digest)
    with Cluster(f"https://{endpoint(leader)}:7400", api_key=auth) as cluster, closing(
        HTTPSConnection(endpoint(leader), 7400, timeout=BUDGET_SECONDS,
                        context=ApiKey.parse(auth).tls_context())
    ) as connection:
        try:
            old_prices = cluster.prices.get()
        except NotFoundError:
            old_prices = None
        try:
            cluster.secrets.set(webhook.secret.name, secrets.token_hex(32))
            setup = cluster.deploy(*apps, *jobs, webhook, prices)
            assert setup.action != "unchanged" and len(setup.changes) == 100
            start = state.applied(leader)
            connection.request("GET", "/v3/cluster/status", headers={
                "Authorization": f"Bearer {auth}", "X-NCA-API-Version": "3",
            })
            reply = connection.getresponse()
            assert reply.status == 200 and json.loads(reply.read())["quorum_available"]
            failures = run(connection, auth, state, digest)
            end = state.applied(leader)
            for machine in VOTERS:
                deadline = time.monotonic() + 30
                while state.applied(machine) < end and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert state.applied(machine) >= end, machine
                commands = state.commands(machine, start, end)
                assert count_deploys(commands) == commands.get("deploy_resources") == 62, commands
                emit("voter_apply", machine=machine, applied_after=state.applied(machine),
                     interval=[start, end], applied_commands=commands)
        finally:
            restore(cluster, apps, jobs, webhook, old_prices)
    leader_after, statuses = health()
    assert leader == leader_after
    assert State(leader).tables == state.tables
    emit("result", failures=failures, statuses=statuses, cleanup="restored")
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
