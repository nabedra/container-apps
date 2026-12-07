"""Run SDK recovery checks on the owned disposable three-voter fleet."""

from concurrent.futures import ThreadPoolExecutor
import http.client
import json
import os
from pathlib import Path
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

import nabedra_container_apps as nca

sys.path.insert(0, str(Path(sys.argv[1]) / "tests"))
from review_wire import Reply, certificates, emit, endpoint, error
from test_review_protocol import bootstrap


ENDPOINTS = os.environ["NCA_ENDPOINTS"].split(",")
TOKEN = os.environ["NCA_TOKEN"]
CA = os.environ["NCA_CA"]
PREFIX = os.environ["NCA_REVIEW_PREFIX"]


def cluster():
    return nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(TOKEN, ca=CA), timeout=12)


def machine(number, *args, check=True):
    return subprocess.run(
        ["docker", "exec", f"{PREFIX}-m{number}", *args],
        check=check, capture_output=True, timeout=15, text=True,
    )


def change(numbers, action):
    with ThreadPoolExecutor(max_workers=3) as pool:
        for fut in [pool.submit(machine, number, "systemctl", action, "nca") for number in numbers]:
            fut.result()


def control_status(number):
    result = machine(number, "nca", "--json", "cluster", "status", check=False)
    if result.returncode:
        return None
    return json.loads(result.stdout)


def wait_leader(number, deadline_seconds=22, *, exclude=None):
    started = time.monotonic()
    while time.monotonic() - started < deadline_seconds:
        state = control_status(number)
        if state is not None and state["leader"] and state["leader"] != exclude and len(state["voters"]) == 3:
            return state
        time.sleep(0.2)
    raise RuntimeError("operator status never observed an elected leader")


def wait_for_boot():
    addr = urlsplit(ENDPOINTS[1])
    tls = ssl.create_default_context(cafile=CA)

    def forward(request):
        wire = http.client.HTTPSConnection(addr.hostname, addr.port, timeout=2, context=tls)
        try:
            wire.request("GET", request.path, headers={"Authorization": f"Bearer {TOKEN}"})
            response = wire.getresponse()
            return Reply(response.status, response.read(), close=True)
        except OSError:
            return error(503, "unavailable")
        finally:
            wire.close()

    baseline = control_status(1)
    if not baseline or len(baseline["voters"]) != 3:
        raise RuntimeError("needs three voters before timing")
    expected = baseline["id"]

    def wait_result(url, credentials):
        with nca.Cluster.wait_for(url, credentials, timeout="5m") as result:
            return time.monotonic(), result.status().id

    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        creds = nca.Credentials.from_token(TOKEN, ca=str(cert[0]))
        with endpoint(cert, forward) as (address, requests):
            for attempt in range(5):
                change((1, 2, 3), "stop")
                try:
                    with ThreadPoolExecutor(max_workers=1) as pool:
                        first = len(requests)
                        started = time.monotonic()
                        waiter = pool.submit(wait_result, f"https://{address}", creds)
                        time.sleep(max(0, started + 60 - time.monotonic()))
                        attempts = len({request.peer_port for request in requests[first:]})
                        boot = time.monotonic()
                        change((2, 3), "start")
                        assert attempts >= 5
                        wait_leader(2)
                        first_cli = time.monotonic()
                        returned, cluster_id = waiter.result(timeout=30)
                        assert cluster_id == expected
                        delta = returned - first_cli
                        emit("PYCOR-002", attempt=attempt, tcp_attempts_before_start=attempts,
                             daemon_start_after_s=boot-started, first_cli_status_after_s=first_cli-started,
                             wait_for_return_after_s=returned-started, return_vs_cli_s=delta)
                        assert delta < 10, delta
                finally:
                    change((1, 2, 3), "start")
                    wait_leader(1)

            change((1, 2, 3), "stop")
            try:
                started = time.monotonic()
                try:
                    nca.Cluster.wait_for(f"https://{address}", creds, timeout="20s")
                except nca.ContainerAppsError as err:
                    assert type(err) is nca.ContainerAppsError
                    elapsed = time.monotonic() - started
                    assert 20 <= elapsed < 21, elapsed
                    emit("PYCOR-002", all_unreachable_timeout_s=elapsed, exact_exception=type(err).__name__)
                else:
                    raise AssertionError("wait_for unexpectedly connected to stopped daemons")
            finally:
                change((1, 2, 3), "start")
                wait_leader(1)


def exception_outcomes():
    with cluster() as conn:
        leader = conn.status().leader
        numbers = {machine_id: index + 1 for index, machine_id in enumerate(conn.status().voters)}
        number = numbers[leader]
        other = next(node for node in range(1, 4) if node != number)
        active = next(node for node in range(1, 4) if node not in (number, other))
        try:
            change((number, other), "stop")
            time.sleep(6)
            started = time.monotonic()
            try:
                conn.apply(nca.Blueprint())
            except nca.ContainerAppsError as err:
                first = type(err).__name__
                emit("PYFT-011", phase="two_voters_stopped", response=first,
                     elapsed_s=time.monotonic() - started, visible_socket=active)
            else:
                first = "success"
            change((active,), "stop")
            started = time.monotonic()
            try:
                conn.apply(nca.Blueprint())
            except nca.ContainerAppsError as err:
                second = type(err).__name__
                emit("PYFT-011", phase="all_voters_stopped", response=second, elapsed_s=time.monotonic() - started)
            else:
                second = "success"
            assert (first, second) == ("UnavailableError", "TransportError"), (first, second)
        finally:
            change((1, 2, 3), "start")
            wait_leader(1)


def wait_rejected_token():
    addr = urlsplit(ENDPOINTS[0])
    tls = ssl.create_default_context(cafile=CA)

    def forward(request):
        wire = http.client.HTTPSConnection(addr.hostname, addr.port, timeout=3, context=tls)
        try:
            wire.request("GET", request.path, headers={"Authorization": request.headers["Authorization"]})
            response = wire.getresponse()
            return Reply(response.status, response.read(), close=True)
        finally:
            wire.close()

    with cluster() as conn:
        revoked = conn.tokens.create("read")
        conn.tokens.revoke(revoked.id)
        with tempfile.TemporaryDirectory() as work:
            cert = certificates(work)
            with endpoint(cert, forward) as (address, requests):
                creds = nca.Credentials.from_token(revoked.token, ca=str(cert[0]))
                started = time.monotonic()
                try:
                    with nca.Cluster.wait_for(f"https://{address}", creds, timeout="20s"):
                        raise AssertionError("revoked token opened a cluster")
                except nca.AuthenticationError as caught:
                    assert type(caught) is nca.AuthenticationError
                assert len(requests) == 1, len(requests)
                emit("PYCOR-002", revoked_token_attempts=len(requests),
                     exact_exception="AuthenticationError", elapsed_s=time.monotonic()-started)


def slow_status_poll_control():
    ready = threading.Event()
    contacted = threading.Event()

    def script(request):
        if ready.is_set():
            return bootstrap(request)
        contacted.set()
        return error(503, "unavailable")

    with tempfile.TemporaryDirectory() as work:
        cert = certificates(work)
        creds = nca.Credentials.from_token("poll-delay-control", ca=str(cert[0]))
        with endpoint(cert, script) as (address, requests), ThreadPoolExecutor(max_workers=1) as pool:
            resumed = pool.submit(nca.Cluster.wait_for, f"https://{address}", creds, "45s")
            assert contacted.wait(3)
            time.sleep(1)
            started = time.monotonic()
            ready.set()
            with resumed.result(timeout=40):
                lag = time.monotonic() - started
                emit("PYCOR-002", available_to_return_s=lag, requests=len(requests),
                     ten_second_bound_s=10, altered_build=True)
                assert lag > 10, lag


def job_creates_under_failover():
    tag = "failover-review-" + uuid.uuid4().hex[:6]
    with cluster() as conn:
        app = conn.apps.create(nca.App(tag))
        observed = []
        kills = []
        began = time.monotonic()
        leader_route = f"/v1/apps/{tag}/jobs"

        def lose_answer(spec, leader_number, leader_id):
            address = urlsplit(ENDPOINTS[leader_number - 1])
            tls = ssl.create_default_context(cafile=CA)
            response_ready = threading.Event()
            cut_connection = threading.Event()
            witness = {}

            def forward(request):
                wire = http.client.HTTPSConnection(address.hostname, address.port, timeout=12, context=tls)
                try:
                    forwarded = {name: request.headers[name] for name in ("Content-Type", "Idempotency-Key")
                                 if name in request.headers}
                    wire.request(request.method, request.path, request.body or None,
                                 {**forwarded, "Authorization": f"Bearer {TOKEN}"})
                    response = wire.getresponse()
                    body = response.read()
                    if request.method == "POST" and request.path == leader_route:
                        if 200 <= response.status < 300:
                            witness["committed_run_id"] = json.loads(body)["id"]
                            witness["leader_response_s"] = time.monotonic() - began
                            response_ready.set()
                            if cut_connection.wait(20):
                                return None
                    return Reply(response.status, body, close=True)
                finally:
                    wire.close()

            with tempfile.TemporaryDirectory() as work:
                cert = certificates(work)
                with endpoint(cert, forward) as (proxy, requests):
                    # The other endpoints remain real peers. Only the first
                    # response of the selected job is held and then dropped.
                    alternatives = [endpoint for index, endpoint in enumerate(ENDPOINTS, start=1)
                                    if index != leader_number]
                    trusted = Path(CA).read_text(encoding="ascii") + "\n" + cert[0].read_text(encoding="ascii")
                    creds = nca.Credentials.from_token(TOKEN, ca=trusted)
                    with nca.Cluster.connect([f"https://{proxy}", *alternatives], creds, timeout=12) as client:
                        with ThreadPoolExecutor(max_workers=1) as pool:
                            future = pool.submit(client.apps.get(tag).jobs.create, spec)
                            try:
                                assert response_ready.wait(15), "leader did not return the held response"
                                assert not future.done(), "SDK completed before the response was dropped"
                                machine(leader_number, "systemctl", "kill", "--signal=KILL", "nca")
                                witness["signal_acknowledged_s"] = time.monotonic() - began
                                change((leader_number,), "stop")
                                peer = next(index for index in range(1, 4) if index != leader_number)
                                elected = wait_leader(peer, deadline_seconds=8, exclude=leader_id)
                                witness["new_leader_before_retry"] = elected["leader"]
                                assert not future.done(), "SDK reached a timeout before the directed cut"
                                cut_connection.set()
                                run = future.result(timeout=30)
                                witness["client_returned_s"] = time.monotonic() - began
                                assert run.id == witness["committed_run_id"]
                                (sent,) = [row for row in requests if row.method == "POST" and row.path == leader_route]
                                assert sent.headers.get("Idempotency-Key")
                                witness["held_requests"] = 1
                                return run, witness
                            finally:
                                cut_connection.set()
                                change((leader_number,), "start")

        try:
            for index in range(50):
                kwargs = {"command": ["sh", "-ec", 'printf "%s\\n" "$FIXTURE_MARKER"'],
                          "env": {"FIXTURE_MARKER": str(index)}}
                spec = nca.Job(f"job-{index:02}", "busybox:stable", **kwargs)
                if index in (12, 35):
                    voters = conn.status()
                    target = voters.voters.index(voters.leader) + 1
                    run, witness = lose_answer(spec, target, voters.leader)
                    winner = wait_leader(1)
                    kills.append({"job": spec.name, "target": target,
                                  "next_leader": winner["leader"], **witness})
                else:
                    run = app.jobs.create(spec)
                observed.append({"submitted": spec.name, "run": run.id})
            rows = list(app.jobs.list())
            identifiers = [run.id for run in rows]
            assert len(identifiers) == len(set(identifiers)) == 50
            marks = []
            for run in rows:
                assert run.wait("45s").state == "succeeded", (run.id, run.state)
                (mark,) = list(run.logs())
                marks.append(int(mark))
            duplicates = len(marks) - len(set(marks))
            emit("PYFT-003", live_creates=50, kills=kills, retained_runs=len(identifiers),
                 duplicate_job_markers=duplicates, markers=sorted(marks), outcomes=observed,
                 elapsed_s=time.monotonic()-began)
            assert sorted(marks) == list(range(50))
            assert set(identifiers) == {item["run"] for item in observed}
        finally:
            conn.apps.delete(tag)


if __name__ == "__main__":
    cases = {"wait-for": wait_for_boot, "failure-classes": exception_outcomes,
             "job-failover": job_creates_under_failover, "revoked-token": wait_rejected_token,
             "slow-poll-control": slow_status_poll_control}
    cases[sys.argv[2]]()

