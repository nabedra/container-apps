"""SDK-08, 11, 13 and 15 against a real cluster: lost answers, key scopes, machine capacity (pending
pods, drain refusals), crons (concurrent runs, exit codes, retries), a watch through a daemon restart."""

from __future__ import annotations

import base64
import http.client
import json
import os
import ssl
import threading
import time
import unittest
from contextlib import contextmanager
from typing import Iterator
from unittest import mock
from urllib.parse import urlsplit

from nabedra_container_apps import (
    App, AuthenticationError, Cluster, ConflictError, Cron, ForbiddenError, PodSpec, Secret, Volume,
)
from nabedra_container_apps import _transport

from .support import API_KEY, ENDPOINT, IMAGE, OTHER_ENDPOINTS, LiveCase, serve_app, serve_spec, wait_until


@contextmanager
def lose_the_next_answer() -> Iterator[list[int]]:
    """The client reads no answer to the next request it sends: the request reaches the daemon, the
    answer is dropped on the client side (the SDK's retry must repeat it with the same key)."""
    original = _transport._read_head
    dropped: list[int] = []

    def lossy(conn, deadline):  # type: ignore[no-untyped-def]
        if not dropped:
            dropped.append(1)
            raise _transport._Protocol("the connection closed before an answer arrived")
        return original(conn, deadline)

    with mock.patch.object(_transport, "_read_head", lossy):
        yield dropped


def raw_request(method: str, path: str, bearer: str, body: dict | None = None) -> tuple[int, dict]:
    """One request with another bearer on the same endpoint, verified with the cluster CA from API_KEY."""
    meta = API_KEY.split(".")[1]
    ca = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"]
    parts = urlsplit(ENDPOINT if "//" in ENDPOINT else f"https://{ENDPOINT}")
    context = ssl.create_default_context(cadata=ca)
    connection = http.client.HTTPSConnection(parts.hostname, parts.port or 7400, context=context, timeout=20)
    try:
        headers = {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}
        connection.request(method, path, json.dumps(body) if body is not None else None, headers)
        response = connection.getresponse()
        text = response.read().decode()
        return response.status, (json.loads(text) if text else {})
    finally:
        connection.close()


class TestLostAnswers(LiveCase):
    def test_sdk_08_a_dropped_answer_commits_one_revision(self) -> None:
        app_id = self.own_app(self.name("s08"))
        before = self.revision()
        with lose_the_next_answer() as dropped:
            deployment = self.cluster.apps.deploy(serve_app(app_id, "lost"))
        self.assertEqual(dropped, [1], "the answer was not dropped: the test did not exercise the retry")
        self.assertEqual(deployment.action, "created", "the retry must return the original result")
        self.assertEqual(self.revision(), before + 1)
        self.assertEqual(len(self.cluster.apps.history(app_id)), 1)

    def test_sdk_08_a_dropped_answer_starts_one_run(self) -> None:
        cron_id = self.own_cron(self.name("s08r"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=PodSpec(IMAGE, command=["sh", "-c", "echo once"], cpu=0.05, memory="32Mi")))
        with lose_the_next_answer() as dropped:
            run = self.cluster.crons.runs.trigger(cron_id)
        self.assertEqual(dropped, [1])
        done = self.cluster.crons.runs.wait(run.id, timeout="3m")
        self.assertEqual(done.state, "succeeded")
        self.assertEqual([r.id for r in self.cluster.crons.runs.list(cron_id=cron_id)], [run.id])

    def test_sdk_08_a_dropped_answer_rotates_a_secret_once(self) -> None:
        name = self.own_secret(self.name("s08k"))
        self.cluster.secrets.set(name, "one")
        with lose_the_next_answer() as dropped:
            info = self.cluster.secrets.rotate(name, "two")
        self.assertEqual(dropped, [1])
        self.assertEqual(info.version, 2)
        self.assertEqual(self.cluster.secrets.get(name).version, 2)


class TestSecurity(LiveCase):
    def test_sdk_11_secret_values_are_never_returned(self) -> None:
        name = self.own_secret(self.name("s11"))
        value = "never-show-" + self.random_suffix() + "-xyz"
        info = self.cluster.secrets.set(name, value)
        app_id = self.name("s11a")
        app = App(app_id, pod_spec=PodSpec(IMAGE, env={"TOKEN": Secret(name), "PLAIN": "visible"}, command=["sleep", "5"],
                                           cpu=0.05, memory="32Mi"))
        deployment = self.cluster.apps.deploy(app)
        self.own_app(app_id)
        seen = [repr(info), str(info), repr(self.cluster.secrets.get(name)), repr(self.cluster.secrets.list()),
                repr(deployment), repr(deployment.changes), repr(self.cluster.apps.get(app_id)),
                json.dumps(self.cluster.apps.get(app_id).to_dict()), repr(self.cluster.apps.history(app_id)),
                repr(self.cluster)]
        for text in seen:
            self.assertNotIn(value, text)
            self.assertNotIn(API_KEY.split(".")[2], text)
        self.assertEqual(self.cluster.apps.get(app_id).pod_spec.env["TOKEN"].name, name)
        rotated = self.cluster.secrets.rotate(name, value + "-2")
        self.assertEqual(rotated.version, info.version + 1)
        self.assertNotIn(value, repr(rotated))

    def test_sdk_11_read_key_cannot_write(self) -> None:
        token = self.cluster.tokens.create(scope="read", expires_in="15m")
        self.addCleanup(self.cluster.tokens.revoke, token.id)
        self.assertNotIn(token.value or "", repr(token))
        with Cluster(ENDPOINT, api_key=token.value or "") as reader:
            self.assertTrue(reader.status().quorum_available)
            reader.apps.list()
            reader.secrets.list()
            for call in (lambda: reader.apps.deploy(serve_app(self.name("s11w"))),
                         lambda: reader.secrets.set(self.name("s11w"), "x"),
                         lambda: reader.tokens.create(scope="read"),
                         lambda: reader.tokens.list(),
                         lambda: reader.machines.invite()):
                with self.assertRaises(ForbiddenError):
                    call()
        self.cluster.tokens.revoke(token.id)
        with Cluster(ENDPOINT, api_key=token.value or "") as revoked:
            with self.assertRaises(AuthenticationError):
                revoked.status()

    def test_sdk_11_a_join_token_cannot_administer_the_cluster(self) -> None:
        for role in ("worker", "controller"):
            token = self.cluster.machines.invite(role=role, expires_in="10m")
            self.addCleanup(self.cluster.tokens.revoke, token.id)
            self.assertTrue(token.value)
            self.assertIn(token.value or "", token.bootstrap or "")
            for method, path, body in (("GET", "/v2/cluster/status", None), ("GET", "/v2/apps", None),
                                       ("POST", "/v2/apps:deploy", {"apps": []}), ("POST", "/v2/machines:invite", {"role": "controller"})):
                status, answer = raw_request(method, path, token.value or "", body)
                self.assertIn(status, (401, 403), f"{role} token on {method} {path}: {answer}")
            self.assertNotIn(token.value or "", repr(token))

    def test_sdk_13_infrastructure_key_cannot_deploy_read_secrets_or_invite_controllers(self) -> None:
        token = self.cluster.tokens.create(scope="infrastructure", expires_in="15m")
        self.addCleanup(self.cluster.tokens.revoke, token.id)
        with Cluster(ENDPOINT, api_key=token.value or "") as infra:
            self.assertTrue(infra.machines.list())
            infra.resources()
            for call in (lambda: infra.apps.deploy(serve_app(self.name("s13x"))),
                         lambda: infra.secrets.list(),
                         lambda: infra.machines.invite(role="controller"),
                         lambda: infra.apps.list()):
                with self.assertRaises(ForbiddenError):
                    call()
            invite = infra.machines.invite(role="worker", expires_in="5m")  # an infrastructure key may invite workers
            self.addCleanup(self.cluster.tokens.revoke, invite.id)
            self.assertNotIn(token.value or "", invite.bootstrap or "")


class TestMachines(LiveCase):
    def test_sdk_13_machines_report_measured_resources(self) -> None:
        machines = self.cluster.machines.list()
        self.assertGreaterEqual(len(machines), 1)
        for machine in machines:
            res = machine.resources
            self.assertGreater(res.capacity.cpu, 0, machine.id)
            self.assertGreater(res.capacity.memory, 0, machine.id)
            self.assertGreater(res.capacity.disk, 0, machine.id)
            self.assertLessEqual(res.allocatable.cpu, res.capacity.cpu)
            self.assertLess(res.allocatable.memory, res.capacity.memory, "a system reservation is subtracted")
            self.assertLessEqual(res.allocatable.disk, res.capacity.disk)
            self.assertIn(machine.architecture, {"amd64", "arm64"})
            self.assertTrue(machine.daemon_version)
        total = self.cluster.resources()
        self.assertAlmostEqual(total.capacity.cpu, sum(m.resources.capacity.cpu for m in machines), places=2)
        self.assertEqual(total.capacity.memory, sum(m.resources.capacity.memory for m in machines))

    def allocation_is_steady(self) -> bool:
        # A pod that is being stopped (the previous test's `sleep` pods ignore SIGTERM and take the
        # whole 30 s grace) still holds its allocation: wait until none is on its way out.
        for machine in self.cluster.machines.list():
            if any(pod.status in ("draining", "stopped") for pod in self.cluster.machines.pods(machine.id)):
                return False
        first = self.cluster.resources().allocated
        time.sleep(5)
        return self.cluster.resources().allocated == first

    def test_sdk_13_allocation_follows_pod_requests(self) -> None:
        app_id = self.name("s13a")
        wait_until(self.allocation_is_steady, 90, "other tests' pods to be gone before the baseline", every=5.0)
        before = self.cluster.resources()
        app = App(app_id, pod_spec=serve_spec("alloc", cpu=0.1, memory="64Mi"), scale=2)
        self.deploy_ready(app)
        after = self.cluster.resources()
        self.assertAlmostEqual(after.allocated.cpu - before.allocated.cpu, 0.2, places=2)
        self.assertEqual(after.allocated.memory - before.allocated.memory, 2 * 64 * 1024 * 1024)
        self.assertAlmostEqual(after.available.cpu, after.allocatable.cpu - after.allocated.cpu, places=2)
        self.cluster.apps.remove(app_id)
        wait_until(lambda: abs(self.cluster.resources().allocated.cpu - before.allocated.cpu) < 0.01, 120, "allocation to be released")

    def test_sdk_13_a_pod_that_fits_nowhere_gives_one_capacity_needed(self) -> None:
        machines = self.cluster.machines.list(status="active")
        free = sorted((m.resources.available.cpu for m in machines), reverse=True)
        cpu = round(free[0] - 0.05, 2)  # fits on the freest machine only until its room is taken
        fitting = sum(1 for value in free if value >= cpu)
        workers = sum(1 for m in self.cluster.machines.list() if m.role == "worker" and m.status != "left")
        app_id = self.name("s13c")
        app = App(app_id, pod_spec=PodSpec(IMAGE, cpu=cpu, memory="64Mi", command=["sleep", "3600"]), scale=fitting + 1)
        events: list = []
        watch = self.cluster.watch(events=["capacity.*"])

        def read() -> None:
            try:
                for event in watch:
                    events.append(event)
            except Exception as error:  # noqa: BLE001
                events.append(error)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        self.addCleanup(watch.close)
        self.cluster.apps.deploy(app)
        self.own_app(app_id)
        wait_until(lambda: [e for e in events if getattr(e, "type", "") == "capacity.needed"], 150,
                   "a capacity.needed event for the pod that fits nowhere")
        time.sleep(20)  # the documented re-emission is every 10 minutes: no second event in an episode
        needed = [e for e in events if getattr(e, "type", "") == "capacity.needed"]
        self.assertEqual(len(needed), 1, [e.data for e in needed])
        data = needed[0].data
        self.assertEqual(data["pending_pods"], 1)
        self.assertEqual(data["joining"], 0)
        self.assertAlmostEqual(data["requested"]["cpu"], cpu, places=2)
        self.assertAlmostEqual(data["largest_pod"]["cpu"], cpu, places=2)
        self.assertEqual(data["machines"], workers)
        self.assertRegex(data["pending_since"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertTrue(data["shortage_id"].startswith("sh-"))
        # The pod that fits nowhere is listed (decision 31): no machine, pending, with its reason.
        pods = self.cluster.apps.pods(app_id)
        pending = [pod for pod in pods if pod.machine_id is None]
        self.assertEqual(len(pending), 1, [(p.id, p.status, p.machine_id) for p in pods])
        self.assertEqual((pending[0].status, pending[0].ready, list(pending[0].addresses)), ("pending", False, []))
        self.assertIn("no machine has room", pending[0].message or "")
        status = self.cluster.apps.status(app_id)
        self.assertEqual(status.pending_pods, 1, status)
        self.assertIn(status.state, ("pending", "rolling_out"), status)  # some pods run, one waits for room
        self.assertEqual(status.desired_pods, fitting + 1)

    def test_sdk_15_drain_is_refused_for_a_machine_with_a_local_persistent_volume(self) -> None:
        app_id = self.name("s15d")
        app = App(app_id, pod_spec=serve_spec("held"), volumes={"/data": Volume("data", type="persistent", size="16Mi", retain=False)})
        self.deploy_ready(app)
        machine_id = self.cluster.apps.pods(app_id)[0].machine_id
        self.assertIsNotNone(machine_id)
        with self.assertRaises(ConflictError) as caught:
            self.cluster.machines.drain(machine_id or "", timeout="30s")
        # decision 46: the refusal names the app and the volume
        self.assertIn(app_id, str(caught.exception))
        self.assertIn("data", str(caught.exception))
        self.assertEqual(self.cluster.machines.get(machine_id or "").status, "active")

    def test_sdk_15_drain_with_no_room_elsewhere_is_refused(self) -> None:
        machines = [m for m in self.cluster.machines.list() if m.status == "active"]
        workers = [m for m in machines if m.role == "worker"]
        if not workers or len(machines) < 3:
            self.skipTest("needs a worker and at least three active machines")
        free = [m.resources.available.cpu for m in machines]
        cpu = round(min(free) - 0.02, 2)
        if cpu <= 0.05 or max(free) >= 2 * cpu:
            self.skipTest("the machines' free CPU is too uneven for one pod per machine")
        app_id = self.name("s15n")
        app = App(app_id, pod_spec=PodSpec(IMAGE, cpu=cpu, memory="32Mi", port=8080, health="/", command=["sh", "-c", serve_spec().command[2]]),
                  scale=len(machines))
        self.deploy_ready(app, timeout="4m")
        victim = next(p.machine_id for p in self.cluster.apps.pods(app_id) if p.machine_id in {w.id for w in workers})
        with self.assertRaises(ConflictError) as caught:
            self.cluster.machines.drain(victim, timeout="30s")
        self.assertIn("evacuation is unsafe", str(caught.exception))
        self.assertEqual(self.cluster.machines.get(victim).status, "active")


class TestCrons(LiveCase):
    def pod(self, command: str) -> PodSpec:
        return PodSpec(IMAGE, command=["sh", "-c", command], cpu=0.05, memory="32Mi")

    def test_sdk_15_manual_run_logs_and_history(self) -> None:
        cron_id = self.own_cron(self.name("s15a"))
        deployment = self.cluster.crons.deploy(Cron(cron_id, pod_spec=self.pod("echo hello-run; echo err-run >&2"), labels={"suite": "live"}))
        self.assertEqual((deployment.kind, deployment.action), ("cron", "created"))
        run = self.cluster.crons.runs.trigger(cron_id)
        done = self.cluster.crons.runs.wait(run.id, timeout="3m")
        self.assertEqual((done.state, done.exit_code, done.cron_id), ("succeeded", 0, cron_id))
        with self.cluster.crons.runs.logs(run.id) as logs:
            messages = [line.message for line in logs]
        self.assertIn("hello-run", messages)
        self.assertEqual([r.id for r in self.cluster.crons.runs.list(cron_id=cron_id)], [run.id])
        self.assertEqual(self.cluster.crons.runs.get(run.id).state, "succeeded")
        self.assertEqual(dict(self.cluster.crons.get(cron_id).labels), {"suite": "live"})

    def test_sdk_15_failed_run_is_retried_then_reported(self) -> None:
        cron_id = self.own_cron(self.name("s15f"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=self.pod("echo failing; exit 3"), retries=1))
        run = self.cluster.crons.runs.trigger(cron_id)
        done = self.cluster.crons.runs.wait(run.id, timeout="5m")
        self.assertEqual(done.state, "failed")
        self.assertEqual(done.exit_code, 3)
        self.assertEqual(done.attempt, 2)

    def test_sdk_15_triggers_during_a_run_start_runs_of_their_own(self) -> None:
        """Decision 25 (v2.md 11.10): no concurrency limit; a trigger while a run is active is not a conflict."""
        cron_id = self.own_cron(self.name("s15k"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=self.pod("echo started; sleep 30; echo finished")))
        first = self.cluster.crons.runs.trigger(cron_id)
        wait_until(lambda: self.cluster.crons.runs.get(first.id).state == "running", 120, "the first run to start")
        second = self.cluster.crons.runs.trigger(cron_id)
        self.assertNotEqual(first.id, second.id)
        wait_until(lambda: self.cluster.crons.runs.get(second.id).state == "running", 120, "the second run to start")
        self.assertEqual(self.cluster.crons.runs.get(first.id).state, "running", "the first run goes on")
        self.assertEqual({r.id for r in self.cluster.crons.runs.list(cron_id=cron_id, state="running")}, {first.id, second.id})
        for run in (first, second):
            done = self.cluster.crons.runs.wait(run.id, timeout="3m")
            self.assertEqual((done.state, done.exit_code, done.attempt), ("succeeded", 0, 1))

    def test_sdk_15_active_run_blocks_remove_and_cancel_ends_it(self) -> None:
        cron_id = self.own_cron(self.name("s15c"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=self.pod("trap 'exit 0' TERM; sleep 600 & wait")))
        run = self.cluster.crons.runs.trigger(cron_id)
        wait_until(lambda: self.cluster.crons.runs.get(run.id).state == "running", 120, "the run to start")
        with self.assertRaises(ConflictError):
            self.cluster.crons.remove(cron_id)
        self.cluster.crons.runs.cancel(run.id)
        self.assertEqual(self.cluster.crons.runs.wait(run.id, timeout="2m").state, "cancelled")
        self.cluster.crons.remove(cron_id)
        self.assertNotIn(cron_id, [c.cron_id for c in self.cluster.crons.list()])

    def test_sdk_15_pause_stops_the_schedule_not_manual_runs_and_the_schedule_runs(self) -> None:
        cron_id = self.own_cron(self.name("s15s"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=self.pod("echo tick"), schedule="1m"))
        self.cluster.crons.pause(cron_id)
        manual = self.cluster.crons.runs.trigger(cron_id)  # allowed while paused
        self.assertEqual(self.cluster.crons.runs.wait(manual.id, timeout="3m").state, "succeeded")
        self.cluster.crons.resume(cron_id)
        scheduled = wait_until(lambda: [r for r in self.cluster.crons.runs.list(cron_id=cron_id) if r.id != manual.id],
                               170, "a scheduled run after resume")
        self.assertEqual(self.cluster.crons.runs.wait(scheduled[0].id, timeout="3m").state, "succeeded")


class TestWatch(LiveCase):
    """A watch keeps its place through a restart of the daemon it is connected to (PYFT-009, decision 41).

    run.sh mounts a directory at ``$NCA_LIVE_SIGNALS`` and restarts the daemon of ``NCA_ENDPOINT``
    when this test creates ``restart-endpoint`` there; it creates ``restarted-endpoint`` when the
    daemon is back."""

    def test_sdk_15_a_watch_survives_a_daemon_restart(self) -> None:
        signals = os.environ.get("NCA_LIVE_SIGNALS", "")
        if not signals or not OTHER_ENDPOINTS:
            self.skipTest("NCA_LIVE_SIGNALS and NCA_OTHER_ENDPOINTS are not set")
        apps = [self.own_app(self.name(f"s15w{letter}")) for letter in "abc"]
        seen: list = []
        failures: list = []
        watch = self.cluster.watch(events=["app.created"])

        def read() -> None:
            try:
                for event in watch:
                    seen.append(event)
            except Exception as error:  # noqa: BLE001
                failures.append(error)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        self.addCleanup(watch.close)
        time.sleep(2)
        self.cluster.apps.deploy(serve_app(apps[0], "w"))
        wait_until(lambda: any(e.app_id == apps[0] for e in seen), 60, "app.created before the restart")
        done = os.path.join(signals, "restarted-endpoint")
        if os.path.exists(done):
            os.remove(done)
        open(os.path.join(signals, "restart-endpoint"), "w").close()
        with Cluster(OTHER_ENDPOINTS[0], api_key=API_KEY, timeout="30s") as other:  # a write while it restarts
            other.apps.deploy(serve_app(apps[1], "w"))
        wait_until(lambda: os.path.exists(done), 120, "the host to restart the daemon")
        self.cluster.apps.deploy(serve_app(apps[2], "w"))  # through the restarted daemon
        wait_until(lambda: {e.app_id for e in seen} >= set(apps), 120, "the watch to deliver the three app.created events")
        self.assertEqual(failures, [], "the watch must not raise through the restart")
        ids = [e.id for e in seen if e.app_id in apps]
        self.assertEqual(ids, sorted(set(ids)), "strictly increasing ids, no duplicates")
        self.assertEqual(len(ids), 3)


if __name__ == "__main__":
    unittest.main()
