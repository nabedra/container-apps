#!/usr/bin/env python3
"""Discard successful manual-run responses after they commit, then retry."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import http.client
import json
from pathlib import Path
import random
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit
from uuid import uuid4

from nabedra_container_apps import Cluster, Job, errors
from nabedra_container_apps._transport import MAX_ATTEMPTS
from nabedra_container_apps.errors import ConflictError

from pyv005_peer import ScriptedPeer
from v3_fixture import Http, IMAGE, VOTERS, emit, local, sdk, start_fixture


def rows(machine, sql, database="state"):
    result = local(machine, "sqlite3", "-readonly", "-json", f"/var/lib/nca/{database}.db", sql)
    return json.loads(result.stdout) if result.stdout else []


def history(machine, job_id):
    return Http(machine).ok("GET", f"runs?job_id={job_id}&limit=100")["items"]


def invoke(machine, job_id, key):
    http = Http(machine)
    status, answer, request_id = http.call(
        "POST", f"jobs/{job_id}/runs", {}, {"Idempotency-Key": key},
    )
    assert status == 201, (machine, status, answer, request_id)
    assert answer["trigger"] == "manual" and answer["job_id"] == job_id
    return answer, request_id


def receipt(machine, key):
    result, = rows(machine, f"SELECT response FROM idempotency WHERE key = '{key}'")
    response = json.loads(result["response"])
    return response["Ok"]["response"]["run_id"]


def leader():
    return f"m{int(Http('m2').ok('GET', 'cluster/status')['leader_id'])}"


def admissions(machine, job_id):
    return rows(
        machine, f"SELECT id FROM run_trigger WHERE job = '{job_id}' ORDER BY id",
    )


def raft_admissions(machine, job_id):
    return rows(
        machine,
        "SELECT idx, term FROM log WHERE json_extract(entry,'$.payload.Normal.command.type') = 'record_job_attempt' "
        f"AND json_extract(entry,'$.payload.Normal.command.job') = '{job_id}' "
        "AND json_extract(entry,'$.payload.Normal.command.attempt') = 1 "
        "AND json_extract(entry,'$.payload.Normal.command.machine') IS NULL ORDER BY idx",
        "raft",
    )


def seeded(certs, cluster_id, job_id, seed):
    rng = random.Random(seed)
    origin, retry, observer = rng.sample(VOTERS, 3)
    keys = [f"{job_id}-{i}" for i in rng.sample(range(10), 10)]
    dropped = []

    def drop(method, target, payload, key, index):
        assert method == "POST" and target == f"/v3/jobs/{job_id}/runs" and payload == b"{}"
        dropped.append(invoke(origin, job_id, key))
        return None

    context = ssl.create_default_context(cafile=str(certs / "cert.pem"))
    with ScriptedPeer(certs, cluster_id, drop) as peer:
        port = urlsplit(peer.endpoint).port
        for key in keys:
            with_close = http.client.HTTPSConnection("127.0.0.1", port, context=context, timeout=8)
            try:
                with_close.request("POST", f"/v3/jobs/{job_id}/runs", b"{}", {
                    "Authorization": f"Bearer {peer.token}", "Idempotency-Key": key,
                })
                try:
                    with_close.getresponse()
                except http.client.RemoteDisconnected:
                    pass
                else:
                    raise AssertionError("dropper sent a downstream response")
            finally:
                with_close.close()
    assert len(dropped) == len(keys)
    original_ids = [receipt(leader(), key) for key in keys]
    before = admissions(observer, job_id)
    committed = raft_admissions(leader(), job_id)
    assert len(set(original_ids)) == len(before) == len(committed) == 10, (
        original_ids, before, committed,
    )
    assert original_ids == [answer["id"] for answer, _ in dropped]
    replay_idx = rng.sample(range(10), 10)
    replays = {idx: invoke(retry, job_id, keys[idx]) for idx in replay_idx}
    assert all(answer == replays[idx][0] for idx, (answer, _) in enumerate(dropped))
    assert admissions(observer, job_id) == before
    assert raft_admissions(leader(), job_id) == committed
    assert {run["id"] for run in history(observer, job_id)} == set(original_ids)
    emit("dropped responses", seed=seed, origin=origin, retry=retry, observer=observer,
         run_ids=original_ids, raft_admissions=committed, extra_run_commits=0,
         dropped_requests=[request for _, request in dropped],
         retry_requests=[replays[idx][1] for idx in range(10)])


def unknown_outcome(certs, cluster_id, job_id):
    before = admissions(leader(), job_id)
    attempts = []
    def drop(method, target, payload, key, index):
        assert method == "POST" and target == f"/v3/jobs/{job_id}/runs" and json.loads(payload) == {}
        machine = VOTERS[(index - 1) % len(VOTERS)]
        answer, request_id = invoke(machine, job_id, key)
        attempts.append((key, answer["id"], machine, request_id))
        return None

    with ScriptedPeer(certs, cluster_id, drop) as peer:
        with Cluster(peer.endpoint, api_key=peer.token, timeout="7s") as cluster:
            try:
                cluster.jobs.run(job_id)
            except errors.UnknownOutcomeError:
                pass
            else:
                raise AssertionError("an exhausted ambiguous write did not raise UnknownOutcomeError")

    keys, run_ids, machines, requests = zip(*attempts)
    assert len(attempts) == MAX_ATTEMPTS and len(set(keys)) == len(set(run_ids)) == 1
    assert receipt(leader(), keys[0]) == run_ids[0]
    current = admissions(leader(), job_id)
    assert len(current) == len(before) + 1
    found = [run for run in history("m4", job_id) if run["id"] == run_ids[0]]
    assert len(found) == 1
    emit("unknown outcome", error="UnknownOutcomeError", machines=machines,
         run_id=run_ids[0], requests=requests, new_runs=1)


def concurrent_and_key_control(job_id):
    before = admissions(leader(), job_id)
    with ThreadPoolExecutor(max_workers=20) as pool:
        futures = [
            pool.submit(invoke, VOTERS[i % 3], job_id, f"{job_id}-concurrent-{i}")
            for i in range(20)
        ]
    results = [future.result() for future in futures]
    run_ids = {run["id"] for run, _ in results}
    assert len(run_ids) == 20
    present = {run["id"] for run in history("m4", job_id)}
    assert run_ids <= present and len(present) == len(before) + 20
    emit("distinct concurrent invocations", count=20, run_ids=sorted(run_ids),
         requests=[request for _, request in results])

    original, first = invoke("m1", job_id, f"{job_id}-control")
    wrong, second = invoke("m2", job_id, f"{job_id}-control-key-ignored")
    assert original["id"] != wrong["id"]
    assert len(admissions(leader(), job_id)) == len(before) + 22
    emit("ignored key control", rejected_by="equal run ID and admission count",
         original=original["id"], duplicate=wrong["id"], requests=[first, second])


def clear(cluster, job_id):
    for run in cluster.jobs.runs.list(job_id):
        if run.state in {"pending", "running", "unknown"}:
            cluster.jobs.runs.cancel(run.id)
            cluster.jobs.runs.wait(run.id, timeout="45s")
    # A terminal timeout can retain its allocation until the worker finishes
    # stop grace and confirms that the container has been removed.
    deadline = time.monotonic() + 45
    while True:
        try:
            cluster.jobs.remove(job_id)
            break
        except ConflictError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.25)


def declare(cluster, job_id):
    cluster.deploy(Job(job_id, image=IMAGE, command=["true"], stop_timeout="1s",
                       reserved_cpu=0.01, reserved_memory="16Mi")).wait_ready(timeout="20s")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=20, choices=range(21))
    args = parser.parse_args()
    start_fixture()
    prefix = f"manual-{uuid4().hex[:8]}"
    with sdk() as cluster, tempfile.TemporaryDirectory(prefix="vrun001-") as directory:
        certs = Path(directory)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=VRUN-001 fixture", "-addext", "subjectAltName=IP:127.0.0.1",
                        "-keyout", str(certs / "key.pem"), "-out", str(certs / "cert.pem")],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cluster_id = cluster.status().id
        for index in range(args.seeds):
            job_id = f"{prefix}-{index:02}"
            declare(cluster, job_id)
            try:
                seeded(certs, cluster_id, job_id, 289613 + index)
            finally:
                clear(cluster, job_id)
        job_id = f"{prefix}-concurrent"
        declare(cluster, job_id)
        try:
            unknown_outcome(certs, cluster_id, job_id)
            concurrent_and_key_control(job_id)
        finally:
            clear(cluster, job_id)


if __name__ == "__main__":
    main()
