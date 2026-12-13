#!/usr/bin/env python3
"""Verify scheduled admission with the daemon clock controlled on real voters."""

from contextlib import contextmanager
import argparse
import time
from uuid import uuid4

from nabedra_container_apps import Job

from attempts import MACHINE_ID, create, poll, run_read, selector, started, wait_state
from clock import healthy, virtual_clock
from replay import clear, history, invoke, leader, rows
from v3_fixture import Http, IMAGE, VOTERS, code, emit, local, sdk, start_fixture


MINUTE = 60_000
LOOP = "trap 'exit 0' TERM; while :; do sleep 0.1; done"


def scheduled(node, job, at):
    observed = [run for run in history(node, job) if run["scheduled_at"] == at]
    assert len(observed) <= 1, (job, at, observed)
    if observed:
        run, = observed
        assert run["trigger"] == "schedule"
        return run
    return None


def decisions(job, node="m2"):
    return rows(node, f"SELECT scheduled_at, job_run FROM cron_occurrence WHERE cron='_crons/{job}' ORDER BY scheduled_at")


def jump(offset, epoch_ms):
    offset(epoch_ms - round(time.time() * 1000))


def no_overlap(job, key):
    node = "m4"
    status, reply, request = Http(node).call("POST", f"jobs/{job}/runs", {}, {"Idempotency-Key": key})
    assert status == 409 and code(reply) == "conflict", (job, status, reply)
    return request


def overlap(cluster, prefix, offset, now, *, additional_allow=False):
    baseline = now() // MINUTE * MINUTE
    jump(offset, baseline + 20_000)
    states = ("queued", "stopping", "retry") if additional_allow else (
        "queued", "active", "stopping", "retry", "allowcron", "allowinterval",
    )
    names = {state: f"{prefix}-{state}" for state in states}
    retry_label = f"{prefix}-retry-owner"
    worker_only = f"{prefix}-absent-owner"
    originals = {}
    try:
        selector(retry_label, "yes")
        for state, name in names.items():
            opts = {"overlap": "allow" if additional_allow or state.startswith("allow") else "skip",
                    "schedule": "* * * * *" if state in {"active", "retry", "allowcron"} else "1m",
                    "stop_timeout": "25s" if state == "stopping" else "1s"}
            script = LOOP
            if state == "queued":
                opts["requires"] = {worker_only: "missing"}
            elif state == "stopping":
                script = "trap 'sleep 17; exit 0' TERM; while :; do sleep 0.1; done"
            elif state == "retry":
                script = "sleep 3; exit 13"
                opts.update({"requires": {retry_label: "yes"}, "retries": 1})
            create(cluster, name, script, **opts)
            originals[state], _ = invoke("m1", name, f"{name}-initial")
        for state in names.keys() - {"queued"}:
            poll(lambda: run_read(originals[state]["id"], started), seconds=20)
        selector(retry_label, None)
        cluster.jobs.runs.cancel(originals["stopping"]["id"])
        poll(lambda: run_read(originals["retry"]["id"], lambda run: run["attempts"][0]["state"] == "failed"))

        due = baseline + MINUTE
        assert now() < due, ("stage must finish before the due minute", now(), due)
        before = {state: run_read(originals[state]["id"]) for state in names}
        assert before["queued"]["state"] == "pending" and before["queued"]["attempts"][0]["pod_id"] is None
        assert before["stopping"]["state"] in {"running", "pending"}
        stopping_id = before["stopping"]["id"]
        assert rows("m2", f"SELECT stop, done FROM run WHERE id='{stopping_id}'") == [{"stop": 1, "done": 0}]
        assert before["retry"]["state"] == "pending" and len(before["retry"]["attempts"]) == 1
        conflict = {}
        if not additional_allow:
            assert before["active"]["state"] == "running"
            for state in ("queued", "active", "stopping", "retry"):
                conflict[state] = no_overlap(names[state], f"{names[state]}-conflict")
        jump(offset, due + 200)

        if additional_allow:
            allowed = {state: poll(lambda: scheduled("m2", name, due), seconds=10)
                       for state, name in names.items()}
            assert all(run["state"] != "skipped" for run in allowed.values())
            eligibility = {"stopping": due}
            for state, name, value in (("queued", worker_only, "missing"), ("retry", retry_label, "yes")):
                eligibility[state] = now()
                selector(name, value)
            for state in ("retry", "stopping", "queued"):
                original_id, scheduled_id = before[state]["id"], allowed[state]["id"]
                assert original_id != scheduled_id
                automatic = wait_state(scheduled_id, "running")
                original = wait_state(original_id, "running")
                first = time.monotonic()
                time.sleep(1.05)
                assert {run_read(run)["state"] for run in (original_id, scheduled_id)} == {"running"}
                assert 0 <= automatic["attempts"][0]["started_at"] - eligibility[state] <= 6000
                emit("allow with unfinished prior run", prior_state=state, previous=before[state],
                     original_running=original, scheduled=automatic, eligible_ms=eligibility[state],
                     sampled_overlap_s=round(time.monotonic() - first, 3), decisions=decisions(names[state]))
            return

        for state in ("queued", "active", "stopping", "retry"):
            name = names[state]
            skip = poll(lambda: scheduled("m2", name, due), seconds=10)
            assert skip["state"] == "skipped" and "overlap" in skip["reason"] and skip["scheduled_at"] == due
            assert all(attempt["pod_id"] is None for attempt in skip["attempts"])
            assert decisions(name) == [{"scheduled_at": due, "job_run": skip["id"]}]
            emit("scheduled skip", prior_state=state, previous=before[state], skipped=skip,
                 attempted_manual_request=conflict[state], decisions=decisions(name))
        for state in ("allowcron", "allowinterval"):
            name = names[state]
            automatic = poll(lambda: scheduled("m4", name, due), seconds=10)
            active = wait_state(automatic["id"], "running")
            run_ids = (originals[state]["id"], active["id"])
            assert run_ids[0] != run_ids[1]
            first = time.monotonic()
            for _ in range(3):
                assert {run_read(run)["state"] for run in run_ids} == {"running"}
                time.sleep(0.55)
            latency = active["attempts"][0]["started_at"] - due
            assert 0 <= latency <= 6000, (state, latency, active)
            emit("scheduled overlap allowed", form=state.removeprefix("allow"), due_ms=due,
                 start_latency_ms=latency, sampled_overlap_s=round(time.monotonic()-first-0.55, 3),
                 manual=before[state], scheduled=active, decisions=decisions(name))
    finally:
        for name in names.values():
            if name in {job.id for job in cluster.jobs.list()}:
                cluster.jobs.pause(name)
                clear(cluster, name)
        selector(retry_label, None)
        selector(worker_only, None)


def allow_waits(cluster, prefix, offset, now):
    overlap(cluster, f"{prefix}-extra", offset, now, additional_allow=True)


def signal(machine, signame):
    local(machine, "systemctl", "kill", f"--signal={signame}", "--kill-whom=main", "nca")


@contextmanager
def stopped(machines):
    changed = []
    try:
        for machine in machines:
            signal(machine, "STOP")
            changed.append(machine)
        yield
    finally:
        for machine in changed:
            signal(machine, "CONT")


def no_backlog(cluster, prefix, offset, now):
    for mode in ("pause", "no-scheduler"):
        job = f"{prefix}-{mode}"
        initial = now() // MINUTE * MINUTE + 30_000
        if initial < now():
            initial += MINUTE
        jump(offset, initial)
        try:
            create(cluster, job, "exit 0", schedule="1m", stop_timeout="1s")
            retained = []
            if mode == "pause":
                cluster.jobs.pause(job)
                manual, _ = invoke("m1", job, f"{job}-paused-manual")
                retained.append(wait_state(manual["id"], "succeeded")["id"])
                jump(offset, initial + 5 * MINUTE)
                assert decisions(job) == []
                cluster.jobs.resume(job)
            else:
                with stopped(VOTERS):
                    jump(offset, initial + 5 * MINUTE)
                poll(lambda: healthy("m2"))
            assert decisions(job) == []
            expected = initial + 5 * MINUTE + 30_000
            jump(offset, expected + 100)
            next_run = poll(lambda: scheduled("m2", job, expected))
            final = wait_state(next_run["id"], "succeeded")
            assert 0 <= final["attempts"][0]["started_at"] - expected <= 6000
            assert decisions(job) == [{"scheduled_at": expected, "job_run": final["id"]}]
            assert {item["id"] for item in history("m2", job)} == {*retained, final["id"]}
            emit("no schedule backlog", mode=mode, start_ms=initial, resume_ms=initial + 5 * MINUTE,
                 next=final, decisions=decisions(job), manual_ids=retained)
        finally:
            cluster.jobs.pause(job)
            clear(cluster, job)


def service_pid(machine):
    return int(local(machine, "systemctl", "show", "--property=MainPID", "--value", "nca").stdout)


def committed_before_leader_loss(cluster, prefix, offset, now):
    job = f"{prefix}-failover"
    label = f"{job}-owner"
    baseline = now() // MINUTE * MINUTE + MINUTE
    jump(offset, baseline + 24_000)
    try:
        create(cluster, job, "exit 0", schedule="1m", requires={label: "yes"}, stop_timeout="1s",
               daemon_defaults=True)
        target = baseline + MINUTE
        jump(offset, target + 250)
        committed = poll(lambda: scheduled("m2", job, target))
        assert committed["state"] == "pending" and not started(committed)
        defaults, = rows("m2", f"SELECT json_extract(spec,'$.job.timeout') AS timeout,"
                         f"json_extract(spec,'$.job.retries') AS retries FROM run WHERE id='{committed['id']}'")
        assert defaults == {"timeout": "3600000ms", "retries": 0}
        old = leader()
        surviving = [node for node in VOTERS if node != old]

        def replacement():
            try:
                status = Http(surviving[0]).ok("GET", "cluster/status")
                elected = f"m{int(status['leader_id'])}"
                return elected if elected in surviving and status["quorum_available"] else None
            except (OSError, AssertionError, TypeError):
                return None

        before_pid = service_pid(old)
        assert before_pid > 0
        signal(old, "KILL")
        new = poll(replacement)
        before = decisions(job, new)
        Http(new).ok("POST", f"machines/{MACHINE_ID}:label", {"labels": {label: "yes"}})
        result = poll(lambda: succeeded(new, committed["id"]))
        assert result["id"] == committed["id"] and len(result["attempts"]) == 1
        assert decisions(job, new) == before == [{"scheduled_at": target, "job_run": committed["id"]}]
        local(old, "systemctl", "start", "nca")
        poll(lambda: healthy(old))
        after_pid = service_pid(old)
        assert after_pid > 0 and after_pid != before_pid
        emit("committed runnable occurrence survived leader crash", old_leader=old, new_leader=new,
             old_pid=before_pid, restarted_pid=after_pid, signal="SIGKILL",
             committed=committed, terminal=result, decision=before, defaults=defaults)
    finally:
        cluster.jobs.pause(job)
        clear(cluster, job)
        selector(label, None)


def succeeded(node, run_id):
    result = Http(node).ok("GET", f"runs/{run_id}")
    return result if result["state"] == "succeeded" else None


def epoch_aligned(cluster, prefix, offset, now):
    job = f"{prefix}-grid"
    period = 5 * MINUTE
    first = (now() // period + 1) * period
    jump(offset, first - 30_000)
    try:
        initial = create(cluster, job, "echo original", schedule="5m", stop_timeout="1s")
        jump(offset, first + 100)
        original = poll(lambda: scheduled("m2", job, first))
        assert wait_state(original["id"], "succeeded")["revision"] == initial.revision
        jump(offset, first + 2 * MINUTE + 30_000)
        redeploy = create(cluster, job, "echo redeployed", schedule="5m", stop_timeout="1s")
        assert len(decisions(job)) == 1
        second = first + period
        jump(offset, second + 100)
        updated = poll(lambda: scheduled("m2", job, second))
        assert wait_state(updated["id"], "succeeded")["revision"] == redeploy.revision
        observed = decisions(job)
        assert [row["scheduled_at"] for row in observed] == [first, second]
        assert first % period == second % period == 0
        emit("epoch-aligned schedule after redeploy", initial_revision=initial.revision,
             new_revision=redeploy.revision, deployment_offset_ms=2 * MINUTE + 30_000,
             decisions=observed, deploy_time_anchor_rejected=True)
    finally:
        cluster.jobs.pause(job)
        clear(cluster, job)


def invalid_schedules(prefix):
    node = Http("m2")
    for variant, schedule, timezone in (("subminute", "59s", None), ("interval-zone", "1m", "UTC")):
        name = f"{prefix}-{variant}"
        spec = Job(name, image=IMAGE, command=["true"]).to_dict()
        spec["schedule"] = schedule
        if timezone is not None:
            spec["timezone"] = timezone
        revision = node.ok("GET", "cluster/status")["revision"]
        status, response, request = node.call("POST", "deploy", {"resources": [{"kind": "job", "spec": spec}]})
        assert status == 400 and code(response) == "invalid", (status, response, request)
        assert node.ok("GET", "cluster/status")["revision"] == revision
        assert node.call("GET", f"jobs/{name}")[0] == 404 and history("m2", name) == []
        emit("invalid schedule rejected", variant=variant, request_id=request, status=status,
             revision=revision, case=spec["schedule"], timezone=timezone)


def main():
    cases = {"overlap": overlap, "allow-waits": allow_waits, "backlog": no_backlog, "failover": committed_before_leader_loss,
             "grid": epoch_aligned}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", action="append", choices=cases)
    args = parser.parse_args()
    start_fixture()
    prefix = f"schedule-{uuid4().hex[:8]}"
    restart_delay = 30 if "failover" in (args.case or cases) else None
    with virtual_clock(restart_delay=restart_delay) as (advance, now), sdk() as cluster:
        advance(-45 * MINUTE)
        invalid_schedules(prefix)
        for case in args.case or cases:
            cases[case](cluster, prefix, advance, now)


if __name__ == "__main__":
    main()
