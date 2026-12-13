#!/usr/bin/env python3
"""Verify manual job attempt lifecycle, pinned inputs and retained logs."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import gzip
import hashlib
import json
from pathlib import Path
import re
import time
import traceback
from uuid import uuid4

from nabedra_container_apps import App, Job, Secret
from nabedra_container_apps._deployment import Deployment

from replay import clear, history, invoke, rows
from v3_fixture import Http, IMAGE, MutableTag, VOTERS, code, emit, local, sdk, start_fixture


WORKER = "m3"
MACHINE_ID = "0000000000000003"
TERMINAL = {"succeeded", "failed", "cancelled", "skipped"}


def poll(read, seconds=30):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        found = read()
        if found:
            return found
        time.sleep(0.1)
    raise AssertionError(f"condition did not settle in {seconds}s")


def run_read(run_id, predicate=lambda run: True):
    run = Http("m2").ok("GET", f"runs/{run_id}")
    return run if predicate(run) else None


def wait_state(run_id, *states, seconds=30):
    return poll(lambda: run_read(run_id, lambda run: run["state"] in states), seconds=seconds)


def started(run):
    return bool(run["attempts"]) and run["attempts"][0]["started_at"] is not None


def logs(machine, run_id, attempt=None):
    http = Http(machine)
    path = f"runs/{run_id}/logs" + (f"?attempt={attempt}" if attempt else "")
    conn = http.connection()
    try:
        request = http.send(conn, "GET", path)
        reply = conn.getresponse()
        body = reply.read()
        assert reply.status == 200, (machine, path, reply.status, request, body[:300])
        return [json.loads(line) for line in body.splitlines() if line], request
    finally:
        conn.close()


def machine_of(attempt):
    return f"m{int(attempt['machine_id'])}"


def containers(attempt):
    label = attempt["pod_id"].replace(":", "/")
    return local(machine_of(attempt), "docker", "ps", "-aq",
                 "--filter", f"label=nca.alloc={label}").stdout.splitlines()


def events(attempt, since):
    label = attempt["pod_id"].replace(":", "/")
    reply = local(
        machine_of(attempt), "docker", "events", "--since", str(since), "--until", str(time.time()),
        "--filter", "type=container", "--filter", f"label=nca.alloc={label}", "--format", "{{json .}}",
    )
    return [
        {"action": event["Action"], "at_ns": event["timeNano"], "container": event["Actor"]["ID"],
         "exit": event["Actor"]["Attributes"].get("exitCode"),
         "signal": event["Actor"]["Attributes"].get("signal"),
         "image": event["Actor"]["Attributes"].get("image")}
        for line in reply.stdout.splitlines()
        if (event := json.loads(line))["Action"] in {"create", "start", "die", "destroy", "kill"}
    ]


def event_at(entries, action, signal=None):
    results = [event for event in entries if event["action"] == action
               and (signal is None or event["signal"] == signal)]
    assert len(results) == 1, (action, signal, entries)
    return results[0]


def intervals(run, since):
    attempts = []
    for attempt in run["attempts"]:
        pod = attempt["pod_id"]
        if not pod:
            continue
        poll(lambda: not containers(attempt))
        observed = events(attempt, since)
        start = event_at(observed, "start")
        died = event_at(observed, "die")
        assert start["at_ns"] < died["at_ns"]
        if attempts:
            assert event_at(attempts[-1], "destroy")["at_ns"] <= start["at_ns"], observed
        attempts.append(observed)
    return attempts


def create(cluster, job_id, script, *, refresh_images=False, daemon_defaults=False, **kwargs):
    job = Job(job_id, image=kwargs.pop("image", IMAGE), command=["sh", "-ec", script],
              reserved_cpu=0.1, reserved_memory="32Mi", **kwargs)
    if daemon_defaults:
        spec = job.to_dict()
        del spec["retries"]
        del spec["timeout"]
        answer = Http("m2").ok("POST", "deploy", {"resources": [{"kind": "job", "spec": spec}]})
        deployment = Deployment._from_wire(answer, cluster._transport)
    else:
        deployment = cluster.deploy(job, refresh_images=refresh_images)
    deployment.wait_ready(timeout="20s")
    return deployment


def retries(cluster, key):
    for requested in (0, 1, 3):
        job_id = f"{key}-retry{requested}"
        since = int(time.time()) - 1
        try:
            create(cluster, job_id, "echo failing; sleep 0.3; exit 23",
                   stop_timeout="1s", retries=requested)
            run, request = invoke("m4", job_id, f"{job_id}-run")
            terminal = wait_state(run["id"], "failed", seconds=80)
            attempts = terminal["attempts"]
            trace = intervals(terminal, since)
            assert [(a["attempt"], a["exit_code"], a["state"]) for a in attempts] == [
                (ordinal, 23, "failed") for ordinal in range(1, requested + 2)
            ], terminal
            assert len({a["pod_id"] for a in attempts}) == requested + 1
            assert all(a["created_at"] <= a["started_at"] <= a["finished_at"] for a in attempts)
            assert all(event_at(life, "die")["exit"] == "23" for life in trace)
            assert terminal["exit_code"] == 23 and terminal["reason"] and terminal["trigger"] == "manual"
            emit("failed attempts", requested_retries=requested, request_id=request,
                 history=terminal, runtime=trace)
        finally:
            clear(cluster, job_id)


def write_logs(destination, attempt, data):
    body = b"".join(json.dumps(line, sort_keys=True).encode() + b"\n" for line in data)
    (destination / f"attempt-{attempt}.jsonl.gz").write_bytes(gzip.compress(body, mtime=0))
    return hashlib.sha256(body).hexdigest()


def settled_usage(run_id, timeout=620):
    # A worker's removal report can arrive just after the leader's five-minute
    # settle tick. Allow a second tick for the retained total to be complete.
    assert re.fullmatch(r"r-[a-f0-9]{16}", run_id), run_id
    def metered():
        observed = run_read(run_id)
        usage = observed["usage"]
        return observed if usage and usage["complete"] else None

    settled = poll(metered, seconds=timeout)
    usage = settled["usage"]
    assert usage["group"] == {"job_id": settled["job_id"]} and usage["pod_ms"] > 0
    records = rows("m2", f"SELECT meter, closed, updated_at_ms FROM usage_run WHERE run = '{run_id}'")
    assert len(records) == len(settled["attempts"]) and all(record["closed"] == 1 for record in records)
    emit("settled usage", id=run_id, usage=usage, attempt_meters=records,
         finished_at=settled["finished_at"], report_delay_ms=max(record["updated_at_ms"] for record in records)
         - settled["finished_at"])


def check_logs(data, job_id, run_id, attempt, pod_id):
    for line in data:
        assert (line["job_id"], line["run_id"], line["attempt"], line["pod_id"]) == (
            job_id, run_id, attempt, pod_id,
        ), line
        assert line["timestamp"] is not None
    observed_streams = {}
    for stream, tag in (("stdout", "out"), ("stderr", "err")):
        messages = [row["message"].strip() for row in data if row["stream"] == stream]
        assert messages == [f"{tag}-{number:04}" for number in range(1, 2011)], (
            attempt, stream, len(messages), messages[:2], messages[-2:],
        )
        observed_streams[stream] = len(messages)
    assert len(data) == 4020
    return observed_streams


def log_history(cluster, key, destination):
    job_id = f"{key}-logs"
    since = int(time.time()) - 1
    try:
        # An app with exactly the same ID makes the job exclusion check meaningful.
        cluster.deploy(App(job_id, image=IMAGE, command=["sleep", "180"], scale=1, port=None,
                           stop_timeout="1s", reserved_cpu=0.1, reserved_memory="32Mi")).wait_ready()
        declare = create(cluster, job_id, """
            for n in $(seq 1 2010); do
                printf 'out-%04d\n' "$n"
                printf 'err-%04d\n' "$n" >&2
            done
            sleep 3
            exit 19
        """, stop_timeout="1s", retries=1)
        run, request_id = invoke("m1", job_id, f"{job_id}-invoke")
        run_id = run["id"]
        with ThreadPoolExecutor(max_workers=1) as pool:
            def wait():
                with sdk("m4") as waiting:
                    value = waiting.jobs.runs.wait(run_id, timeout="60s")
                    return value, time.monotonic()

            future = pool.submit(wait)
            active = wait_state(run_id, "running")
            assert active["id"] in {item["id"] for item in
                                    Http("m4").ok("GET", f"runs?job_id={job_id}&state=running")["items"]}
            assert history("m1", job_id)[0]["trigger"] == "manual"
            machine = active["attempts"][0]["machine_id"]
            pod = active["attempts"][0]["pod_id"]
            pod_row, = [item for item in Http("m2").ok("GET", f"machines/{machine}/pods")["items"]
                        if item["id"] == pod]
            assert pod_row["job_id"] == job_id and pod_row["run_id"] == run_id and pod_row.get("app_id") is None
            app_pods = Http("m2").ok("GET", f"apps/{job_id}/pods")["items"]
            assert app_pods and all(item.get("run_id") is None and item["id"] != pod for item in app_pods)
            status, body, request = Http("m4").call("DELETE", f"jobs/{job_id}")
            assert status == 409 and code(body) == "conflict", (status, body, request)
            done = wait_state(run_id, "failed")
            seen = time.monotonic()
            waited, returned = future.result()
        assert waited.id == run_id and waited.state == "failed"
        assert returned - seen <= 1, (returned, seen)
        trace = intervals(done, since)
        emit("attempt histories and attribution", declaration_revision=declare.revision,
             request_id=request_id, remove_conflict_request=request, run=done, runtime=trace,
             machine_pod=pod_row, app_pod_ids=[item["id"] for item in app_pods],
             wait_after_first_terminal_read_ms=round((returned - seen) * 1000, 1))

        assert [item["id"] for item in Http("m1").ok("GET", f"runs?job_id={job_id}&state=failed")["items"]] == [run_id]
        assert Http("m1").ok("GET", f"runs?job_id={job_id}&state=running")["items"] == []
        latest = 2
        retained = {}
        for node in VOTERS:
            for index in (1, 2, None):
                attempt = index or latest
                info = done["attempts"][attempt - 1]
                assert not containers(info)
                data, request = logs(node, run_id, index)
                counts = check_logs(data, job_id, run_id, attempt, info["pod_id"])
                if attempt not in retained:
                    retained[attempt] = data
                    written = write_logs(destination, attempt, data)
                else:
                    assert data == retained[attempt], (node, index)
                    written = hashlib.sha256(
                        b"".join(json.dumps(line, sort_keys=True).encode() + b"\n" for line in data)
                    ).hexdigest()
                emit("retained logs", controller=node, selector=index, attempt=attempt, count=counts,
                     ordered=True, sha256=written, pod_id=info["pod_id"], request_id=request)
        try:
            check_logs([], job_id, run_id, 2, done["attempts"][1]["pod_id"])
        except AssertionError:
            emit("live container only control", rejected_by="exact log counts after removal", count=0)
        else:
            raise AssertionError("running-container-only log oracle accepted missing logs")

        cluster.jobs.remove(job_id)
        assert run_read(run_id)["job_incarnation"] == done["job_incarnation"]
        create(cluster, job_id, "exit 0", stop_timeout="1s")
        recreated, recreated_request = invoke("m4", job_id, f"{job_id}-recreated")
        recreated = wait_state(recreated["id"], "succeeded")
        assert done["job_incarnation"] != recreated["job_incarnation"]
        replay, replay_request = invoke("m2", job_id, f"{job_id}-invoke")
        assert replay["id"] == run_id and replay["job_incarnation"] == done["job_incarnation"]
        assert {item["id"] for item in history("m2", job_id)} == {run_id, recreated["id"]}
        assert run_read(run_id)["job_incarnation"] == done["job_incarnation"]
        assert logs("m2", run_id, 1)[0] == retained[1]
        emit("removed and recreated job", original=done, recreated=recreated, request_id=recreated_request,
             original_key_replay_request_id=replay_request,
             failed_filter=[item["id"] for item in Http("m1").ok("GET", f"runs?job_id={job_id}&state=failed")["items"]])
        settled_usage(run_id)
    finally:
        clear(cluster, job_id)
        cluster.apps.remove(job_id)


def selector(label, value, machine_id=MACHINE_ID):
    return Http("m4").ok("POST", f"machines/{machine_id}:label", {"labels": {label: value}})


def check_inputs(observed, expected):
    assert observed == expected, (observed, expected)


def pinning(cluster, key):
    job_id = f"{key}-pin"
    label = f"{job_id}-owner"
    secret_name = f"{job_id}-secret"
    old_value, new_value = "fixture-marker-old", "fixture-marker-new"
    tag = MutableTag(job_id)
    old_digest = tag.set(0)
    since = int(time.time()) - 1
    try:
        selector(label, "eligible")
        old_secret = cluster.secrets.set(secret_name, old_value)
        old = create(
            cluster, job_id,
            "echo old; printf %s \"$CANARY\" | sha256sum; "
            "trap 'sleep 5; exit 0' TERM; while :; do sleep 0.1; done",
            image=tag.image, env={"CANARY": Secret(secret_name)}, requires={label: "eligible"},
            retries=1, timeout="4s", stop_timeout="9s",
        )
        retrying, _ = invoke("m4", job_id, f"{job_id}-retry")
        poll(lambda: run_read(retrying["id"], started))
        selector(label, None)
        queued, _ = invoke("m1", job_id, f"{job_id}-queued")
        held = run_read(queued["id"])
        assert held["state"] == "pending" and held["attempts"][0]["pod_id"] is None
        poll(lambda: run_read(retrying["id"], lambda run: run["attempts"][0]["state"] == "failed"))
        reads = tag.reads()
        new_digest = tag.set(1)
        new_secret = cluster.secrets.set(secret_name, new_value)
        new = create(cluster, job_id, "echo new; printf %s \"$CANARY\" | sha256sum; exit 0", refresh_images=True,
                     image=tag.image, env={"CANARY": Secret(secret_name)}, requires={label: "eligible"},
                     retries=1, timeout="5s", stop_timeout="1s")
        new_queued, _ = invoke("m4", job_id, f"{job_id}-new")
        assert new_queued["image"].endswith("@" + new_digest), (new_queued["image"], new_digest)
        assert tag.reads() > reads and new_digest != old_digest and new_secret.version > old_secret.version
        assert run_read(queued["id"])["attempts"][0]["pod_id"] is None
        assert len(run_read(retrying["id"])["attempts"]) == 1
        selector(label, "eligible")

        for requested, declaration, revision, digest, secret, token, accepted_states in (
            (retrying, "old", old.revision, old_digest, old_secret.version, old_value, ("failed",)),
            (queued, "old", old.revision, old_digest, old_secret.version, old_value, ("failed",)),
            (new_queued, "new", new.revision, new_digest, new_secret.version, new_value, ("succeeded",)),
        ):
            run = wait_state(requested["id"], *accepted_states, seconds=50)
            expected_hash = hashlib.sha256(token.encode()).hexdigest()
            trace = intervals(run, since)
            assert len(trace) == (1 if declaration == "new" else 2), run
            assert run["revision"] == revision, run
            assert run["image"].endswith("@" + digest) and run["trigger"] == "manual" and run["event_id"] is None
            for nth, life in enumerate(trace, 1):
                received, _ = logs("m4", run["id"], nth)
                config = [line["message"].strip().split()[0] for line in received]
                expected_image = event_at(life, "create")["image"]
                assert expected_image.endswith("@" + digest), (expected_image, digest)
                check_inputs(config, [declaration, expected_hash])
            state = rows("m2", f"SELECT run_trigger.event_seq, event, scheduled_at FROM run_trigger JOIN run USING(id)"
                         f" WHERE id='{run['id']}'")
            assert state == [{"event_seq": None, "event": None, "scheduled_at": None}]
            emit("pinned runtime inputs", declaration=declaration, revision=revision, secret_version=secret,
                 digest=digest, canary_sha256=expected_hash, trigger=state[0], run=run, runtime=trace)

        try:
            check_inputs(["new", hashlib.sha256(new_value.encode()).hexdigest()],
                         ["old", hashlib.sha256(old_value.encode()).hexdigest()])
        except AssertionError:
            emit("current inputs on retry control", rejected_by="observed declaration and secret fingerprint")
        else:
            raise AssertionError("current-input control passed the pinned input oracle")
    finally:
        selector(label, None)
        clear(cluster, job_id)
        cluster.secrets.remove(secret_name)


def timeouts(cluster, key):
    for name, shell, signal_code in (
        ("term-zero", "trap 'echo cleaning-up; exit 0' TERM", "0"),
        ("term-kill", "trap '' TERM", "137"),
    ):
        job_id = f"{key}-{name}"
        since = int(time.time()) - 1
        try:
            create(cluster, job_id, f"{shell}; while :; do sleep 0.1; done",
                   timeout="3s", stop_timeout="4s")
            run, requested = invoke("m1", job_id, f"{job_id}-run")
            final = wait_state(run["id"], "failed")
            attempt, = final["attempts"]
            assert "timed out after 3000 ms" in final["reason"] and final["exit_code"] is None
            trace, = intervals(final, since)
            term = event_at(trace, "kill", "15")["at_ns"]
            died = event_at(trace, "die")
            deadline = (attempt["started_at"] + 3000) * 1_000_000
            assert 0 <= term - deadline <= 3_000_000_000, (deadline, trace)
            assert died["exit"] == signal_code, (trace, final)
            grace_ms = (died["at_ns"] - term) / 1_000_000
            if signal_code == "137":
                assert 3900 <= grace_ms <= 6000, (grace_ms, trace)
            emit("explicit timeout", case=name, request_id=requested, run=final, runtime=trace,
                 deadline_to_term_ms=(term - deadline) / 1_000_000, term_to_die_ms=grace_ms)
        finally:
            clear(cluster, job_id)


def cancel(cluster, key):
    job_id = f"{key}-cancel"
    since = int(time.time()) - 1
    try:
        create(cluster, job_id, "trap 'sleep 5; exit 0' TERM; while :; do sleep 0.1; done",
               timeout="3s", stop_timeout="9s", retries=3)
        run, request = invoke("m1", job_id, f"{job_id}-run")
        run_id = run["id"]
        during_retry = poll(lambda: run_read(
            run_id, lambda value: value["state"] == "pending" and value["attempts"][0]["state"] == "failed",
        ))
        assert containers(during_retry["attempts"][0])

        def request_cancel(node):
            status, result, request_id = Http(node).call("POST", f"runs/{run_id}:cancel", {})
            assert status == 200, (status, result, request_id)
            return request_id

        with ThreadPoolExecutor(max_workers=9) as pool:
            concurrent = list(pool.map(request_cancel, VOTERS * 3))
        done = wait_state(run_id, "cancelled")
        trace = intervals(done, since)
        repeated = [request_cancel(node) for node in VOTERS]
        time.sleep(5)
        later = run_read(run_id)
        assert later["state"] == "cancelled" and done["attempts"] == later["attempts"]
        assert len(trace) == 1 and sum(a["started_at"] is not None for a in later["attempts"]) == 1
        records = rows("m2", f"SELECT seq FROM event WHERE type='run.cancelled' AND instr(data,'{run_id}')>0")
        assert len(records) == 1, records
        create(cluster, job_id, "exit 0", stop_timeout="1s")
        natural, _ = invoke("m4", job_id, f"{job_id}-natural")
        successful = wait_state(natural["id"], "succeeded")
        completed_requests = [
            Http(node).call("POST", f"runs/{natural['id']}:cancel", {}) for node in VOTERS
        ]
        assert all(status == 200 and result["state"] == "succeeded"
                   and result["attempts"] == successful["attempts"] for status, result, _ in completed_requests)
        emit("cancellation", request_id=request, retries=3, during_retry=during_retry, terminal=later,
             runtime=trace, cancel_requests=concurrent + repeated, cancelled_events=records,
             observation_after_release_ms=5000, terminal_noop_requests=[entry[2] for entry in completed_requests])
    finally:
        clear(cluster, job_id)


def ownership(cluster, key):
    job_id = f"{key}-partition"
    label = f"{job_id}-owner"
    alternate = "0000000000000002"
    since = int(time.time()) - 1
    try:
        selector(label, "eligible")
        # This fixture waits 60 seconds between suspicion and authoritative
        # loss. Give it time to commit Unknown before the attempt times out.
        timeout = 75
        create(cluster, job_id, "trap 'exit 0' TERM; while :; do sleep 0.1; done",
               timeout=f"{timeout}s", stop_timeout="2s", retries=1, requires={label: "eligible"})
        run, request = invoke("m4", job_id, f"{job_id}-run")
        active = wait_state(run["id"], "running")
        attempt = active["attempts"][0]
        assert machine_of(attempt) == WORKER
        poll(lambda: containers(attempt))
        selector(label, "eligible", alternate)
        # Stop only the worker daemon, leaving its workload and inner Docker running.
        # This severs the owner's heartbeat and control channel without releasing the pod.
        local(WORKER, "systemctl", "kill", "--signal=STOP", "--kill-whom=main", "nca")
        try:
            unknown = wait_state(run["id"], "unknown", seconds=90)
            deadline_after_partition = active["attempts"][0]["started_at"] / 1000 + timeout
            time.sleep(max(0, deadline_after_partition + 4 - time.time()))
            unchanged = run_read(run["id"])
            assert unchanged["state"] == "unknown" and len(unchanged["attempts"]) == 1
            assert containers(attempt)
            assert [entry["id"] for entry in Http("m1").ok(
                "GET", f"runs?job_id={job_id}&state=unknown",
            )["items"]] == [run["id"]]
            status, error, request_id = Http("m1").call("DELETE", f"jobs/{job_id}")
            assert status == 409 and code(error) == "conflict", (status, error, request_id)
            emit("unknown owner", request_id=request, unknown=unknown, after_timeout=unchanged,
                 old_container_present=True, observed_real_ms=round(time.time() * 1000),
                 deadline_ms=round(deadline_after_partition * 1000), alternate_eligible_machine=alternate,
                 remove_conflict_request=request_id)
        finally:
            local(WORKER, "systemctl", "kill", "--signal=CONT", "--kill-whom=main", "nca")

        replacement = poll(lambda: run_read(
            run["id"], lambda current: len(current["attempts"]) == 2 and
            current["attempts"][1]["started_at"] is not None,
        ))
        second = replacement["attempts"][1]
        replacement_container, = poll(lambda: containers(second))
        local(machine_of(second), "docker", "kill", replacement_container.decode())
        done = wait_state(run["id"], "failed", seconds=20)
        trace = intervals(done, since)
        assert len(trace) == 2 and done["attempts"][0]["state"] == "failed"
        emit("owner recovery", run=done, runtime=trace, replacement_terminated_by_fixture=True)
    finally:
        clear(cluster, job_id)
        selector(label, None)
        selector(label, None, alternate)


def main():
    cases = {"retries": retries, "logs": log_history, "pinning": pinning,
             "timeouts": timeouts, "cancel": cancel, "ownership": ownership}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path)
    parser.add_argument("--case", action="append", choices=cases)
    parser.add_argument("--usage-run")
    args = parser.parse_args()
    start_fixture()
    if args.usage_run:
        settled_usage(args.usage_run)
        return
    if (args.case is None or "logs" in args.case) and args.assets is None:
        parser.error("--assets is required when checking logs")
    key = f"manual-{uuid4().hex[:8]}"
    failed = []
    with sdk() as cluster:
        for name in args.case or cases:
            try:
                if name == "logs":
                    args.assets.mkdir(parents=True, exist_ok=True)
                    log_history(cluster, key, args.assets)
                else:
                    cases[name](cluster, key)
            except Exception:
                traceback.print_exc()
                emit("case failed", case=name, traceback=traceback.format_exc())
                failed.append(name)
    if failed:
        raise SystemExit(f"Failed cases: {', '.join(failed)}")


if __name__ == "__main__":
    main()
