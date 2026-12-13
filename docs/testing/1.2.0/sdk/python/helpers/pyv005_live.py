#!/usr/bin/env python3
"""Verify deployment receipts and public errors with the installed SDK."""

import argparse
import http.client
import json
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from unittest.mock import patch
from uuid import uuid4

from nabedra_container_apps import App, Job, Price, PriceSheet, Route, Secret, Webhook
from nabedra_container_apps import errors
from nabedra_container_apps._transport import _AttemptFailed

from pyv_live import IMAGE, SUBNET, emit, installed, machine, ok, poll, raw, sdk


PENDING = "sleep 600"
DELAYED = "sleep 30; exec httpd -f -p 8080"
HEALTHY = "mkdir -p /www; echo original > /www/index.html; exec httpd -f -p 8080 -h /www"
BAD = "exit 17"


def app(name, command=PENDING, **settings):
    fields = dict(port=None, reserved_cpu=.08, reserved_memory="32Mi", stop_timeout="1s")
    fields.update(settings)
    return App(name, image=IMAGE, command=["sh", "-ec", command], **fields)


def deployment_error(deployment, state, names, timeout="90s"):
    started = time.monotonic()
    try:
        deployment.wait_ready(timeout=timeout)
    except errors.DeploymentError as error:
        assert type(error) is errors.DeploymentError
        assert error.state == state and error.deployment_id == deployment.id, repr(error)
        assert {item.id for item in error.targets} == set(names), error.targets
        elapsed = time.monotonic() - started
        emit("deployment error", state=state, id=deployment.id, seconds=elapsed,
             apps=[asdict(item) for item in error.targets])
        return error, elapsed
    raise AssertionError(f"{deployment.id} did not raise DeploymentError({state})")


def captured_attempts(cluster, observe):
    attempt = cluster._transport._attempt

    def record(method, target, payload, idempotency_key, if_match, deadline, stream, *extra):
        answer = attempt(method, target, payload, idempotency_key, if_match, deadline, stream, *extra)
        observe(method, target, idempotency_key, answer)
        return answer

    return patch.object(cluster._transport, "_attempt", record)


def revisions(cluster, prefix):
    def changed(*resources):
        captured = []
        before = cluster.status().revision

        def capture(method, path, key, answer):
            if method == "POST" and path == "/v3/deploy":
                assert key
                captured.append((answer.status, answer.headers.get("x-request-id"), json.loads(answer.body)))

        with captured_attempts(cluster, capture):
            receipt = cluster.deploy(*resources)
        assert len(captured) == 1, captured
        status, request_id, wire = captured[0]
        assert status == 200 and receipt.revision == before + 1 == cluster.status().revision
        assert (receipt.id, receipt.revision, [asdict(item) for item in receipt.changes]) == (
            wire["id"], wire["revision"], wire["changes"],
        )
        emit("changed deploy commit", id=receipt.id, revision=receipt.revision, status=status,
             request_id=request_id, posts=len(captured), changed=[item.resource_id for item in receipt.changes])

    names = [f"{prefix}-batch-{index}" for index in range(3)]
    try:
        changed(*(app(name, scale=0) for name in names))
        for index in range(20):
            changed(app(names[0], f"sleep {601 + index}", scale=0))
    finally:
        for name in names:
            cluster.apps.remove(name)


def route(domain):
    conn = http.client.HTTPConnection(f"{SUBNET}.12", 80, timeout=1)
    try:
        conn.request("GET", "/", headers={"Host": domain})
        answer = conn.getresponse()
        return answer.status, answer.read().decode()
    finally:
        conn.close()


def progress(cluster, prefix, only=None):
    service = f"{prefix}-service"
    bad = f"{prefix}-bad"
    good = f"{prefix}-good"
    timed = f"{prefix}-timed"
    superseded = f"{prefix}-sup"
    stopped = f"{prefix}-stop"
    domain = f"{service}.test"
    settings = dict(port=8080, health="/", scale=3, routes=[Route(domain, https=False)])
    failures = []

    def run(label, action):
        try:
            action()
        except Exception as error:
            emit("case failed", case=label, error=type(error).__name__, detail=str(error))
            traceback.print_exc()
            failures.append(label)

    def failed_successor():
        old = cluster.deploy(app(service, HEALTHY, **settings))
        ready = old.wait_ready(timeout="80s")
        pod_ids = {pod.id for pod in cluster.apps.pods(service) if pod.ready}
        assert len(pod_ids) == ready.apps[0].ready_pods == 3
        poll(lambda: route(domain) == (200, "original\n"), 15)
        replacement = cluster.deploy(app(service, BAD, **settings))
        failed, _ = deployment_error(replacement, "failed", [service], timeout="11m")
        assert failed.targets[0].generation > ready.apps[0].generation
        still_running = {pod.id for pod in cluster.apps.pods(service) if pod.ready}
        assert pod_ids <= still_running, still_running
        assert route(domain) == (200, "original\n")
        emit("failed successor kept previous three replicas serving", id=replacement.id,
             old_generation=ready.apps[0].generation, pods=sorted(pod_ids))

    def time_out():
        started = time.monotonic()
        declaration = app(timed, DELAYED, port=8080)
        receipt = cluster.deploy(declaration)
        elapsed = time.monotonic() - started
        assert elapsed < 5, elapsed
        before = cluster.apps.status(timed)
        repeat = cluster.deploy(declaration)
        assert repeat.action == "unchanged" and repeat.revision == receipt.revision
        repeated = repeat.status()
        assert repeated.state in ("pending", "rolling_out"), repeated
        assert repeated.apps[0].generation == before.generation
        _, waited = deployment_error(receipt, "timeout", [timed], timeout="1s")
        assert 1 <= waited <= 3, waited
        after = cluster.apps.status(timed)
        assert not after.stopped and after.generation == before.generation
        ready = receipt.wait_ready(timeout="80s")
        assert ready.id == receipt.id and ready.apps[0].generation == before.generation
        repeat_ready = repeat.wait_ready(timeout="1s")
        assert repeat_ready.apps[0].generation == before.generation
        emit("delayed commit and unchanged generation ready after caller timeout", id=receipt.id,
             commit_seconds=elapsed, no_op=repeat.id, state=asdict(ready))

    def never_ready_commit():
        name = f"{prefix}-never-ready"
        started = time.monotonic()
        try:
            receipt = cluster.deploy(app(name, requires={"pyv005-unavailable": name}))
            elapsed = time.monotonic() - started
            current = receipt.status()
            assert elapsed < 5 and current.state == "pending" and current.apps[0].running_pods == 0
            emit("never-ready app commit", id=receipt.id, commit_seconds=elapsed, status=asdict(current))
        finally:
            cluster.apps.remove(name)

    def supersede():
        first = cluster.deploy(app(superseded, DELAYED, port=8080))
        original = first.status()
        assert original.state in ("pending", "rolling_out"), original
        second = cluster.deploy(app(superseded, HEALTHY, port=8080))
        new = second.wait_ready(timeout="80s")
        error, _ = deployment_error(first, "superseded", [superseded], timeout="5s")
        assert error.targets[0].generation == original.apps[0].generation < new.apps[0].generation
        original_request = first._transport.request
        route_path = f"/v3/deployments/{first.id}"
        old_wire = original_request("GET", route_path)

        def wrong_generation(method, path, *args, **kwargs):
            if method == "GET" and path == route_path:
                current = original_request("GET", f"/v3/apps/{superseded}/status", *args, **kwargs)
                return {**old_wire, "state": current["state"], "apps": [current], "message": None}
            return original_request(method, path, *args, **kwargs)

        with patch.object(first._transport, "request", wrong_generation):
            wrong = first.wait_ready(timeout="1s")
            assert wrong.state == "ready" and wrong.apps[0].generation == new.apps[0].generation
            try:
                deployment_error(first, "superseded", [superseded], timeout="1s")
            except AssertionError as rejected:
                assert "did not raise" in str(rejected)
            else:
                raise AssertionError("current-app polling escaped the deployment oracle")
        emit("current app status polling control failed deployment oracle", old=first.id, new=second.id,
             control_state=wrong.state, old_status=asdict(original), successor=asdict(new))

    def stop():
        first = cluster.deploy(app(stopped, DELAYED, port=8080))
        before = first.status()
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(deployment_error, first, "stopped", [stopped], "40s")
            time.sleep(1.25)
            assert not waiting.done(), waiting
            with sdk("m4") as operator:
                operator.apps.stop(stopped)
            error, _ = waiting.result(timeout=20)
        assert error.targets[0].generation == before.apps[0].generation
        cluster.apps.start(stopped)
        poll(lambda: cluster.apps.status(stopped).ready_pods == 1, 80)
        deployment_error(first, "stopped", [stopped], timeout="5s")

    def mix():
        started = time.monotonic()
        mixed = cluster.deploy(app(bad, BAD), app(good))
        elapsed = time.monotonic() - started
        assert elapsed < 5, elapsed
        error, _ = deployment_error(mixed, "failed", [bad, good], timeout="11m")
        assert {item.id for item in error.targets if item.state == "failed"} == {bad}
        only_good = cluster.deploy(app(good, "sleep 650"))
        assert only_good.wait_ready(timeout="80s").state == "ready"
        assert cluster.apps.status(bad).state == "failed"
        emit("mixed batch localizes the failed app", id=mixed.id, failed=bad, good=good,
             result=only_good.id, commit_seconds=elapsed)

    try:
        for label, action in [("failed successor", failed_successor), ("never-ready commit", never_ready_commit),
                              ("caller timeout", time_out),
                              ("superseded", supersede), ("explicit stop", stop), ("mixed batch", mix)]:
            if only is None or label == only:
                run(label, action)
    finally:
        for name in [service, bad, good, timed, superseded, stopped]:
            cluster.apps.remove(name)
    assert not failures, failures


def job(cluster, prefix):
    name = f"{prefix}-job"
    hook = f"{prefix}-hook"
    job = Job(name, image=IMAGE, command=["sh", "-ec", "sleep 8; echo completed"],
              reserved_cpu=.08, reserved_memory="32Mi")
    cluster.secrets.set(hook, "testing-synthetic-signing-key")
    try:
        receipt = cluster.deploy(job, Webhook(hook, url=f"https://{SUBNET}.30:8443/events",
                                             events=["app.ready"], secret=Secret(hook)),
                                 PriceSheet(rules=[Price(cpu_core_hour="0.012")]))
        assert receipt.status().state == "ready" and receipt.wait_ready(timeout="1s").state == "ready"
        assert cluster.jobs.runs.list(name) == []
        emit("job, webhook and sheet ready at commit", id=receipt.id, revision=receipt.revision,
             changes=[item.kind for item in receipt.changes], runs=0)
        keys = []

        def discard_first_answer(method, path, key, answer):
            if method == "POST" and path == f"/v3/jobs/{name}/runs":
                keys.append(key)
                assert 200 <= answer.status < 300
                if len(keys) == 1:
                    raise _AttemptFailed("fixture discarded first successful answer", sent=True)

        with captured_attempts(cluster, discard_first_answer):
            run = cluster.jobs.run(name)
        assert len(keys) == 2 and keys[0] and keys[0] == keys[1]
        started = time.monotonic()
        try:
            cluster.jobs.runs.wait(run.id, timeout="1s")
        except errors.WaitTimeoutError as error:
            assert type(error) is errors.WaitTimeoutError
            assert isinstance(error, errors.ContainerAppsError) and isinstance(error, TimeoutError)
        else:
            raise AssertionError("running job did not exceed the short caller wait")
        elapsed = time.monotonic() - started
        assert 1 <= elapsed <= 3
        done = cluster.jobs.runs.wait(run.id, timeout="50s")
        assert done.state == "succeeded" and done.exit_code == 0
        assert [item.id for item in cluster.jobs.runs.list(name)] == [run.id]
        emit("manual run after discarded answer and caller timeout", run=run.id, attempts=len(keys),
             one_idempotency_key=True, wait_seconds=elapsed, outcome=done.state)
    finally:
        cluster.jobs.remove(name)
        cluster.webhooks.remove(hook)
        cluster.prices.remove()
        cluster.secrets.remove(hook)


def server_errors(cluster, prefix):
    name = f"{prefix}-err"
    missing = f"{prefix}-missing"
    read = cluster.tokens.create(scope="read")

    def compare(session, expected, method, path, call, *, body=None, token=None):
        answers = []

        def capture(actual_method, actual_path, key, answer):
            if actual_method == method and actual_path == f"/v3/{path}":
                answers.append((answer.status, answer.headers.get("x-request-id"), json.loads(answer.body)))

        with captured_attempts(session, capture):
            try:
                call()
            except errors.ContainerAppsError as error:
                assert type(error) is expected, (type(error).__name__, expected.__name__)
                received_status, received_id, received_body = answers[-1]
                wire = received_body["error"]
                raw_status, raw_request, raw_answer = raw(method, path, body, token=token, timeout=25)
                assert error.status == received_status == raw_status
                assert error.code == wire["code"] == raw_answer["error"]["code"]
                assert error.message == wire["message"]
                assert error.request_id == wire.get("request_id", received_id) == received_id
                emit("definitive server error", error=type(error).__name__, code=error.code,
                     message=error.message, status=error.status, request_id=error.request_id,
                     response_header=received_id, raw_request=raw_request, received_attempts=len(answers))
                return
        raise AssertionError(f"server error for {method} {path} was not raised")

    try:
        cluster.deploy(app(name, scale=0))
        with sdk(token=read.value) as limited:
            compare(limited, errors.ForbiddenError, "POST", f"apps/{name}:set-max-runtime",
                    lambda: limited.apps.set_max_runtime(name, "1s"),
                    body={"max_runtime": 1000}, token=read.value)
            cluster.tokens.revoke(read.id)
            compare(limited, errors.AuthenticationError, "GET", "cluster/status",
                    limited.status, token=read.value)
        compare(cluster, errors.NotFoundError, "GET", f"apps/{missing}",
                lambda: cluster.apps.get(missing))
        reviewed = cluster.deploy(app(name, "sleep 630", scale=0), dry_run=True)
        cluster.deploy(app(name, "sleep 631", scale=0))
        compare(cluster, errors.ConflictError, "POST", "deploy", lambda: cluster.deploy(reviewed),
                body=reviewed._commit())
        invalid = app(name, scale=0, connects_to=[missing])
        compare(cluster, errors.ValidationError, "POST", "deploy", lambda: cluster.deploy(invalid),
                body={"resources": [{"kind": "app", "spec": invalid.to_dict()}]})

        assert cluster.status().quorum_available
        stopped = ["m1", "m4"]
        try:
            for node in stopped:
                machine(node, "systemctl", "stop", "nca")
            with sdk(timeout="20s") as isolated:
                compare(isolated, errors.UnavailableError, "POST", f"apps/{name}:start",
                        lambda: isolated.apps.start(name), body={})
        finally:
            for node in stopped:
                machine(node, "systemctl", "start", "nca")
            poll(lambda: ok("GET", "cluster/status")["quorum_available"], 35)
    finally:
        cluster.tokens.revoke(read.id)
        cluster.apps.remove(name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case", choices=["all", "revisions", "progress", "superseded", "job", "server_errors"],
                        default="all")
    selected = parser.parse_args().case
    installed()
    name = f"pyv5-{uuid4().hex[:8]}"
    failures = []
    with sdk() as cluster:
        state = cluster.status()
        assert state.quorum_available and len(state.voter_ids) == 3
        emit("cluster", status=asdict(state))
        for run in (revisions, progress, job, server_errors):
            if selected == "superseded":
                progress(cluster, name, only=selected)
                break
            if selected not in ("all", run.__name__):
                continue
            try:
                run(cluster, name)
            except Exception:
                failures.append(run.__name__)
                traceback.print_exc()
    emit("result", failures=failures)
    return bool(failures)


if __name__ == "__main__":
    raise SystemExit(main())
