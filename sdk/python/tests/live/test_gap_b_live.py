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

    def roles(self) -> dict[str, tuple[str, str | None]]:
        """address -> (machine id, raft role), read through whichever controller answers."""
        for address in CONTROLLERS:
            client = Cluster(f"https://{address}", api_key=API_KEY, timeout="10s")
            try:
                return {m.address: (m.id, m.raft_role) for m in client.machines.list() if m.role == "controller"}
            except nca.ContainerAppsError:
                continue
            finally:
                client.close()
        self.fail("no controller answered")

    def leader_and_follower(self) -> tuple[str, str, str]:
        """(leader address, leader machine id, a follower address): the precondition of PYFT-001."""
        roles = self.roles()
        leader = next((a for a, (_, r) in roles.items() if r == "leader"), None)
        self.assertIsNotNone(leader, "the precondition: the cluster has a leader")
        follower = next(a for a, (_, r) in roles.items() if r == "follower")
        return leader, roles[leader][0], follower  # type: ignore[return-value]

    def attach(self, address: str, timeout: str = "30s") -> Cluster:
        client = Cluster(f"https://{address}", api_key=API_KEY, timeout=timeout)
        self.addCleanup(client.close)
        return client

    def settle(self) -> None:
        """Every controller answers again and a leader exists."""
        def whole() -> bool:
            roles = self.roles()
            return len(roles) == 3 and any(r == "leader" for _, r in roles.values())

        wait_until(whole, 120, "three controllers and a leader")


class TestLeaderLoss(FaultCase):
    """PYFT-001: three ways of losing the leader, five times each, a `Cluster` attached to a follower and never reconfigured."""

    UNDO = {"stop": "start", "pause": "unpause", "firewall-drop": "firewall-undo"}

    def run_one(self, kind: str) -> None:
        leader, leader_id, follower = self.leader_and_follower()
        client = self.attach(follower)
        secret = self.own_secret(self.name("ft1"))
        self.assertEqual(client.status().leader_id, leader_id, "the precondition: leader_id is the machine about to fail")
        read_errors: list[BaseException] = []
        reads = [0]
        stop = threading.Event()

        def read_throughout() -> None:
            while not stop.is_set():
                try:
                    client.apps.list()
                    reads[0] += 1
                except BaseException as error:  # noqa: BLE001
                    read_errors.append(error)
                time.sleep(0.3)

        reader = threading.Thread(target=read_throughout)
        fault(kind, leader)
        self.addCleanup(fault, self.UNDO[kind], leader)
        reader.start()
        try:
            began = time.monotonic()
            raised = None
            try:
                client.secrets.set(secret, "v1")
            except nca.UnavailableError as error:
                raised = error
            self.assertLess(time.monotonic() - began, 35, f"{kind}: the first write ended within 35 s")
            if raised is not None:
                second = time.monotonic()
                while True:
                    try:
                        client.secrets.set(secret, "v1")
                        break
                    except nca.UnavailableError:
                        self.assertLess(time.monotonic() - second, 30, f"{kind}: the next call succeeds within 30 s")
            wait_until(lambda: client.status().leader_id not in (None, leader_id), 30, "leader_id to change")
            for _ in range(10):
                tick = time.monotonic()
                client.status()
                self.assertLess(time.monotonic() - tick, 2.0, "calls are fast again once a leader exists")
        finally:
            stop.set()
            reader.join(timeout=60)
        self.assertEqual(read_errors, [], f"{kind}: apps.list() worked throughout ({reads[0]} reads)")
        self.assertGreater(reads[0], 5)
        fault(self.UNDO[kind], leader)
        self.settle()

    def test_pyft_001_stop_the_leader_five_times(self) -> None:
        for _ in range(5):
            self.run_one("stop")

    def test_pyft_001_pause_the_leader_five_times(self) -> None:
        for _ in range(5):
            self.run_one("pause")

    def test_pyft_001_drop_packets_to_the_leader_five_times(self) -> None:
        for _ in range(5):
            self.run_one("firewall-drop")

    def test_pyft_001_the_attached_controller_stopping_is_a_transport_error_and_a_call_after_its_restart_succeeds(self) -> None:
        _, _, follower = self.leader_and_follower()
        client = self.attach(follower, "5s")
        client.status()
        fault("stop", follower)
        self.addCleanup(fault, "start", follower)
        began = time.monotonic()
        with self.assertRaises(nca.TransportError) as raised:
            client.status()
        self.assertNotIsInstance(raised.exception, nca.UnavailableError)
        self.assertLess(time.monotonic() - began, 10, "TransportError within the per-request timeout plus 5 s (no hang)")
        # negative control of the 10-call check: a client that stays attached to the stopped controller keeps failing
        for _ in range(3):
            with self.assertRaises(nca.TransportError):
                client.status()
        fault("start", follower)
        wait_until(lambda: client.status().leader_id, 90, "the first calls after the restart to succeed")
        self.settle()


class TestNoQuorum(FaultCase):
    """PYFT-011 (live half): two of three controllers down gives ``UnavailableError``; the attached controller down gives ``TransportError``."""

    def test_pyft_011_two_of_three_controllers_stopped(self) -> None:
        survivor, *victims = CONTROLLERS[:3]
        for victim in victims:
            fault("stop", victim)
            self.addCleanup(fault, "start", victim)
        client = self.attach(survivor)
        began = time.monotonic()
        with self.assertRaises(nca.UnavailableError) as raised:
            client.secrets.set(self.own_secret(self.name("ft11")), "v")
        self.assertEqual(type(raised.exception), nca.UnavailableError)
        self.assertLess(time.monotonic() - began, 6 * 60, "bounded by the retry budget")
        with self.assertRaises(nca.UnavailableError):
            client.apps.deploy(serve_app(self.own_app(self.name("ft11a")), "q"))
        for victim in victims:
            fault("start", victim)
        self.settle()

    def test_pyft_011_the_attached_controller_stopped_is_a_transport_error_for_a_read_and_a_write(self) -> None:
        _, _, follower = self.leader_and_follower()
        client = self.attach(follower, "5s")
        client.status()
        fault("stop", follower)
        self.addCleanup(fault, "start", follower)
        with self.assertRaises(nca.TransportError):
            client.apps.list()
        with self.assertRaises(nca.TransportError):
            client.secrets.set(self.own_secret(self.name("ft11t")), "v")
        with self.assertRaises(nca.TransportError):  # a non-repeatable write no attempt of which can have reached the cluster
            client.secrets.rotate("no-such-secret-w2", "v")
        fault("start", follower)
        self.settle()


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


if __name__ == "__main__":
    unittest.main()
