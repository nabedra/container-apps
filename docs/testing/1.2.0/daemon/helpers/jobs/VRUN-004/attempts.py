#!/usr/bin/env python3
"""VRUN-004: the credential of an infrastructure attempt, during the attempt and after four different endings.

One `capacity.needed` responder (an infrastructure job with unlimited retries) runs on the three-controller
fixture. A job-less app that asks for a label no machine has makes the daemon emit the event, and the job's
attempts follow each other with a new key each time:

    attempt 1  crash          the container's process is killed with SIGKILL from outside
    attempt 2  timeout kill   nothing is done; the daemon kills the attempt at the job's timeout (80 s)
    attempt 3  failover       the controller that holds the authority (the leader) is killed with SIGKILL
    attempt 4  clean exit     the process exits 0 (after printing its own key to its log: the scanner's control)

During each attempt the key does what an attempt may do and is refused what it may not (statuses and an
unchanged state compared). Every key is probed at all three voters every 0.15 s with a read (`GET /v3/info`)
and a write that reaches the handler of a live key (an invitation with an invalid label: 400 and no state
change; a revoked key is stopped at the gate with 401/403), and, from the moment the ending is triggered, with
a real worker invitation every 0.25 s (a write that changes state if accepted). The end of the attempt is
observed from the machine's Docker event stream (`die`, with Docker's own nanosecond timestamp).

The authority timeline of a case: trigger, observed end, first answer that refused the old key (overall and
per voter), last answer that accepted it, every write accepted after the observed end, every answer that
accepted the key after the first refusal, and the next attempt's key (which must differ and be accepted).
Both clocks are the host's: the probes and Docker's events share one kernel clock.
"""

from datetime import datetime
import json
import random
import threading
import time
from uuid import uuid4

from nabedra_container_apps import App, Job

import matrix
import routes
from callbacks import poll
from protected import check_keys
from v3_fixture import IMAGE, VOTERS, WORK, Http, code, emit, key_for, local, sdk
from vrun4_lib import (DockerEvents, KeyProbe, Rec, attempt_of, canaries_of, container_state, env_of, fingerprint,
                       iso, ms, now_ns, remove_job, token_id_of)

LOOP = ["sh", "-c", 'while [ ! -e /tmp/vrun4-exit ]; do if [ -e /tmp/vrun4-leak ]; then rm -f /tmp/vrun4-leak; '
                    'echo "LEAK-CONTROL $NCA_API_KEY"; fi; sleep 1; done']
CASES = ("crash", "timeout kill", "authority failover", "clean exit")
TIMEOUT = 80
LIMIT_MS = 5000


def next_attempt(job, after):
    found = attempt_of(job)
    if found and found[2] > after:
        pod, _, _ = found
        state = container_state(pod["node"], pod["id"])
        if state and state.get("Running"):
            return found
    return None


def persist_canaries(label, values):
    with (WORK / "canaries.jsonl").open("a") as handle:
        handle.write(json.dumps({"label": label, "values": values}) + "\n")


def quiet_tables(admin, node):
    first = matrix.table_digests(admin, node)
    time.sleep(12)
    second = matrix.table_digests(admin, node)
    return sorted(t for t in first if first[t] != second[t] and t in matrix.STATE)


def digest(admin, node, ignore):
    return matrix.state_digest(admin, node, tuple(t for t in matrix.STATE if t not in ignore))


def during_attempt(case, key, admin, admin_key, ignore, canaries, effective):
    """What the key may and may not do while its attempt runs; every refusal leaves the state unchanged."""
    callers = {n: Rec(n, key, tls_key=admin_key) for n in VOTERS}
    rng = random.Random(case)
    bad_label = {"role": "worker", "labels": {"bad key!": "x"}}
    plan = [
        ("handshake", "GET", "info", None, {200}),
        ("cluster status read", "GET", "cluster/status", None, {200}),
        ("cluster resources read", "GET", "cluster/resources", None, {200}),
        ("machines read", "GET", "machines", None, {200}),
        ("worker invitation with an invalid label (passes authorization, handler rejects)", "POST",
         "machines:invite", bad_label, {400}),
        ("confirmation of an unknown token (passes authorization)", "POST", "tokens/tok-unknown:confirm", {}, {404}),
        ("invitation of a controller", "POST", "machines:invite", {"role": "controller"}, {403}),
        ("drain of a controller", "POST", "machines/0000000000000001:drain", {}, {403}),
        ("removal of a controller", "DELETE", "machines/0000000000000001", None, {403}),
        ("token inventory", "GET", "tokens", None, {403}),
        ("minting an admin key", "POST", "tokens", {"scope": "admin"}, {403}),
        ("secret inventory", "GET", "secrets", None, {403}),
        ("app inventory", "GET", "apps", None, {403}),
        ("deploy preview", "POST", "deploy", {"dry_run": True, "resources": [
            {"kind": "app", "spec": App("vrun4-attempt-probe", image=IMAGE, scale=0).to_dict()}]}, {403}),
        ("removal of a job", "DELETE", "jobs/vrun4-attempt-probe", None, {403}),
        ("answer to a volume request that is not its own", "POST",
         "volumes/vr-0000000000000001-v-0000000000000000:done", {}, {403}),
        ("backup", "GET", "backup", None, {403}),
        ("restore authority", "GET", "restore-authority", None, {403}),
    ]
    results, failures = [], 0
    start = digest(admin, "m2", ignore)
    for label, method, path, body, wanted in plan:
        voter = rng.choice(VOTERS)
        before = digest(admin, "m2", ignore)
        status, reply, request_id = callers[voter].call(method, path, body)
        after = digest(admin, "m2", ignore)
        check_keys(reply, canaries)
        ok = status in wanted and before == after
        failures += not ok
        results.append({"action": label, "voter": voter, "expected": sorted(wanted), "observed": status,
                        "code": code(reply), "state_unchanged": before == after, "request_id": request_id})
    return results, failures, digest(admin, "m2", ignore) == start


def watch_leader(survivors, old, found):
    """The first time a survivor reports another leader with quorum: when the new authority exists."""
    while not found.get("stop"):
        for node in survivors:
            try:
                status = Http(node).call("GET", "cluster/status")[1]
            except Exception:
                continue
            if status and status.get("leader_id") not in (None, old) and status.get("quorum_available"):
                found.setdefault("at_ns", now_ns())
                found.setdefault("leader", status["leader_id"])
                found.setdefault("seen_by", node)
                return
        time.sleep(0.03)


class Effective(threading.Thread):
    def __init__(self, probe, nodes, interval=0.25, delay=0.0):
        super().__init__(daemon=True)
        self.probe, self.nodes, self.interval, self.delay = probe, nodes, interval, delay
        self.halt = threading.Event()

    def run(self):
        i = 0
        if self.halt.wait(self.delay):
            return
        while not self.halt.is_set():
            self.probe.effective("after trigger", self.nodes[i % len(self.nodes)])
            i += 1
            time.sleep(self.interval)


def main():
    admin = Rec("m2")
    admin_key = key_for()
    prefix = f"at-{uuid4().hex[:6]}"
    job = f"{prefix}-prov"
    workload = {"image": IMAGE, "reserved_cpu": 0.1, "reserved_memory": "32Mi", "stop_timeout": "1s"}
    cluster = sdk()
    canaries = [admin_key]
    timelines, previous, minted = [], [], []
    ignore = quiet_tables(admin, "m2")
    emit("tables that change by themselves on this fixture, excluded from the state comparisons", tables=ignore)
    last = 0
    try:
        cluster.deploy(Job(job, on=["capacity.needed"], infrastructure=True, timeout=f"{TIMEOUT}s", command=LOOP,
                           **workload))
        cluster.deploy(App(f"{prefix}-short", port=None, command=["sleep", "3600"],
                           requires={"vrun4-no-machine": "x"}, **workload))
        emit("responder and shortage deployed", job=job, timeout_s=TIMEOUT)
        for index, case in enumerate(CASES, 1):
            pod, run, number = poll(lambda: next_attempt(job, last), 240)
            last = number
            node, container = pod["node"], pod["id"]
            env = env_of(pod)
            key = env["NCA_API_KEY"]
            canaries += canaries_of(key)
            persist_canaries(f"{case} attempt {number}", canaries_of(key))
            started = container_state(node, container)["StartedAt"]
            event_log = DockerEvents(node)
            time.sleep(0.5)
            # the attempt is live: every earlier key is refused, this one is accepted
            current = Rec("m4", key, tls_key=admin_key)
            earlier = [Rec("m4", k, tls_key=admin_key).call("GET", "info")[0] for k in previous]
            first_use = current.call("GET", "info")[0]
            emit("attempt starts", case=case, attempt=number, run=run, machine=node, container=container[:12],
                 started_at=started, key_fingerprint=fingerprint(key), token_id=token_id_of(key),
                 endpoint_host=env["NCA_ENDPOINT"].split("//")[-1].split(":")[0],
                 earlier_keys_status=earlier, new_key_status=first_use,
                 distinct_from_earlier=fingerprint(key) not in [fingerprint(k) for k in previous])
            assert first_use == 200 and all(s in (401, 403) for s in earlier)
            probe = KeyProbe(key, admin_key).start()
            time.sleep(1.0)
            results, failures, unchanged = during_attempt(case, key, admin, admin_key, ignore, canaries, None)
            emit("during the attempt", case=case, attempt=number, actions=results, failures=failures,
                 state_unchanged_over_all=unchanged)
            if index == 1:
                # one real allowed write with an effect: invitation of a worker and its confirmation
                real = Rec("m1", key, tls_key=admin_key)
                status, invite, request_id = real.call("POST", "machines:invite", {"role": "worker", "expires_in": 600000})
                assert status == 201, (status, code(invite))
                canaries += canaries_of(invite["value"])
                persist_canaries("worker invitation of attempt 1", canaries_of(invite["value"]))
                confirm = real.call("POST", f"tokens/{invite['id']}:confirm", {})
                minted.append(invite["id"])
                emit("allowed write with an effect", attempt=number, invite_status=status, confirm_status=confirm[0],
                     active=confirm[1].get("active") if isinstance(confirm[1], dict) else None, request_id=request_id)
            survivors = list(VOTERS)
            trigger = None
            leader_watch = None
            leader = None
            if case == "crash":
                pid = container_state(node, container)["Pid"]
                trigger = now_ns()
                local(node, "kill", "-9", str(pid))
            elif case == "authority failover":
                leader = f"m{int(admin.ok('GET', 'cluster/status')['leader_id'])}"
                survivors = [n for n in VOTERS if n != leader]
                leader_watch = {}
                threading.Thread(target=watch_leader, args=(survivors, f"{int(leader[1:]):016d}", leader_watch),
                                 daemon=True).start()
                trigger = now_ns()
                local(leader, "sh", "-c", "systemctl kill -s KILL nca; systemctl stop nca", check=False)
                emit("authority lost", leader=leader, attempt_machine=node, kill_issued=iso(trigger))
            elif case == "clean exit":
                local(node, "docker", "exec", container, "touch", "/tmp/vrun4-leak")
                time.sleep(3)
                trigger = now_ns()
                local(node, "docker", "exec", container, "touch", "/tmp/vrun4-exit")
            # real writes start with the ending; a timeout has no trigger, so they start 20 s before its deadline
            delay = 0.0
            if case == "timeout kill":
                born = datetime.fromisoformat(started[:26].rstrip("Z") + "+00:00").timestamp()
                delay = max(0.0, born + TIMEOUT - 20 - time.time())
            effective = Effective(probe, survivors, delay=delay)
            effective.start()
            # observe the end of the container (for a failover on a surviving machine it may come later)
            if case == "authority failover":
                try:
                    end = poll(lambda: event_log.find(container, "die"), 40)
                except AssertionError:
                    end = None
            else:
                end = poll(lambda: event_log.find(container, "die"), 200)
            if trigger is None:
                trigger = end["time_ns"]
            # wait until every voter that is up refuses the key, then keep probing for three more seconds
            def refused_everywhere():
                shot = probe.timeline(trigger - 2 * 10**9)
                nodes = [n for n in survivors]
                return all(shot["voters"][n]["first_refused_ns"] for n in nodes) and shot
            shot = poll(refused_everywhere, 60)
            time.sleep(3)
            effective.halt.set()
            effective.join()
            probe.stop()
            t_end = int(end["time_ns"]) if end else None
            timeline = probe.timeline(trigger - 2 * 10**9)
            accepted_writes = [s for s in probe.effective_samples
                               if s["status"] == 201 and (t_end is None or s["sent_ns"] >= t_end)]
            late_accept = [s for s in probe.effective_samples if s["status"] == 201
                           and timeline["first_refused_ns"] and s["sent_ns"] > timeline["first_refused_ns"]]
            minted += [s["token_id"] for s in probe.effective_samples if s["token_id"]]
            guard_writes = [s for s in probe.samples if s["kind"] == "write" and s["status"] is not None
                            and KeyProbe.accepted(s) and t_end is not None and s["received_ns"] >= t_end]
            first_refused = timeline["first_refused_ns"]
            record = {
                "case": case, "attempt": number, "run": run, "machine": node,
                "trigger_ns": trigger, "trigger_at": iso(trigger),
                "observed_end_ns": t_end, "observed_end_at": iso(t_end) if t_end else None,
                "observed_end_arrival_ns": end["arrival_ns"] if end else None,
                "exit_code": end["exit"] if end else None,
                "first_refused_at": iso(first_refused) if first_refused else None,
                "first_refused_by": timeline["first_refused_voter"], "first_refused_status": timeline["first_refused_status"],
                "refused_after_trigger_ms": ms(first_refused - trigger) if first_refused else None,
                "refused_after_observed_end_ms": ms(first_refused - t_end) if first_refused and t_end else None,
                "limit_ms": LIMIT_MS,
                "per_voter": {n: {"last_accepted_after_trigger_ms": ms(v["last_accepted_ns"] - trigger)
                                   if v["last_accepted_ns"] else None,
                                   "first_refused_after_trigger_ms": ms(v["first_refused_ns"] - trigger)
                                   if v["first_refused_ns"] else None,
                                   "first_refused_status": v["first_refused_status"], "answers": v["answers"]}
                              for n, v in timeline["voters"].items()},
                "answers_that_accepted_after_first_refusal": timeline["accepted_after_first_refusal"],
                "real_writes_sent": len(probe.effective_samples),
                "real_writes_accepted_after_observed_end": [
                    {"sent_after_end_ms": ms(s["sent_ns"] - t_end), "status": s["status"]} for s in accepted_writes],
                "real_writes_accepted_after_first_refusal": len(late_accept),
                "handler_reaching_probes_accepted_after_observed_end": len(guard_writes),
                "probe_answers": len(probe.samples),
            }
            if case == "authority failover":
                record["authority"] = {
                    "leader_killed": leader, "attempt_machine": node, "attempt_on_killed_controller": node == leader,
                    "new_leader_observed_ms_after_kill": ms(leader_watch["at_ns"] - trigger) if leader_watch.get("at_ns") else None,
                    "new_leader": leader_watch.get("leader"), "seen_by": leader_watch.get("seen_by"),
                    "old_key_refused_ms_after_new_leader_observed": ms(first_refused - leader_watch["at_ns"])
                    if first_refused and leader_watch.get("at_ns") else None,
                    "old_container_died_ms_after_kill": ms(end["time_ns"] - trigger) if end else None,
                    "old_container_state_after_refusal": (container_state(node, container) or {}).get("Status"),
                }
                leader_watch["stop"] = True
            record["within_limit_of_observed_end"] = (record["refused_after_observed_end_ms"] is not None
                                                       and record["refused_after_observed_end_ms"] <= LIMIT_MS)
            record["within_limit_of_trigger"] = (record["refused_after_trigger_ms"] is not None
                                                 and record["refused_after_trigger_ms"] <= LIMIT_MS)
            timelines.append(record)
            emit("authority timeline", **record)
            event_log.close()
            previous.append(key)
            if case == "authority failover":
                local(leader, "systemctl", "start", "nca")
                poll(lambda: Http(leader).ok("GET", "cluster/status")["quorum_available"], 90)
                poll(lambda: len(Http("m2").ok("GET", "cluster/status")["voter_ids"]) == 3, 60)
        run_done = poll(lambda: (r := admin.ok("GET", f"runs/{run}"))["state"] in ("succeeded", "failed") and r, 60)
        emit("run after the last attempt", run=run, state=run_done["state"],
             attempts=[{"attempt": a.get("attempt"), "state": a.get("state"), "exit_code": a.get("exit_code"),
                        "reason": a.get("reason")} for a in run_done["attempts"]])
        all_previous = [Rec("m4", k, tls_key=admin_key).call("GET", "info")[0] for k in previous]
        emit("every key after the run", statuses=all_previous,
             fingerprints=[fingerprint(k) for k in previous], distinct=len({fingerprint(k) for k in previous}) == len(previous),
             token_ids=[token_id_of(k) for k in previous])
        # keep the run's logs for the scan (the fourth attempt printed its own key as the scanner's control)
        logs = {}
        for attempt in range(1, len(CASES) + 1):
            with cluster.jobs.runs.logs(run, attempt=attempt, tail=200) as stream:
                logs[attempt] = [entry.message for entry in stream]
        (WORK / "scan").mkdir(exist_ok=True)
        (WORK / "scan" / "attempt-run-logs.json").write_text(json.dumps({"run": run, "logs": logs}))
        emit("run logs kept for the scan", lines={k: len(v) for k, v in logs.items()})
        bad = [t["case"] for t in timelines if not t["within_limit_of_observed_end"]]
        stale = [t["case"] for t in timelines if t["real_writes_accepted_after_first_refusal"]
                 or t["answers_that_accepted_after_first_refusal"]]
        emit("summary", cases=[t["case"] for t in timelines], over_limit=bad, stale_after_first_refusal=stale,
             writes_accepted_after_observed_end={t["case"]: len(t["real_writes_accepted_after_observed_end"])
                                                   for t in timelines})
        WORK.joinpath("scan", "attempt-timelines.json").write_text(json.dumps(timelines, indent=1))
    finally:
        for token in minted:
            admin.call("DELETE", f"tokens/{token}")
        remove_job(admin, job)
        admin.call("DELETE", f"apps/{prefix}-short")
        cluster.close()
        emit("cleanup", prefix=prefix, minted_tokens_revoked=len(minted))


if __name__ == "__main__":
    main()
