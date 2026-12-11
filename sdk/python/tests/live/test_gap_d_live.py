"""Live checks, part 2: faults, lost answers, keys and redirects (PYFT-012, PYFT-013, PYSEC-003, PYSEC-009,
PYSEC-010, PYCOR-001, PYCOR-032, PYEDGE-005, PYEDGE-009, PYEDGE-001). Same rules as ``test_gap_c_live.py``:
named after the record, skipped without a cluster or the harness piece, counts of the record with
``NCA_FULL=1`` and smaller otherwise."""

from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import threading
import time
import unittest
from typing import Any, Callable
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster, ContainerAppsError, Cron, PodSpec, Secret, _transport

from . import harness
from .harness import ProxyCase, count
from .support import API_KEY, ENDPOINT, IMAGE, OTHER_ENDPOINTS, LiveCase, serve_app, serve_spec, wait_until


def pod(command: str, **kw: Any) -> PodSpec:
    return PodSpec(IMAGE, command=["sh", "-c", command], cpu=0.05, memory="32Mi", **kw)


# ---- PYFT-012 -------------------------------------------------------------------------------------------------------------------

class TestCloseDuringConvergence012(LiveCase):
    """A 3-pod app with a 20 s start delay; the client closes at four points; a second client sees the app converge."""

    def converge(self, app_id: str, *, timeout: float = 90.0) -> tuple[list[str], int]:
        """Waits (second client) for the current generation ready with 3 ready pods; returns the pod ids seen over the whole time."""
        seen: set[str] = set()
        with Cluster(ENDPOINT, api_key=API_KEY, timeout="30s") as other:
            def check() -> bool:
                pods = other.apps.pods(app_id)
                seen.update(p.id for p in pods)
                status = other.apps.status(app_id)
                return status.state == "ready" and status.ready_pods == 3 and len([p for p in pods if p.ready]) == 3

            wait_until(check, timeout, f"{app_id} to be ready with 3 pods", every=1.0)
            return sorted(seen), len(other.apps.history(app_id))

    def spec(self, app_id: str) -> App:
        return serve_app(app_id, "c", scale=3, startup=20)

    def check_after(self, app_id: str, point: str) -> None:
        with Cluster(ENDPOINT, api_key=API_KEY) as other:
            listed = {a.id for a in other.apps.list()}
        if app_id not in listed:
            return  # the close came before anything was committed: the cluster is as before
        seen, history = self.converge(app_id)
        self.assertEqual(len(seen), 3, f"{point}: each pod id created once, ids seen {seen}")
        self.assertLessEqual(history, 1, f"{point}: history grows by at most 1")

    def test_pyft_012_close_at_four_points_five_times_leaves_a_converging_app(self) -> None:
        for round_ in range(count(5, 2)):
            for point in ("before the answer", "1 s after the answer", "during wait_ready", "during a log follow"):
                with self.subTest(f"{point}, round {round_}"):
                    app_id = self.own_app(self.name("f12"))
                    client = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
                    outcome: list[object] = []
                    blocked: list[float] = []

                    def deploy() -> None:
                        try:
                            outcome.append(client.apps.deploy(self.spec(app_id)))
                        except ContainerAppsError as error:
                            outcome.append(error)

                    if point == "before the answer":
                        thread = threading.Thread(target=deploy)
                        thread.start()
                        time.sleep(0.02)
                        closed = time.monotonic()
                        client.close()
                        thread.join(timeout=30)
                        self.assertFalse(thread.is_alive())
                        self.assertLess(time.monotonic() - closed, 2.0, "the blocked thread ends within 2 s of the close")
                        self.assertIsInstance(outcome[0], (nca.Deployment, nca.TransportError, nca.UnknownOutcomeError))
                    else:
                        deployment = client.apps.deploy(self.spec(app_id))
                        if point == "1 s after the answer":
                            time.sleep(1.0)
                            client.close()
                        elif point == "during wait_ready":
                            def wait() -> None:
                                try:
                                    deployment.wait_ready(timeout="2m")
                                except ContainerAppsError as error:
                                    outcome.append(error)

                            thread = threading.Thread(target=wait)
                            thread.start()
                            time.sleep(2.0)
                            closed = time.monotonic()
                            client.close()
                            thread.join(timeout=30)
                            self.assertFalse(thread.is_alive())
                            blocked.append(time.monotonic() - closed)
                            self.assertLess(blocked[0], 2.0, "the blocked wait ends within 2 s of the close")
                            self.assertIsInstance(outcome[0], nca.TransportError)
                        else:
                            wait_until(lambda: any(p.status in ("running", "starting") for p in client.apps.pods(app_id)), 60, "a pod to exist")

                            def follow() -> None:
                                try:
                                    for _ in client.apps.logs(app_id, follow=True):
                                        pass
                                    outcome.append("ended")
                                except ContainerAppsError as error:
                                    outcome.append(error)

                            thread = threading.Thread(target=follow)
                            thread.start()
                            time.sleep(2.0)
                            closed = time.monotonic()
                            client.close()
                            thread.join(timeout=30)
                            self.assertFalse(thread.is_alive())
                            self.assertLess(time.monotonic() - closed, 2.0, "the blocked follow ends within 2 s of the close")
                    self.check_after(app_id, point)

    def test_pyft_012_a_client_killed_one_second_after_the_commit_leaves_a_converging_app(self) -> None:
        code = (
            "import sys, nabedra_container_apps as nca\n"
            "c = nca.Cluster.from_env()\n"
            f"d = c.apps.deploy(nca.App(sys.argv[1], pod_spec=nca.PodSpec({IMAGE!r}, port=8080, cpu=0.05, memory='32Mi', health='/', "
            "command=['sh','-c','sleep 20 && mkdir -p /www && echo k > /www/index.html && exec httpd -f -p 8080 -h /www']), scale=3))\n"
            "print('COMMITTED', d.revision, flush=True)\n"
            "import time; time.sleep(600)\n"
        )
        for index in range(count(5, 2)):
            app_id = self.own_app(self.name("f12k"))
            child = subprocess.Popen([sys.executable, "-c", code, app_id], stdout=subprocess.PIPE, text=True)
            try:
                line = child.stdout.readline()  # type: ignore[union-attr]
                self.assertTrue(line.startswith("COMMITTED"), line)
                committed = int(line.split()[1])
                time.sleep(1.0)
                child.send_signal(signal.SIGKILL)
                child.wait(timeout=30)
            finally:
                if child.poll() is None:
                    child.kill()
            seen, history = self.converge(app_id)
            self.assertEqual(len(seen), 3, f"run {index}: each pod id created once")
            self.assertEqual(self.cluster.apps.history(app_id)[0].id, committed, "the revision is the committed one")
            self.assertEqual(history, 1)

    def test_pyft_012_negative_control_a_close_that_also_stops_the_app_fails_the_convergence_check(self) -> None:
        app_id = self.own_app(self.name("f12n"))
        client = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
        client.apps.deploy(self.spec(app_id))
        client.close()
        self.cluster.apps.stop(app_id)  # what such a close() would have sent
        with self.assertRaises(AssertionError):
            self.converge(app_id, timeout=40)


# ---- PYFT-013 -------------------------------------------------------------------------------------------------------------------

class TestLostAnswer013(ProxyCase):
    """The proxy forwards the request, waits for the daemon's answer, and drops the connection instead of relaying it."""

    def drop(self, proxy: Any, method: str, path: str, times: int) -> None:
        proxy.add_rule(action="drop_answer", method=method, path=path, times=times)

    def tokens_listed(self) -> set[str]:
        return {t.id for t in self.cluster.tokens.list()}

    def cases(self) -> dict[str, tuple[str, str, Callable[[Cluster], Any], Callable[[], Any], type]]:
        """name -> (method, path regex, the call, the effect counter before/after, the class raised when every attempt is lost)."""
        return {}

    def run_case(self, name: str, once: bool, index: int) -> None:
        proxy, client = self.through()
        times = 1 if once else 100
        if name == "deploy":
            app_id = self.own_app(self.name("l13d"))
            before = self.revision()
            self.drop(proxy, "PUT", rf"^/v2/apps/{app_id}$", times)
            if once:
                result = client.apps.deploy(serve_app(app_id, "l"))
                self.assertEqual(result.action, "created")
            else:
                with self.assertRaises(nca.TransportError):
                    client.apps.deploy(serve_app(app_id, "l"))
            self.assertEqual(self.revision(), before + 1, "exactly one revision")
            self.assertEqual(len(self.cluster.apps.history(app_id)), 1)
        elif name == "rollback":
            app_id = self.own_app(self.name("l13r"))
            first = self.cluster.apps.deploy(serve_app(app_id, "one"))
            self.cluster.apps.deploy(serve_app(app_id, "two"))
            before = self.revision()
            self.drop(proxy, "POST", rf"^/v2/apps/{app_id}:rollback$", times)
            if once:
                result = client.apps.rollback(app_id, first.revision)
                self.assertEqual(result.revision, before + 1)
            else:
                with self.assertRaises(nca.UnknownOutcomeError):
                    client.apps.rollback(app_id, first.revision)
            self.assertEqual(self.revision(), before + 1, "exactly one rollback revision")
        elif name == "trigger":
            cron_id = self.own_cron(self.name("l13t"))
            self.cluster.crons.deploy(Cron(cron_id, pod_spec=pod("true")))
            self.drop(proxy, "POST", rf"^/v2/crons/{cron_id}/runs$", times)
            if once:
                run = client.crons.runs.trigger(cron_id)
                self.assertEqual([r.id for r in self.cluster.crons.runs.list(cron_id=cron_id)], [run.id])
            else:
                with self.assertRaises(nca.UnknownOutcomeError):
                    client.crons.runs.trigger(cron_id)
                self.assertEqual(len(self.cluster.crons.runs.list(cron_id=cron_id)), 1, "exactly one run")
        elif name == "rotate":
            secret = self.own_secret(self.name("l13s"))
            version = self.cluster.secrets.set(secret, "v0").version
            self.drop(proxy, "POST", rf"^/v2/secrets/{secret}:rotate$", times)
            if once:
                self.assertEqual(client.secrets.rotate(secret, "v1").version, version + 1)
            else:
                with self.assertRaises(nca.UnknownOutcomeError):
                    client.secrets.rotate(secret, "v1")
            self.assertEqual(self.cluster.secrets.get(secret).version, version + 1, "exactly one new version")
        else:  # tokens.create and machines.invite
            path, call = (r"^/v2/tokens$", lambda c: c.tokens.create(scope="read")) if name == "tokens" else \
                (r"^/v2/machines:invite$", lambda c: c.machines.invite(role="worker", max_uses=1))
            before = self.tokens_listed()
            self.drop(proxy, "POST", path, times)
            if once:
                token = call(client)
                self.assertTrue(token.value)
                self.addCleanup(lambda t=token: self.cluster.tokens.revoke(t.id))
                self.assertEqual(self.tokens_listed() - before, {token.id}, "exactly one new token listed")
            else:
                with self.assertRaises((nca.TransportError, nca.UnknownOutcomeError)):
                    call(client)
                created = self.tokens_listed() - before
                for token_id in created:
                    self.addCleanup(lambda i=token_id: self.cluster.tokens.revoke(i))
                self.assertLessEqual(len(created), 1, "at most one token exists")

    def test_pyft_013_answer_dropped_once_gives_the_original_result_and_one_effect_for_the_six_calls(self) -> None:
        for name in ("deploy", "rollback", "trigger", "rotate", "tokens", "invite"):
            with self.subTest(name):
                self.run_case(name, True, 0)

    def test_pyft_013_answer_dropped_on_every_attempt_still_leaves_exactly_one_effect(self) -> None:
        for name in ("deploy", "rollback", "trigger", "rotate", "tokens", "invite"):
            for index in range(count(10, 2)):
                with self.subTest(f"{name} {index}"):
                    self.run_case(name, False, index)


# ---- PYCOR-032 (live half) ------------------------------------------------------------------------------------------------------

class TestIssueCut032(ProxyCase):
    def test_pycor_032_the_first_answer_of_an_issue_cut_once_gives_one_token_per_call_and_the_cut_value_is_not_a_working_key(self) -> None:
        values: list[tuple[str, str]] = []
        for index in range(count(10, 3)):
            for name, path, call in (("tokens.create", r"^/v2/tokens$", lambda c: c.tokens.create(scope="read")),
                                     ("machines.invite", r"^/v2/machines:invite$", lambda c: c.machines.invite(role="worker"))):
                proxy, client = self.through()
                before = {t.id for t in self.cluster.tokens.list()}
                proxy.add_rule(action="cut_end", method="POST", path=path, times=1)
                token = call(client)
                self.addCleanup(lambda t=token: self.cluster.tokens.revoke(t.id))
                listed = {t.id for t in self.cluster.tokens.list()} - before
                self.assertEqual(listed, {token.id}, f"{name} {index}: exactly one new token listed")
                cut = [r for r in proxy.seen("POST", path) if r.get("answer")]
                self.assertTrue(cut, "the proxy cut the first answer")
                captured = re.search(rb'"value"\s*:\s*"([^"]+)"', cut[0]["answer"])
                self.assertIsNotNone(captured, "the cut answer carried the value")
                if name == "tokens.create":
                    values.append((captured.group(1).decode(), token.value or ""))
        # the value from a cut answer: the token that the retry delivered and confirmed is the same token (same key, same value) or a
        # different one that was never confirmed; either way the record wants the captured value to fail as an api_key when it is not the confirmed one
        for captured, confirmed in values[:3]:
            if captured != confirmed:
                with Cluster(ENDPOINT, api_key=captured) as holder, self.assertRaises(nca.AuthenticationError):
                    holder.status()


# ---- PYSEC-003 ------------------------------------------------------------------------------------------------------------------

class TestOnlyTheEndpoint003(LiveCase):
    def test_pysec_003_a_broad_flow_with_machine_and_leader_addresses_in_the_answers_connects_to_the_one_endpoint(self) -> None:
        from urllib.parse import urlsplit

        wanted = urlsplit(ENDPOINT)
        targets: list[tuple[str, int]] = []
        audited: list[Any] = []
        real = _transport._connect

        def watch(target: Any, *args: Any, **kw: Any) -> Any:
            targets.append((target.host, target.port))
            return real(target, *args, **kw)

        def hook(event: str, args: tuple[Any, ...]) -> None:
            if event == "socket.connect" and flag[0]:
                audited.append(args[1])

        flag = [True]
        sys.addaudithook(hook)
        app_id, secret = self.own_app(self.name("r03")), self.own_secret(self.name("r03s"))
        with mock.patch.object(_transport, "_connect", watch), Cluster(ENDPOINT, api_key=API_KEY, timeout="30s") as cluster:
            status = cluster.status()
            machines = cluster.machines.list()
            addresses = {m.address.split(":")[0] for m in machines}
            self.assertGreaterEqual(len(addresses), 3, "three machine addresses are present in the answers")
            self.assertTrue(status.leader_id, "a leader is named in the answers")
            cluster.resources(), cluster.metrics()
            for machine in machines:
                cluster.machines.get(machine.id), cluster.machines.pods(machine.id), cluster.machines.resources(machine.id), cluster.machines.metrics(machine.id)
            deployment = cluster.apps.deploy(serve_app(app_id, "r"))
            deployment.wait_ready(timeout="5m")
            cluster.apps.get(app_id), cluster.apps.status(app_id), cluster.apps.pods(app_id), cluster.apps.history(app_id), cluster.apps.metrics(app_id)
            cluster.apps.list(), cluster.apps.deliveries(app_id)
            wait_until(lambda: list(cluster.apps.logs(app_id, tail=5)), 60, "log lines")
            cluster.secrets.set(secret, "v"), cluster.secrets.list(), cluster.secrets.rotate(secret, "w")
            cluster.registries.list(), cluster.connections.list(), cluster.crons.list(), cluster.webhooks.list(), cluster.volumes.list()
            cluster.tokens.list(), cluster.usage.query(*([__import__("datetime").date.today()] * 2))
            with cluster.watch(events=["app.*"]) as stream:
                cluster.apps.deploy(serve_app(app_id, "r2"))
                harness.first_event(stream)
            cluster.apps.stop(app_id), cluster.apps.start(app_id), cluster.apps.remove(app_id), cluster.secrets.remove(secret)
        flag[0] = False
        self.assertGreater(len(targets), 0)
        self.assertEqual({t for t in targets}, {(wanted.hostname, wanted.port)}, f"connections: {sorted(set(targets))}")
        self.assertEqual({a[0] for a in audited if isinstance(a, tuple)}, {wanted.hostname}, f"socket.connect audit: {sorted(set(map(str, audited)))}")


class TestRedirects003(ProxyCase):
    def test_pysec_003_a_live_daemon_answer_replaced_by_a_redirect_is_a_transport_error_and_no_second_connection(self) -> None:
        proxy, client = self.through()
        proxy.add_rule(action="reply", method="GET", path=r"^/v2/apps$", status=302, body={"redirect": "to somewhere"})
        with self.assertRaises(nca.TransportError):
            client.apps.list()
        self.assertEqual(proxy.count("GET", r"^/v2/apps$"), 1, "exactly one request")


# ---- PYSEC-009 ------------------------------------------------------------------------------------------------------------------

class TestClusterIdentity009(ProxyCase):
    def test_pysec_009_a_key_with_an_edited_cluster_id_fails_after_one_request_and_the_list_is_unchanged(self) -> None:
        import base64
        import json

        head, meta, secret = API_KEY.split(".")
        data = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
        real_id = data["cluster_id"]
        data["cluster_id"] = "00000000-0000-0000-0000-000000000000"
        edited = ".".join([head, base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).rstrip(b"=").decode(), secret])
        before = sorted(a.id for a in self.cluster.apps.list())
        revision = self.revision()
        proxy, client = self.through(key=edited)
        with self.assertRaises(nca.AuthenticationError) as first:
            client.status()
        self.assertEqual(type(first.exception), nca.AuthenticationError)
        self.assertIn(real_id, str(first.exception))
        self.assertIn("00000000-0000-0000-0000-000000000000", str(first.exception))
        self.assertNotIn(secret, str(first.exception))
        self.assertEqual(len(proxy.requests), 1, "exactly 1 request in the log")
        with self.assertRaises(nca.AuthenticationError):
            client.apps.deploy(serve_app(self.name("i09"), "x"))
        self.assertEqual(len(proxy.requests), 1, "0 further requests")
        self.assertEqual(sorted(a.id for a in self.cluster.apps.list()), before)
        self.assertEqual(self.revision(), revision)


# ---- PYSEC-010 ------------------------------------------------------------------------------------------------------------------

class TestScopes010(ProxyCase):
    """The matrix of 44 methods with the admin, the read and the infrastructure key. A read targets a name that does not exist
    where it can, so a permitted call answers ``NotFoundError`` (permitted, and nothing changes) and a refused call
    answers ``ForbiddenError`` (checked before anything else)."""

    def matrix(self) -> list[tuple[str, Callable[[Cluster], Any], bool, bool]]:
        import datetime

        missing, today = "no-such-name-w2", datetime.date.today()
        bad_app = App(missing, pod_spec=PodSpec(IMAGE, memory="32Mi", env={"X": Secret("no-such-secret-w2")}))
        machine = self.cluster.machines.list()[0].id
        return [
            ("status", lambda c: c.status(), True, True), ("resources", lambda c: c.resources(), True, True), ("metrics", lambda c: c.metrics(), True, False),
            ("apps.list", lambda c: c.apps.list(), True, False), ("apps.get", lambda c: c.apps.get(missing), True, False),
            ("apps.status", lambda c: c.apps.status(missing), True, False), ("apps.pods", lambda c: c.apps.pods(missing), True, False),
            ("apps.history", lambda c: c.apps.history(missing), True, False), ("apps.deliveries", lambda c: c.apps.deliveries(missing), True, False),
            ("apps.logs", lambda c: list(c.apps.logs(missing)), True, False), ("secrets.list", lambda c: c.secrets.list(), True, False),
            ("secrets.get", lambda c: c.secrets.get(missing), True, False), ("registries.list", lambda c: c.registries.list(), True, False),
            ("registries.get", lambda c: c.registries.get("none.example.test"), True, False), ("connections.list", lambda c: c.connections.list(), True, False),
            ("connections.get", lambda c: c.connections.get(missing), True, False), ("crons.list", lambda c: c.crons.list(), True, False),
            ("crons.get", lambda c: c.crons.get(missing), True, False), ("crons.runs.list", lambda c: c.crons.runs.list(), True, False),
            ("crons.runs.get", lambda c: c.crons.runs.get("run-no-such"), True, False), ("webhooks.list", lambda c: c.webhooks.list(), True, False),
            ("webhooks.get", lambda c: c.webhooks.get(missing), True, False), ("prices.get", lambda c: c.prices.get(), True, False),
            ("usage.query", lambda c: c.usage.query(today, today), True, False), ("volumes.list", lambda c: c.volumes.list(), True, True),
            ("volumes.get", lambda c: c.volumes.get(missing, "x"), True, True), ("machines.list", lambda c: c.machines.list(), True, True),
            ("machines.get", lambda c: c.machines.get(machine), True, True), ("machines.pods", lambda c: c.machines.pods(machine), True, True),
            ("machines.resources", lambda c: c.machines.resources(machine), True, True), ("tokens.list", lambda c: c.tokens.list(), False, False),
            ("images.resolve", lambda c: c.images.resolve("busybox:stable"), False, False), ("apps.deploy", lambda c: c.apps.deploy(bad_app), False, False),
            ("apps.remove", lambda c: c.apps.remove(missing), False, False), ("apps.stop", lambda c: c.apps.stop(missing), False, False),
            ("secrets.rotate", lambda c: c.secrets.rotate(missing, "v"), False, False), ("secrets.remove", lambda c: c.secrets.remove(missing), False, False),
            ("registries.remove", lambda c: c.registries.remove("none.example.test"), False, False),
            ("crons.runs.trigger", lambda c: c.crons.runs.trigger(missing), False, False), ("webhooks.remove", lambda c: c.webhooks.remove(missing), False, False),
            ("connections.remove", lambda c: c.connections.remove(missing), False, False), ("tokens.revoke", lambda c: c.tokens.revoke("tok-no-such"), False, False),
            ("machines.drain", lambda c: c.machines.drain("ffffffffffffffff", timeout="5s"), False, False),
        ]

    @staticmethod
    def outcome(call: Callable[[Cluster], Any], client: Cluster) -> str:
        try:
            call(client)
        except nca.ForbiddenError:
            return "forbidden"
        except nca.AuthenticationError:
            return "unauthenticated"
        except ContainerAppsError:
            return "permitted"  # reached the handler: not found, invalid, ...
        return "permitted"

    def snapshot(self) -> dict[str, Any]:
        return {"apps": sorted(a.id for a in self.cluster.apps.list()), "secrets": sorted(s.name for s in self.cluster.secrets.list()),
                "tokens": sorted(t.id for t in self.cluster.tokens.list()), "machines": sorted((m.id, m.status, tuple(sorted(m.labels.items()))) for m in self.cluster.machines.list()),
                "revision": self.revision()}

    def test_pysec_010_the_matrix_with_the_read_the_infrastructure_and_the_admin_key(self) -> None:
        if not harness.os.environ.get("NCA_READ_KEY") or not harness.os.environ.get("NCA_INFRA_KEY"):
            self.skipTest("NCA_READ_KEY and NCA_INFRA_KEY are not set")
        matrix = self.matrix()
        self.assertGreaterEqual(len(matrix), 40)
        keys = {"read": harness.os.environ["NCA_READ_KEY"], "infrastructure": harness.os.environ["NCA_INFRA_KEY"], "admin": API_KEY}
        before = self.snapshot()
        table: list[tuple[str, str, str, str]] = []
        for scope, key in keys.items():
            proxy, client = self.through(key=key)
            client.status() if scope != "read" else client.apps.list()  # the handshake request is made
            for label, call, read_ok, infra_ok in matrix:
                allowed = scope == "admin" or (scope == "read" and read_ok) or (scope == "infrastructure" and infra_ok)
                expected = "permitted" if allowed else "forbidden"
                sent = len(proxy.requests)
                actual = self.outcome(call, client)
                table.append((scope, label, expected, actual))
                if actual == "forbidden":
                    requests = len(proxy.requests) - sent
                    self.assertEqual(requests, 1, f"{scope} {label}: one request, no retry")
        wrong = [row for row in table if row[2] != row[3]]
        self.assertEqual(wrong, [], "every expected ForbiddenError is raised and every permitted call is permitted")
        self.assertEqual(self.snapshot(), before, "snapshots before and after the refused calls are identical")
        # exact class, code and request id of a refusal
        client = Cluster(ENDPOINT, api_key=keys["read"])
        self.addCleanup(client.close)
        with self.assertRaises(nca.ForbiddenError) as raised:
            client.tokens.list()
        self.assertEqual(type(raised.exception), nca.ForbiddenError)
        self.assertEqual(raised.exception.code, "forbidden")
        self.assertTrue(raised.exception.request_id)
        # the infrastructure key's one write: a worker invite
        infra = Cluster(ENDPOINT, api_key=keys["infrastructure"])
        self.addCleanup(infra.close)
        invite = infra.machines.invite(role="worker")
        self.addCleanup(lambda: self.cluster.tokens.revoke(invite.id))
        with self.assertRaises(nca.ForbiddenError):
            infra.machines.invite(role="controller")
        # negative control: the read matrix run with the admin key makes the expectations fail
        admin_client = Cluster(ENDPOINT, api_key=API_KEY)
        self.addCleanup(admin_client.close)
        failures = [label for label, call, read_ok, _ in matrix if not read_ok and self.outcome(call, admin_client) != "forbidden"]
        self.assertGreaterEqual(len(failures), 10, "with the admin key the refused-call expectations fail")

    def test_pysec_010_join_tokens_used_as_api_key_fail_on_ten_calls_each(self) -> None:
        for scope in ("join-as-worker", "join-as-controller"):
            token = self.cluster.tokens.create(scope=scope)
            self.addCleanup(lambda t=token: self.cluster.tokens.revoke(t.id))
            failures = 0
            for _ in range(10):
                with self.assertRaises(nca.ValidationError) as raised:
                    Cluster(ENDPOINT, api_key=token.value or "")
                self.assertNotIn(token.value or "?", str(raised.exception))
                failures += 1
            self.assertEqual(failures, 10, scope)


# ---- PYCOR-001 ------------------------------------------------------------------------------------------------------------------

class TestControllers001(ProxyCase):
    def test_pycor_001_each_of_the_three_controllers_serves_every_call_through_a_counting_proxy(self) -> None:
        if not OTHER_ENDPOINTS:
            self.skipTest("NCA_OTHER_ENDPOINTS is not set")
        endpoints = [ENDPOINT, *OTHER_ENDPOINTS]
        leader = next(m for m in self.cluster.machines.list() if m.raft_role == "leader")
        roles = []
        for endpoint in endpoints:
            host = endpoint.split("//")[-1].split(":")[0]
            roles.append("leader" if leader.address.startswith(host) else "follower")
            proxy, client = self.through(endpoint)
            app_id, secret = self.own_app(self.name("c01")), self.own_secret(self.name("c01s"))
            seen: list[tuple[str, int]] = []
            real = _transport._connect

            def watch(target: Any, *args: Any, **kw: Any) -> Any:
                seen.append((target.host, target.port))
                return real(target, *args, **kw)

            with mock.patch.object(_transport, "_connect", watch):
                client.status()
                deployment = client.apps.deploy(serve_app(app_id, "c"))
                for other in (e for e in endpoints if e != endpoint):
                    with Cluster(other, api_key=API_KEY) as through:
                        wait_until(lambda t=through: t.status().revision >= deployment.revision, 30, f"{other} to show the revision")
                        self.assertEqual(through.apps.get(app_id).id, app_id)
                client.apps.get(app_id), client.secrets.set(secret, "v")
                client.apps.remove(app_id), client.secrets.remove(secret)
            self.assertEqual({t[0] for t in seen}, {"127.0.0.1"}, "the SDK opened connections to its one endpoint only")
            self.assertGreaterEqual(proxy.upstream_connections, 1)
            self.assertGreaterEqual(proxy.count("PUT"), 2)
            self.assertEqual(self.cluster.status().revision, client.status().revision)
        self.assertEqual(sorted(roles), ["follower", "follower", "leader"], "the leader and the two followers were each used as the entry point")


# ---- PYEDGE-005 -----------------------------------------------------------------------------------------------------------------

class TestStaleRevision005(ProxyCase):
    def second(self, how: str, app_id: str, text: str) -> None:
        if how == "cluster":
            self.cluster.apps.deploy(serve_app(app_id, text))
        else:
            import json
            import tempfile

            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
                json.dump(serve_app(app_id, text).to_dict(), handle)
            self.addCleanup(os.unlink, handle.name)
            harness.nca("app", "deploy", "-f", handle.name)

    def test_pyedge_005_twenty_cases_the_stale_deploy_conflicts_after_one_request_and_changes_nothing(self) -> None:
        how_many = count(10, 3)
        app_id = self.own_app(self.name("s05"))
        self.cluster.apps.deploy(serve_app(app_id, "base"))
        for how in ("cluster", "cli"):
            for index in range(how_many):
                proxy, first = self.through()
                stale = first.status().revision
                self.second(how, app_id, f"{how}{index}")
                other = self.revision()
                self.assertGreater(other, stale)
                history = len(self.cluster.apps.history(app_id))
                sent = proxy.count("PUT", rf"^/v2/apps/{app_id}$")
                with self.assertRaises(nca.ConflictError):
                    first.apps.deploy(serve_app(app_id, "stale"), expected_revision=stale)
                self.assertEqual(proxy.count("PUT", rf"^/v2/apps/{app_id}$") - sent, 1, f"{how} {index}: exactly 1 request")
                self.assertEqual(self.revision(), other)
                self.assertEqual(len(self.cluster.apps.history(app_id)), history, "history grows by 0")
        # the same calls with the current revision succeed
        current = self.revision()
        self.assertEqual(self.cluster.apps.deploy(serve_app(app_id, "current"), expected_revision=current).action, "updated")

    def test_pyedge_005_rollback_remove_and_crons_deploy_with_a_stale_revision(self) -> None:
        app_id = self.own_app(self.name("s05b"))
        first = self.cluster.apps.deploy(serve_app(app_id, "one"))
        self.cluster.apps.deploy(serve_app(app_id, "two"))
        cron_id = self.own_cron(self.name("s05c"))
        bump = self.own_app(self.name("s05u"))
        for index in range(count(10, 3)):
            proxy, client = self.through()
            stale = client.status().revision
            self.cluster.apps.deploy(serve_app(bump, f"b{index}"))  # another client moves the revision (a secret write does not)
            history, revision = len(self.cluster.apps.history(app_id)), self.revision()
            cases = [("rollback", "POST", rf":rollback$", lambda: client.apps.rollback(app_id, first.revision, expected_revision=stale)),
                     ("remove", "DELETE", rf"^/v2/apps/{app_id}$", lambda: client.apps.remove(app_id, expected_revision=stale)),
                     ("crons.deploy", "PUT", rf"^/v2/crons/{cron_id}$", lambda: client.crons.deploy(Cron(cron_id, pod_spec=pod("true")), expected_revision=stale))]
            for label, method, path, run in cases:
                sent = proxy.count(method, path)
                with self.assertRaises(nca.ConflictError, msg=label):
                    run()
                self.assertEqual(proxy.count(method, path) - sent, 1, f"{label} {index}: one request")
            self.assertEqual(self.revision(), revision)
            self.assertEqual(len(self.cluster.apps.history(app_id)), history)
        current = self.revision()
        self.assertEqual(self.cluster.crons.deploy(Cron(cron_id, pod_spec=pod("true")), expected_revision=current).action, "created")
        self.assertEqual(self.cluster.apps.rollback(app_id, first.revision, expected_revision=self.revision()).action, "updated")


# ---- PYEDGE-009 -----------------------------------------------------------------------------------------------------------------

class TestMissing009(LiveCase):
    def test_pyedge_009_get_of_a_missing_name_in_each_collection_three_cases(self) -> None:
        missing = self.name("m09")
        other = Cluster(ENDPOINT, api_key=API_KEY)
        self.addCleanup(other.close)
        cron_pod = pod("true")
        getters: dict[str, Callable[[Cluster, str], Any]] = {
            "apps": lambda c, n: c.apps.get(n), "secrets": lambda c, n: c.secrets.get(n), "registries": lambda c, n: c.registries.get(f"{n}.example.test"),
            "connections": lambda c, n: c.connections.get(n), "crons": lambda c, n: c.crons.get(n), "webhooks": lambda c, n: c.webhooks.get(n),
            "machines": lambda c, n: c.machines.get(n), "runs": lambda c, n: c.crons.runs.get(n), "volumes": lambda c, n: c.volumes.get(n, "x"),
            "prices": lambda c, n: c.prices.get(),
        }
        lists = {k: v for k, v in {"apps": lambda c: sorted(a.id for a in c.apps.list()), "secrets": lambda c: sorted(s.name for s in c.secrets.list()),
                                   "crons": lambda c: sorted(x.id if hasattr(x, "id") else x.cron_id for x in c.crons.list()),
                                   "connections": lambda c: sorted(x.id for x in c.connections.list())}.items()}
        before = {k: v(self.cluster) for k, v in lists.items()}
        revision = self.revision()
        results: list[tuple[str, str, str]] = []

        def expect(collection: str, case: str, run: Callable[[], Any]) -> None:
            try:
                run()
            except nca.NotFoundError as error:
                self.assertTrue(error.request_id, f"{collection} {case}: a request id")
                results.append((collection, case, "NotFoundError"))
            else:
                self.fail(f"{collection} {case}: no NotFoundError")

        for collection, getter in getters.items():
            expect(collection, "never existed", lambda g=getter: g(self.cluster, missing))
        # deleted by a second Cluster just before
        app_id = self.name("m09a")
        self.cluster.apps.deploy(serve_app(app_id, "x"))
        other.apps.remove(app_id)
        expect("apps", "deleted just before", lambda: self.cluster.apps.get(app_id))
        secret = self.name("m09s")
        self.cluster.secrets.set(secret, "v")
        other.secrets.remove(secret)
        expect("secrets", "deleted just before", lambda: self.cluster.secrets.get(secret))
        cron_id = self.name("m09c")
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=cron_pod))
        run = self.cluster.crons.runs.trigger(cron_id)
        self.cluster.crons.runs.wait(run.id, timeout="3m")
        other.crons.remove(cron_id)
        expect("crons", "deleted just before", lambda: self.cluster.crons.get(cron_id))
        # exists as another kind
        kind_app, kind_secret = self.own_app(self.name("m09k")), self.own_secret(self.name("m09ks"))
        self.cluster.apps.deploy(serve_app(kind_app, "k"))
        self.cluster.secrets.set(kind_secret, "v")
        expect("secrets", "exists as an app", lambda: self.cluster.secrets.get(kind_app))
        expect("apps", "exists as a secret", lambda: self.cluster.apps.get(kind_secret))
        expect("crons", "exists as an app", lambda: self.cluster.crons.get(kind_app))
        expect("connections", "exists as an app", lambda: self.cluster.connections.get(kind_app))
        expect("webhooks", "exists as an app", lambda: self.cluster.webhooks.get(kind_app))
        self.assertGreaterEqual(len(results), 17)
        # the six app calls on a missing app, and the list() comparison
        for run_ in (lambda: self.cluster.apps.status(missing), lambda: self.cluster.apps.history(missing), lambda: self.cluster.apps.pods(missing),
                     lambda: self.cluster.apps.restart(missing), lambda: self.cluster.apps.stop(missing), lambda: self.cluster.apps.rollback(missing, 1)):
            with self.assertRaises(nca.NotFoundError) as raised:
                run_()
            self.assertTrue(raised.exception.request_id)
        after = {k: v(self.cluster) for k, v in lists.items()}
        after_apps = set(after["apps"]) - {kind_app}
        self.assertEqual((after_apps, set(after["crons"]), set(after["connections"])), (set(before["apps"]), set(before["crons"]), set(before["connections"])))
        self.assertEqual(set(after["secrets"]) - {kind_secret}, set(before["secrets"]))
        revision = self.revision()
        self.assertIsNone(self.cluster.apps.remove(missing))
        self.assertIsNone(self.cluster.registries.remove(f"{missing}.example.test"))
        self.assertEqual(self.revision(), revision, "removals of a missing name change nothing")


class TestPortless019(LiveCase):
    # PRODUCT: a pod_spec with neither port nor health stays `running` and never `ready` ("waiting for the readiness check"),
    # while daemon/src/machine/health.rs says a running container without a port is ready. Measured on the live cluster 2026-12-10.
    @unittest.expectedFailure
    def test_pycor_019_portless_a_pod_without_port_and_health_becomes_ready(self) -> None:
        app_id = self.own_app(self.name("c19p"))
        self.cluster.apps.deploy(App(app_id, pod_spec=PodSpec(IMAGE, command=["sh", "-c", "sleep 600"], cpu=0.05, memory="32Mi")))
        wait_until(lambda: self.cluster.apps.status(app_id).ready_pods == 1, 60, "the portless pod to be ready")


if __name__ == "__main__":
    unittest.main()
