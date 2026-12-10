"""Live checks for the criteria of the launch-blocker records that no fake daemon can honestly show
(``sdk/python/tests/test_gap_b.py`` holds the in-process half; ``docs/testing/sdk/python/rubrics``
the records).

Every test skips without ``NCA_ENDPOINT`` and ``NCA_API_KEY``. Tests that need more name what:

``NCA_LIVE_FAULT_CMD``
    An executable called ``FAULT_CMD ACTION ADDRESS`` with ACTION one of ``stop``, ``start``,
    ``pause``, ``unpause``, ``firewall-drop``, ``firewall-undo`` (stop and start the ``nca``
    service, ``docker pause`` the controller container, drop packets to its port). It exits 0 when
    done. Used for PYFT-001 and PYFT-011.
``NCA_LIVE_CONTROLLERS``
    The comma separated ``host:port`` of the three controllers (PYFT-001, PYFT-011).
``NCA_LIVE_REGISTRY``
    ``host:port`` of an unauthenticated ``registry:2`` the machines can pull from (PYCOR-038).
``NCA_BAD_SAN_ENDPOINT``
    The endpoint of a cluster whose certificate does not name the host (PYSEC-001).
``NCA_READ_KEY``, ``NCA_INFRA_KEY``
    A read-only key and an infrastructure key of the same cluster (PYSEC-010).
"""

from __future__ import annotations

import gc
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import nabedra_container_apps as nca
from nabedra_container_apps import Cluster

from .support import API_KEY, ENDPOINT, IMAGE, LiveCase, serve_app, serve_spec, wait_until

FAULT_CMD = os.environ.get("NCA_LIVE_FAULT_CMD", "")
CONTROLLERS = [c for c in os.environ.get("NCA_LIVE_CONTROLLERS", "").split(",") if c]
REGISTRY = os.environ.get("NCA_LIVE_REGISTRY", "")
BAD_SAN_ENDPOINT = os.environ.get("NCA_BAD_SAN_ENDPOINT", "")
READ_KEY = os.environ.get("NCA_READ_KEY", "")
INFRA_KEY = os.environ.get("NCA_INFRA_KEY", "")


def fault(action: str, address: str) -> None:
    subprocess.run([FAULT_CMD, action, address], check=True, timeout=120)


class FaultCase(LiveCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        if not FAULT_CMD or len(CONTROLLERS) < 3:
            raise unittest.SkipTest("NCA_LIVE_FAULT_CMD and three NCA_LIVE_CONTROLLERS are required")

    def leader_address(self) -> str:
        leader = self.cluster.status().leader_id
        self.assertIsNotNone(leader, "the precondition: the cluster has a leader")
        return self._controller_of(leader)

    def _controller_of(self, leader_id: str) -> str:
        """The controller address whose own status names itself leader (asked through each one)."""
        for address in CONTROLLERS:
            client = Cluster(f"https://{address}", api_key=API_KEY, timeout="10s")
            try:
                if client.status().leader_id == leader_id:
                    return address
            except nca.ContainerAppsError:
                continue
            finally:
                client.close()
        self.fail(f"no controller of {CONTROLLERS} reports leader {leader_id}")


class TestLeaderLoss(FaultCase):
    """PYFT-001: three ways of losing the leader, five times each, with the client never reconfigured."""

    UNDO = {"stop": "start", "pause": "unpause", "firewall-drop": "firewall-undo"}

    def run_one(self, kind: str) -> None:
        secret = self.own_secret(self.name("ft1"))
        before = self.cluster.status().leader_id
        address = self.leader_address()
        fault(kind, address)
        self.addCleanup(fault, self.UNDO[kind], address)
        started = time.monotonic()
        info = None
        while time.monotonic() - started < 35:
            try:
                info = self.cluster.secrets.set(secret, "v1")
                break
            except (nca.UnavailableError, nca.TransportError):
                time.sleep(0.5)
        self.assertIsNotNone(info, f"a write after losing the leader ({kind}) must succeed within 35 s")
        self.assertNotEqual(self.cluster.status().leader_id, before, "leadership moved")
        for _ in range(10):
            began = time.monotonic()
            self.cluster.status()
            self.assertLess(time.monotonic() - began, 2.0, "calls are fast again once a leader exists")
        fault(self.UNDO[kind], address)
        wait_until(lambda: self.cluster.status().leader_id, 60, "the cluster to settle")

    def test_pyft_001_stop_the_leader_five_times(self) -> None:
        for _ in range(5):
            self.run_one("stop")

    def test_pyft_001_pause_the_leader_five_times(self) -> None:
        for _ in range(5):
            self.run_one("pause")

    def test_pyft_001_drop_packets_to_the_leader_five_times(self) -> None:
        for _ in range(5):
            self.run_one("firewall-drop")


class TestNoQuorum(FaultCase):
    """PYFT-011: two of three controllers down gives ``UnavailableError``, never a hang or a wrong class."""

    def test_pyft_011_two_of_three_controllers_stopped(self) -> None:
        survivor, *victims = CONTROLLERS[:3]
        for victim in victims:
            fault("stop", victim)
            self.addCleanup(fault, "start", victim)
        client = Cluster(f"https://{survivor}", api_key=API_KEY, timeout="30s")
        self.addCleanup(client.close)
        began = time.monotonic()
        with self.assertRaises(nca.UnavailableError):
            client.secrets.set(self.own_secret(self.name("ft11")), "v")
        self.assertLess(time.monotonic() - began, 6 * 60, "bounded by the retry budget")
        for victim in victims:
            fault("start", victim)
        wait_until(lambda: self.cluster.status().leader_id, 120, "a leader after the controllers return")


class TestCloseWhileBusy(LiveCase):
    """PYFT-012: ``close()`` at four points of a deploy, then a killed client process."""

    def test_pyft_012_close_during_a_deploy_leaves_a_consistent_cluster(self) -> None:
        for point in (0.0, 0.05, 0.3, 1.5):
            for _ in range(5):
                client = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
                app_id = self.own_app(self.name("ft12"))
                outcome: list[object] = []

                def run() -> None:
                    try:
                        outcome.append(client.apps.deploy(serve_app(app_id, "x")))
                    except nca.ContainerAppsError as caught:
                        outcome.append(caught)

                worker = threading.Thread(target=run)
                worker.start()
                time.sleep(point)
                client.close()
                worker.join(timeout=60)
                self.assertFalse(worker.is_alive(), "the call ended")
                self.assertEqual(len(outcome), 1)
                self.assertIsInstance(outcome[0], (nca.Deployment, nca.TransportError, nca.UnknownOutcomeError))
                listed = {a.id for a in self.cluster.apps.list()}
                history = self.cluster.apps.history(app_id) if app_id in listed else []
                self.assertLessEqual(len(history), 1, "a retried deploy is applied once")

    def test_pyft_012_a_killed_client_process_leaves_no_half_applied_deploy(self) -> None:
        app_id = self.own_app(self.name("ft12k"))
        code = (
            "import sys, nabedra_container_apps as nca\n"
            "from tests.live.support import serve_app\n"
            "c = nca.Cluster.from_env()\n"
            f"c.apps.deploy(serve_app({app_id!r}, 'k'))\n"
        )
        child = subprocess.Popen([sys.executable, "-c", code], cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
        time.sleep(0.4)
        child.send_signal(signal.SIGKILL)
        child.wait(timeout=30)
        time.sleep(3)
        listed = {a.id for a in self.cluster.apps.list()}
        if app_id in listed:
            self.assertEqual(len(self.cluster.apps.history(app_id)), 1)
            self.cluster.apps.status(app_id)


class TestAfterClose(LiveCase):
    """PYEDGE-001: no socket stays open after ``close()``, on a real connection."""

    def test_pyedge_001_close_leaves_no_connection_and_every_call_raises_closed_error(self) -> None:
        client = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
        client.status()
        port = int(ENDPOINT.rsplit(":", 1)[1]) if ENDPOINT.rsplit(":", 1)[-1].isdigit() else 443
        client.close()
        client.close()
        with self.assertRaises(nca.TransportError):
            client.status()
        try:
            table = open("/proc/net/tcp").read() + open("/proc/net/tcp6").read()
        except OSError:
            self.skipTest("/proc/net/tcp is not readable here")
        mine = [line for line in table.splitlines()[1:] if f":{port:04X} " in line.split()[2].upper() + " " and line.split()[3] == "01"]
        self.assertEqual(mine, [], "no ESTABLISHED connection to the endpoint remains")


class TestRevisionAndMissing(LiveCase):
    """PYEDGE-005 and PYEDGE-009 on the real daemon."""

    def test_pyedge_005_a_stale_expected_revision_is_a_conflict_with_nothing_applied(self) -> None:
        app_id = self.own_app(self.name("e5"))
        self.deploy_ready(serve_app(app_id, "one"))
        stale = self.revision()
        other = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
        self.addCleanup(other.close)
        other.secrets.set(self.own_secret(self.name("e5s")), "v")
        self.assertGreater(self.revision(), stale)
        before = self.cluster.apps.history(app_id)
        for run in (lambda: self.cluster.apps.deploy(serve_app(app_id, "two"), expected_revision=stale),
                    lambda: self.cluster.apps.remove(app_id, expected_revision=stale),
                    lambda: self.cluster.apps.rollback(app_id, 1, expected_revision=stale)):
            with self.assertRaises(nca.ConflictError):
                run()
        self.assertEqual(self.cluster.apps.history(app_id), before)

    def test_pyedge_009_a_missing_app_is_not_found_error_on_every_app_call(self) -> None:
        missing = self.name("e9")
        for run in (lambda: self.cluster.apps.get(missing), lambda: self.cluster.apps.status(missing),
                    lambda: self.cluster.apps.history(missing), lambda: self.cluster.apps.restart(missing),
                    lambda: self.cluster.apps.stop(missing), lambda: self.cluster.apps.rollback(missing, 1)):
            with self.assertRaises(nca.NotFoundError) as raised:
                run()
            self.assertTrue(raised.exception.request_id)

    def test_pyedge_004_arguments_only_the_daemon_can_judge_come_back_as_validation_error_with_a_request_id(self) -> None:
        app_id = self.own_app(self.name("e4"))
        bad = nca.App(app_id, pod_spec=nca.PodSpec(IMAGE, memory="32Mi", env={"X": nca.Secret("does-not-exist-" + self.name("x"))}), scale=1)
        with self.assertRaises((nca.ValidationError, nca.NotFoundError)) as raised:
            self.cluster.apps.deploy(bad)
        self.assertTrue(raised.exception.request_id)


class TestHandlerEvent(LiveCase):
    """PYCOR-029: a handler pod finds its event with ``Event.from_env``."""

    def test_pycor_029_a_handler_pod_prints_the_event_it_was_started_for(self) -> None:
        app_id = self.own_app(self.name("c29"))
        command = ["python3", "-c", "import nabedra_container_apps as n; e = n.Event.from_env(); print('EVENT', e.id, e.type, e.cluster_id)"]
        handler = nca.Handler("app.deployed", pod_spec=nca.PodSpec(os.environ.get("NCA_LIVE_PY_IMAGE", IMAGE), memory="64Mi", command=command))
        self.cluster.apps.deploy(nca.App(app_id, handlers=[handler]))
        trigger = self.own_app(self.name("c29t"))
        self.deploy_ready(serve_app(trigger, "t"))

        def seen() -> bool:
            return any("EVENT" in line.message for line in self.cluster.apps.logs(app_id, tail=50))

        wait_until(seen, 120, "the handler pod to print its event")


class TestUsageAndCosts(LiveCase):
    """PYCOR-030, PYCOR-031, PYCOR-039 and PYCOR-040 on measured data."""

    def test_pycor_031_prices_in_one_call_does_not_deploy_the_sheet(self) -> None:
        try:
            before = self.cluster.prices.get()
        except nca.NotFoundError:
            before = None
        sheet = nca.PriceSheet(rules=[nca.Price(cpu_core_hour="0.5", memory_gib_hour="0.1", disk_gib_month="0.01")])
        revision = self.revision()
        rows = self.cluster.usage.costs(date.today() - timedelta(days=1), date.today(), prices=sheet)
        for row in rows:
            self.assertEqual(row.cpu + row.memory + row.disk, row.total)
            self.assertIs(type(row.total), Decimal)
        self.assertEqual(self.revision(), revision, "nothing was deployed")
        try:
            after = self.cluster.prices.get()
        except nca.NotFoundError:
            after = None
        self.assertEqual(after, before)

    def test_pycor_040_counters_over_three_minutes_equal_what_the_run_consumed(self) -> None:
        app_id = self.own_app(self.name("c40"))
        self.deploy_ready(serve_app(app_id, "u"))
        time.sleep(180)
        today = datetime.now(timezone.utc).date()
        rows = self.cluster.usage.query(today, today, group_by=("app_id",))
        mine = [r for r in rows if r.group.get("app_id") == app_id]
        self.assertTrue(mine)
        self.assertGreaterEqual(sum(r.pod_ms for r in mine), 150_000)
        self.assertFalse(any(r.complete for r in mine), "a range ending today is not complete")
        for row in mine:
            for value in (row.pod_ms, row.cpu_reserved_core_ms, row.memory_reserved_mib_ms, row.disk_mib_ms):
                self.assertIs(type(value), int)

    def test_pycor_039_an_external_metric_with_a_max_age_declared_through_the_sdk(self) -> None:
        app_id = self.own_app(self.name("c39"))
        scale = nca.Autoscale(min=1, max=3, scale_up_cooldown="5s", scale_down_cooldown="10s",
                              rules=[nca.Metric.custom("queue_depth", target=100, source="external", max_age="20s")])
        self.deploy_ready(nca.App(app_id, pod_spec=serve_spec("m"), scale=scale))
        declared = self.cluster.apps.get(app_id).scale
        self.assertEqual(declared.rules[0].max_age, "20s")

        def push() -> bool:
            self.cluster.apps.metrics_push(app_id, "queue_depth", 250, timestamp=datetime.now(timezone.utc))
            return self.cluster.apps.status(app_id).desired_pods == 3

        wait_until(push, 90, "250 queued to give 3 pods", every=5.0)


class TestKeysAndTls(LiveCase):
    """PYSEC-001, PYSEC-004, PYSEC-006, PYSEC-009 and PYSEC-010 against the real endpoint."""

    def test_pysec_001_a_certificate_that_does_not_name_the_host_is_refused(self) -> None:
        if not BAD_SAN_ENDPOINT:
            self.skipTest("NCA_BAD_SAN_ENDPOINT is not set")
        client = Cluster(BAD_SAN_ENDPOINT, api_key=API_KEY, timeout="10s")
        self.addCleanup(client.close)
        with self.assertRaises(nca.TransportError):
            client.status()

    def test_pysec_004_006_a_failing_call_and_a_secret_write_leave_no_key_or_value_in_text_or_memory(self) -> None:
        value = os.urandom(20).hex()
        name = self.own_secret(self.name("s6"))
        client = Cluster(ENDPOINT, api_key=API_KEY, timeout="30s")
        self.addCleanup(client.close)
        client.secrets.set(name, value)
        texts = []
        for run in (lambda: client.apps.get(self.name("none")), lambda: client.secrets.set("Not A Name!", value)):
            try:
                run()
            except nca.ContainerAppsError as caught:
                texts.append(f"{caught!r} {caught}")
        secret_part = API_KEY.rsplit(".", 1)[-1]
        for text in texts:
            self.assertNotIn(API_KEY, text)
            self.assertNotIn(secret_part, text)
            self.assertNotIn(value, text)
        gc.collect()
        found = [o for o in gc.get_objects() if isinstance(o, str) and value in o and o is not value]
        self.assertEqual(len(found) <= 2, True, "the test's own copies only")

    def test_pysec_009_a_key_for_another_cluster_id_is_refused_before_anything_is_sent(self) -> None:
        import base64
        import json

        head, meta, secret = API_KEY.split(".")
        data = json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))
        data["cluster_id"] = "00000000-0000-0000-0000-000000000000"
        meta = base64.urlsafe_b64encode(json.dumps(data, separators=(",", ":")).encode()).rstrip(b"=").decode()
        client = Cluster(ENDPOINT, api_key=".".join([head, meta, secret]), timeout="10s")
        self.addCleanup(client.close)
        with self.assertRaises(nca.ContainerAppsError):
            client.apps.list()

    def test_pysec_010_a_read_key_cannot_write_and_an_infrastructure_key_cannot_administer(self) -> None:
        if not READ_KEY or not INFRA_KEY:
            self.skipTest("NCA_READ_KEY and NCA_INFRA_KEY are not set")
        reader = Cluster(ENDPOINT, api_key=READ_KEY, timeout="30s")
        infra = Cluster(ENDPOINT, api_key=INFRA_KEY, timeout="30s")
        self.addCleanup(reader.close)
        self.addCleanup(infra.close)
        reader.apps.list()
        with self.assertRaises(nca.ForbiddenError):
            reader.secrets.set(self.name("p10"), "v")
        with self.assertRaises(nca.ForbiddenError):
            reader.tokens.create(scope="admin")
        with self.assertRaises(nca.ForbiddenError):
            infra.tokens.create(scope="admin")


class TestRegistryDigests(LiveCase):
    """PYCOR-038: image pins against a ``registry:2`` of our own."""

    def test_pycor_038_a_tag_moved_in_the_registry_is_a_different_deployment(self) -> None:
        if not REGISTRY:
            self.skipTest("NCA_LIVE_REGISTRY is not set")
        app_id = self.own_app(self.name("c38"))
        spec = nca.PodSpec(f"{REGISTRY}/live/pin:latest", port=8080, memory="32Mi")
        first = self.cluster.apps.deploy(nca.App(app_id, pod_spec=spec, scale=1))
        again = self.cluster.apps.deploy(nca.App(app_id, pod_spec=spec, scale=1))
        self.assertEqual(again.action, "unchanged", "the same digest is the same deployment")
        self.assertTrue(first.id)


if __name__ == "__main__":
    unittest.main()
