#!/usr/bin/env python3
"""Verify ordinary event jobs against the disposable four-machine fixture."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from queue import Empty, Queue
import secrets
import ssl
import subprocess
import tempfile
from threading import Thread
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Secret, Webhook, webhook

from attempts import logs, poll, selector
from clock import CLOCK, DROP_IN, INTERPOSER, healthy, virtual_clock
from replay import clear, rows
from v3_fixture import Http, IMAGE, SUBNET, VOTERS, WORK, code, emit, local, sdk, spec, start_fixture


DISPATCH_TOLERANCE_MS = 2000  # one 1 s job pass plus 1 s
PROBE = """
import json, os, sys
from dataclasses import asdict
from nabedra_container_apps import Event
parsed = asdict(Event.from_env())
parsed["timestamp"] = round(parsed["timestamp"].timestamp() * 1000)
print(json.dumps({"env": json.loads(os.environ["NCA_EVENT"]), "sdk": parsed}), flush=True)
sys.exit(int(sys.argv[1]))
"""
compile(PROBE, "<event workload>", "exec")


def prefix():
    return f"vrun3-{uuid4().hex[:8]}"


def normalize(event):
    value = asdict(event)
    value["timestamp"] = round(value["timestamp"].timestamp() * 1000)
    return value


def clean_wire(value):
    return {key: item for key, item in value.items()
            if item is not None or key not in {"job_id", "run_id", "app_id", "machine_id"}}


def leader(http=None):
    http = http or Http("m2")
    return f"m{int(http.ok('GET', 'cluster/status')['leader_id'])}"


@contextmanager
def relinquish(machine):
    peer = next(other for other in VOTERS if other != machine)
    http = Http(peer)
    local(machine, "systemctl", "stop", "nca")
    try:
        def elected():
            try:
                status = http.ok("GET", "cluster/status")
                return status if status["quorum_available"] and int(status["leader_id"]) != int(machine[1:]) else None
            except (AssertionError, OSError, TypeError):
                return None

        status = poll(elected, seconds=30)
        current = int(status["leader_id"])
        term, = rows(f"m{current}", "SELECT MAX(term) AS term FROM log", "raft")
        emit("leader failover", stopped=machine, leader=current, term=term["term"],
             revision=status["revision"])
        yield http
    finally:
        local(machine, "systemctl", "start", "nca")
        poll(lambda: healthy(machine))


@contextmanager
def receiver():
    address = f"{SUBNET}.1"
    trust = "/usr/local/share/ca-certificates/vrun003-receiver.crt"
    signing = secrets.token_hex(32)
    received = Queue()
    seen = set()

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            try:
                event = webhook.verify(body, self.headers, secret=signing)
            except Exception:
                self.send_response(400)
                self.end_headers()
                received.put(None)
                return
            wire = json.loads(body)
            status = 503 if event.id not in seen and (wire.get("app_id") or "").endswith("-retry") else 204
            seen.add(event.id)
            self.send_response(status)
            self.end_headers()
            received.put((status, wire, normalize(event)))

        def log_message(self, *_):
            pass

    with tempfile.TemporaryDirectory(prefix="vrun003-tls-") as directory:
        ca, ca_key, cert, key, csr, ext = [Path(directory) / file for file in
                                          ("ca.crt", "ca.key", "receiver.crt", "receiver.key", "receiver.csr", "ext")]
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048", "-days", "1",
                        "-subj", "/CN=VRUN-003 local CA", "-keyout", str(ca_key), "-out", str(ca)],
                       check=True, capture_output=True)
        subprocess.run(["openssl", "req", "-nodes", "-newkey", "rsa:2048", "-subj", f"/CN={address}",
                        "-keyout", str(key), "-out", str(csr)], check=True, capture_output=True)
        ext.write_text(f"subjectAltName=IP:{address}\nextendedKeyUsage=serverAuth\n")
        subprocess.run(["openssl", "x509", "-req", "-in", str(csr), "-CA", str(ca), "-CAkey", str(ca_key),
                        "-CAcreateserial", "-out", str(cert), "-days", "1", "-extfile", str(ext)],
                       check=True, capture_output=True)
        installed = []
        with ThreadingHTTPServer((address, 0), Receiver) as server:
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                for machine in VOTERS:
                    local(machine, "test", "!", "-e", trust)
                    installed.append(machine)
                    local(machine, "sh", "-ec",
                          f"cat > {trust}; update-ca-certificates; systemctl restart nca", data=ca.read_bytes())
                    poll(lambda: healthy(machine))
                yield f"https://{address}:{server.server_port}/events", signing, received
            finally:
                server.shutdown()
                thread.join()
                for machine in installed:
                    local(machine, "sh", "-ec", f"rm -f {trust}; update-ca-certificates --fresh; systemctl restart nca")
                    poll(lambda: healthy(machine))


def app(name, **kwargs):
    return App(name, image=IMAGE, port=None, command=["sleep", "1800"],
               stop_timeout="1s", **kwargs)


def job(name, events=None, *, status=0, sdk_probe=False, **kwargs):
    command = ["python3", "-c", PROBE, str(status)] if sdk_probe else ["sh", "-ec", f"exit {status}"]
    options = dict(image=(WORK / "vrun003/image").read_text().strip() if sdk_probe else IMAGE,
                   command=command, stop_timeout="1s", reserved_cpu=0.1, reserved_memory="64Mi", **kwargs)
    return Job(name, on=events, **options) if events else Job(name, **options)


def deploy(http, kind, objects):
    return http.ok("POST", "deploy", {"resources": [spec(kind, object_) for object_ in objects]})


def committed_job_runs(machine, name):
    return rows(machine, "SELECT t.id,t.event_seq,t.ancestry,t.dispatched,t.retry_at,r.done "
                f"FROM run_trigger t JOIN run r USING(id) WHERE t.job='{name}' ORDER BY t.event_seq")


def details(http, ids):
    return [http.ok("GET", f"runs/{run_id}") for run_id in ids]


def delete_apps(http, apps):
    if not apps:
        return
    # The bulk API uses upsert and the per-object delete endpoint for these declarations.
    with ThreadPoolExecutor(max_workers=6) as pool:
        statuses = list(pool.map(lambda name: http.call("DELETE", f"apps/{name}")[0], apps))
    assert all(status in (200, 404) for status in statuses), statuses


def validate_rejections(http, name):
    baseline = http.ok("GET", "cluster/status")["revision"]
    for label, on in {"overlap": ["app.*", "app.created"], "unknown": ["app.unknown"],
                      "empty-list": [], "empty-pattern": [""]}.items():
        invalid_id = f"{name}-{label}"
        wire = job(invalid_id, ["app.created"]).to_dict()
        wire["on"] = on
        status, response, request = http.call("POST", "deploy", {"resources": [{"kind": "job", "spec": wire}]})
        emit("subscription rejected", case=label, status=status, code=code(response), request_id=request)
        assert status == 400
        assert http.call("GET", f"jobs/{invalid_id}")[0] == 404
        assert not http.ok("GET", f"runs?job_id={invalid_id}")["items"]
    for body in ({}, {"event": {"id": 9000000, "type": "app.created"}}):
        status, response, request = http.call("POST", f"jobs/{name}/runs", body,
                                              {"Idempotency-Key": uuid4().hex})
        emit("manual event job request rejected", status=status, code=code(response),
             has_synthetic_event=bool(body), request_id=request)
        assert status == 400
    assert http.ok("GET", "cluster/status")["revision"] == baseline


def watch_n(watch, count):
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(lambda: [normalize(next(watch)) for _ in range(count)])
        try:
            return future.result(timeout=90)
        finally:
            watch.close()


def probe_log(run, attempt=1):
    def read():
        data, _ = logs("m2", run, attempt)
        for line in data:
            if line.get("message", "").startswith('{"env":'):
                return json.loads(line["message"])
        return None

    return poll(read, seconds=30)


def admission():
    name = prefix()
    old = f"{name}-earlier"
    blocker = f"{name}-full"
    names = [f"{name}-{index:02d}" for index in range(19)] + [f"{name}-retry"]
    label = f"{name}-worker"
    http = Http("m2")
    with sdk() as cluster, receiver() as (url, signing, received):
        try:
            resources = http.ok("GET", "cluster/resources")
            emit("capacity baseline", resources=resources)
            selector(label, "yes")
            deploy(http, "app", [app(old, scale=0)])
            # The exact-capacity hold is derived from the worker's own resource report.
            machine = http.ok("GET", "machines/0000000000000003")
            alloc = machine["resources"]["allocatable"]
            deploy(http, "app", [app(blocker, reserved_cpu=alloc["cpu"], reserved_memory="64Mi",
                                     requires={label: "yes"})])
            poll(lambda: [pod for pod in http.ok("GET", f"apps/{blocker}/pods")["items"] if pod["state"] == "ready"])
            cluster.secrets.set(name, signing)
            cluster.deploy(
                job(name, ["app.created"], sdk_probe=True, requires={label: "yes"}),
                Webhook(name, url=url, events=["app.created"], secret=Secret(name)),
            )
            test_hook = cluster.webhooks.test(name)
            emit("signed webhook preflight", ok=test_hook.ok, message=test_hook.message)
            assert test_hook.ok
            test_received = received.get(timeout=10)
            assert test_received[0] == 204 and test_received[1]["type"] == "webhook.test"
            validate_rejections(http, name)
            assert not committed_job_runs("m2", name)
            earlier = event_rows("m2", f"type='app.created' AND json_extract(data,'$.app_id')='{old}'")
            assert len(earlier) == 1
            emit("registration boundary", pre_registration=earlier[0], admitted_before_post_registration_commits=0)
            stream = cluster.watch(events=["app.created", "app.updated"])
            start_cursor = stream.cursor
            deploy(http, "app", [app(item, scale=0) for item in names[:10]])
            before = leader(http)
            with relinquish(before) as peer:
                deploy(peer, "app", [app(item, scale=0) for item in names[10:]])
                deploy(peer, "app", [app(item, scale=0, env={"UPDATE": "1"}) for item in names])
            after = leader(http)
            watched = watch_n(stream, 40)
            matches = [event for event in watched if event["type"] == "app.created"]
            nonmatches = [event for event in watched if event["type"] == "app.updated"]
            assert len(matches) == len(nonmatches) == 20
            assert {event["app_id"] for event in matches} == set(names)
            assert {event["app_id"] for event in nonmatches} == set(names)
            staged = committed_job_runs("m2", name)
            assert [row["event_seq"] for row in staged] == [event["id"] for event in matches]
            assert all(not row["dispatched"] and not row["done"] for row in staged)
            ids = [row["id"] for row in staged]
            pending = details(http, ids)
            assert all(run["state"] == "pending" and not run["attempts"] for run in pending), pending
            expected = {event["id"]: event for event in matches}
            acknowledgments = set()
            rejected = set()
            while len(acknowledgments) < 20:
                try:
                    item = received.get(timeout=40)
                except Empty:
                    emit("webhook receive timed out", history=http.ok("GET", f"webhooks/{name}/deliveries"))
                    raise
                assert item is not None, "receiver rejected the signature"
                status, wire, parsed = item
                assert clean_wire(wire) == clean_wire(parsed) == clean_wire(expected[wire["id"]])
                emit("webhook receiver", status=status, body=wire, sdk=parsed)
                (acknowledgments if status == 204 else rejected).add(wire["id"])
            retry, = [event["id"] for event in matches if event["app_id"].endswith("-retry")]
            assert acknowledgments == set(expected) and rejected == {retry}

            def webhook_history():
                result = http.ok("GET", f"webhooks/{name}/deliveries?limit=100")["items"]
                if len(result) == 20 and all(item["state"] == "delivered" for item in result):
                    return result

            delivery_history = poll(webhook_history)
            assert next(item for item in delivery_history if item["event_id"] == retry)["attempts"] >= 2
            emit("capacity hold", cursor_before=start_cursor, cursor_after=watched[-1]["cursor"],
                 before_leader=before, after_leader=after, nonmatches=nonmatches, pending=pending,
                 webhook_retry=retry, webhook_history=delivery_history,
                 worker_resources=http.ok("GET", "machines/0000000000000003")["resources"])
            # Re-elect while the committed queue is unavailable to the ordinary scheduler.
            with relinquish(after):
                pass
            assert committed_job_runs("m2", name) == staged
            delete_apps(http, [blocker])
            terminal = poll(lambda: all((item["done"] for item in committed_job_runs("m2", name))), seconds=180)
            assert terminal
            finals = details(http, ids)
            observed = committed_job_runs("m2", name)
            assert [(row["id"], row["event_seq"], row["dispatched"]) for row in observed] == [
                (run_id, event["id"], 1) for run_id, event in zip(ids, matches, strict=True)
            ]
            last_start = 0
            for event, run in zip(matches, finals, strict=True):
                attempt, = run["attempts"]
                pod = probe_log(run["id"])
                assert clean_wire(pod["env"]) == clean_wire(pod["sdk"]) == clean_wire(event)
                assert run["state"] == "succeeded" and attempt["started_at"] > last_start
                assert attempt["machine_id"] == "0000000000000003"
                last_start = attempt["started_at"]
                emit("committed and executed", watch=event, run=run, container=pod)
        finally:
            cluster.webhooks.remove(name)
            clear(cluster, name)
            cluster.secrets.remove(name)
            delete_apps(http, [old, blocker, *names])
            selector(label, None)


def event_rows(machine, where):
    return rows(machine, f"SELECT seq,type,ts,data FROM event WHERE {where} ORDER BY seq")


def retry():
    name = prefix()
    source = f"{name}-source"
    http = Http("m2")
    delays = (1, 2, 4, 8, 16, 32, 64, 128, 256)
    with virtual_clock() as (advance, now), sdk() as cluster:
        try:
            offset = -900_000
            advance(offset)
            deploy(http, "job", [job(name, ["app.created"], status=42, sdk_probe=True)])
            deploy(http, "app", [app(source, scale=0)])
            trigger, = poll(lambda: committed_job_runs("m2", name))
            run = trigger["id"]
            failures = []
            observed = []
            for attempt in range(1, 11):
                def complete():
                    detail = http.ok("GET", f"runs/{run}")
                    if len(detail["attempts"]) >= attempt and detail["attempts"][attempt - 1]["finished_at"]:
                        return detail

                current = poll(complete, seconds=30)
                done = current["attempts"][attempt - 1]
                assert done["attempt"] == attempt and done["exit_code"] == 42
                assert done["pod_id"] not in [previous["pod_id"] for previous in observed]
                observed.append(done)
                assert current["event_id"] == trigger["event_seq"]
                if attempt > 1:
                    gap = done["created_at"] - observed[-2]["finished_at"]
                    expected = delays[attempt - 2] * 1000
                    emit("ordinary retry interval", run=run, event_id=current["event_id"], attempt=attempt,
                         expected_ms=expected, observed_ms=gap, within_bound=expected <= gap <= expected + DISPATCH_TOLERANCE_MS)
                    if not expected <= gap <= expected + DISPATCH_TOLERANCE_MS:
                        failures.append((attempt, gap, expected))
                if attempt == 10:
                    assert current["state"] == "failed"
                    break
                due = done["finished_at"] + delays[attempt - 1] * 1000
                state, = committed_job_runs("m2", name)
                emit("ordinary retry scheduled", next_attempt=attempt + 1, now=now(), due=due, trigger=state)
                assert state["retry_at"] == due
                jump = due - now() - 600
                if jump > 1200:
                    offset += jump
                    advance(offset)

            pinned = [probe_log(run, attempt) for attempt in range(1, 11)]
            assert all(pod == pinned[0] for pod in pinned)
            assert clean_wire(pinned[0]["env"]) == clean_wire(pinned[0]["sdk"])
            assert pinned[0]["env"]["id"] == trigger["event_seq"]
            advance(offset + 301_000)
            time.sleep(3)
            terminal = http.ok("GET", f"runs/{run}")
            assert terminal["attempts"] == current["attempts"] and terminal["state"] == "failed"
            assert len(committed_job_runs("m2", name)) == 1
            emit("ordinary retry terminal", virtual_check_at=now(), run=terminal, container=pinned[0],
                 invariant_violations=failures, input_observations=len(pinned))
            assert not failures, failures
        finally:
            clear(cluster, name)
            delete_apps(http, [source])


def saturation():
    name = prefix()
    label = f"{name}-held"
    first = f"{name}-old"
    names = [f"{name}-{sequence:03d}" for sequence in range(258)]
    http = Http("m2")
    day_ms = 24 * 60 * 60 * 1000
    with virtual_clock() as (advance, now), sdk() as cluster:
        try:
            deploy(http, "job", [job(name, ["app.created"], requires={label: "closed"})])
            # Use positive virtual time only after recording the held event, then clean
            # up all declarations and restore every service to its normal time.
            deploy(http, "app", [app(first, scale=0)])
            held, = committed_job_runs("m2", name)
            queued = http.ok("GET", f"runs/{held['id']}")
            assert queued["state"] == "pending" and not queued["attempts"]
            event, = event_rows("m2", f"seq={held['event_seq']}")
            time.sleep(4)
            for start in range(0, len(names), 40):
                deploy(http, "app", [app(item, scale=0) for item in names[start:start + 40]])
                staged = committed_job_runs("m2", name)
                depth = sum(not row["done"] for row in staged)
                emit("ordinary queue depth", new_commits=min(start + 40, len(names)),
                     committed=len(staged), pending=depth, terminal=len(staged) - depth,
                     first_event=staged[0]["event_seq"], last_event=staged[-1]["event_seq"])
                assert depth <= 256
            assert len(staged) == 259 and depth == 256
            dropped = details(http, [row["id"] for row in staged[-3:]])
            assert all(run["state"] == "skipped" and "overload" in run["reason"] and not run["attempts"]
                       for run in dropped), dropped
            emit("ordinary queue overloaded", runs=dropped)
            # Only the oldest event is due when the clock first crosses its deadline.
            advance(event["ts"] + day_ms - now() + 150)
            expired = poll(lambda: next((run for run in details(http, [held["id"]])
                                         if run["state"] == "skipped"), None), seconds=10)
            assert "expired" in expired["reason"] and not expired["attempts"]
            emit("held event expired", original=queued, expired=expired, deadline=event["ts"] + day_ms,
                 observed=now())
            # Age off the remainder before declaration removal.
            advance(day_ms + 900_000)
            poll(lambda: all(row["done"] for row in committed_job_runs("m2", name)), seconds=60)
        finally:
            clear(cluster, name)
            delete_apps(http, [first, *names])


def lifecycle_run(cluster, name, state):
    run = cluster.jobs.run(name)
    final = cluster.jobs.runs.wait(run.id, timeout="30s")
    assert final.state == state
    return run.id


def lineage():
    base = prefix()
    source, a, b = [f"{base}-{part}" for part in ("source", "a", "b")]
    http = Http("m2")
    with sdk() as cluster:
        try:
            deploy(http, "job", [job(source)])
            deploy(http, "job", [job(a, ["run.succeeded"])])
            parent = lifecycle_run(cluster, source, "succeeded")
            single = poll(lambda: next((run for run in committed_job_runs("m2", a) if run["done"]), None))
            time.sleep(2)
            assert committed_job_runs("m2", a) == [single]
            assert json.loads(single["ancestry"]) == [a]
            single_events = event_rows("m2", f"json_extract(data,'$.run_id') in ('{parent}','{single['id']}')")
            assert len([item for item in single_events if item["type"] == "run.succeeded"]) == 2
            emit("ordinary self-trigger suppressed", parent=parent, subscriber=single, events=single_events)
            clear(cluster, a)

            deploy(http, "job", [job(a, ["run.succeeded"]), job(b, ["run.started"])])
            cursor = rows("m2", "SELECT MAX(seq) AS seq FROM event")[0]["seq"]
            parent = lifecycle_run(cluster, source, "succeeded")
            # Manual run.started also matches B. Isolate the explicit A-to-B path by
            # checking the committed parent run ID, not only the type.
            def children():
                parents = committed_job_runs("m2", a)
                descendants = committed_job_runs("m2", b)
                events = {event["seq"]: json.loads(event["data"]) for event in event_rows("m2", f"seq>{cursor}")}
                return [(ar, br) for ar in parents for br in descendants
                        if ar["done"] and br["done"] and events.get(br["event_seq"], {}).get("run_id") == ar["id"]
                        and events.get(ar["event_seq"], {}).get("run_id") == parent]

            pair = poll(children, seconds=60)
            assert len(pair) == 1
            ar, br = pair[0]
            assert json.loads(ar["ancestry"]) == [a] and json.loads(br["ancestry"]) == sorted([a, b])
            successes = event_rows("m2", f"type='run.succeeded' AND json_extract(data,'$.run_id')='{br['id']}'")
            time.sleep(2)
            assert len(successes) == 1
            assert not any(run["event_seq"] == successes[0]["seq"] for run in committed_job_runs("m2", a))
            emit("ordinary two-job cycle suppressed", parent=parent, a=ar, b=br, would_revisit=successes[0],
                 a_history=committed_job_runs("m2", a), b_history=committed_job_runs("m2", b))
            clear(cluster, a)
            clear(cluster, b)

            deploy(http, "job", [job(a, ["app.created"]), job(b, ["run.succeeded"])])
            prior_a = {run["id"] for run in committed_job_runs("m2", a)}
            prior_b = {run["id"] for run in committed_job_runs("m2", b)}
            deploy(http, "app", [app(source, scale=0)])
            anew, = poll(lambda: [run for run in committed_job_runs("m2", a)
                                  if run["id"] not in prior_a and run["done"]])
            bnew, = poll(lambda: [run for run in committed_job_runs("m2", b)
                                  if run["id"] not in prior_b and run["done"]])
            assert json.loads(anew["ancestry"]) == [a] and json.loads(bnew["ancestry"]) == sorted([a, b])
            final = details(http, [anew["id"], bnew["id"]])
            assert [run["state"] for run in final] == ["succeeded", "succeeded"]
            emit("ordinary acyclic control", a=anew, b=bnew, runs=final)
        finally:
            for item in (a, b, source):
                clear(cluster, item)
            delete_apps(http, [source])


def health(admission_trace=None):
    http = Http("m2")
    machines = http.ok("GET", "machines")["items"]
    assert len(machines) == 4 and all(machine["state"] == "active" for machine in machines)
    binary = (WORK / "candidate.sha256").read_text().split()[0]
    for machine in ("m1", "m2", "m3", "m4"):
        local(machine, "systemctl", "is-active", "nca")
        for path in (CLOCK, DROP_IN, INTERPOSER, "/usr/local/share/ca-certificates/vrun003-receiver.crt"):
            local(machine, "test", "!", "-e", path)
        actual = local(machine, "sha256sum", "/usr/local/bin/nca").stdout.decode().split()[0]
        assert actual == binary
    with sdk() as cluster:
        remaining = {
            "apps": [obj.id for obj in cluster.apps.list() if obj.id.startswith("vrun3-")],
            "jobs": [obj.id for obj in cluster.jobs.list() if obj.id.startswith("vrun3-")],
            "webhooks": [obj.id for obj in cluster.webhooks.list() if obj.id.startswith("vrun3-")],
            "secrets": [obj.id for obj in cluster.secrets.list() if obj.id.startswith("vrun3-")],
        }
    assert not any(remaining.values()), remaining
    emit("clean fixture", machines=[{"id": machine["id"], "state": machine["state"]} for machine in machines],
         candidate_sha256=binary, remaining=remaining, clock_and_tls_artifacts=0)
    if admission_trace:
        trace = [json.loads(line) for line in admission_trace.read_text().splitlines()]
        completed = [record["run"] for record in trace if record["check"] == "committed and executed"]
        namespace, = {run["job_id"] for run in completed}
        prior = event_rows("m2", f"type='app.created' AND json_extract(data,'$.app_id')='{namespace}-earlier'")
        assert len(prior) == 1 and prior[0]["seq"] < min(run["event_id"] for run in completed)
        actual = committed_job_runs("m2", namespace)
        assert len(actual) == len(completed) == 20
        assert prior[0]["seq"] not in [run["event_seq"] for run in actual]
        run_ids = ",".join(f"'{run['id']}'" for run in actual)
        command = "$.payload.Normal.command"
        entries = rows(
            "m2", f"SELECT idx,term,json_extract(entry,'{command}.run') AS id,"
            f"json_extract(entry,'{command}.attempt') AS attempt FROM log "
            f"WHERE json_extract(entry,'{command}.type')='dispatch_event_job' "
            f"AND json_extract(entry,'{command}.run') IN ({run_ids}) ORDER BY idx", "raft",
        )
        assert {entry["id"] for entry in entries} == {run["id"] for run in actual}
        emit("live committed dispatch audit", pre_registration=prior[0], run_triggers=actual, raft_entries=entries)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cases = {"admission": admission, "retry": retry, "saturation": saturation, "lineage": lineage, "health": health}
    parser.add_argument("case", choices=cases)
    parser.add_argument("--admission-trace", type=Path)
    args = parser.parse_args()
    start_fixture()
    if args.case == "health":
        health(args.admission_trace)
    else:
        cases[args.case]()


if __name__ == "__main__":
    main()
