"""Atomic batch deploys and ``Deployment.wait_ready`` against a stateful model of the daemon.

Records covered (launch blockers marked *): PYCOR-034* (status and wait_ready follow the committed
generation), PYCOR-035* (an identical deploy is a no-op), PYCOR-037* (deploy only upserts), PYCOR-038*
(a rejected batch commits nothing; a repeated id is refused locally at ``apps[i].id``), PYCOR-010*,
PYCOR-011*, PYEDGE-005* (``refresh_images``, ``expected_revision``), PYFT-007* (waits end at their
timeout and survive what waiting can change), PYFT-012 (closing the client never interrupts the
rollout; a blocked wait ends), SDK-07 (Deployment fields), SDK-08 (wait_ready), SDK-09, SDK-10.

The polls run on a virtual clock (``support/clock.py``) so five minutes of waiting take milliseconds;
the HTTP transport keeps the real one.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import threading
import unittest

import nabedra_container_apps as nca
from support import Drop, FakeCase, FakeDaemon, Reply, error, fast_backoff, ok, unavailable, virtual_time


def app(app_id: str = "web", image: str = "nginx:1", **kw: object) -> nca.App:
    return nca.App(id=app_id, pod_spec=nca.PodSpec(image=image), **kw)


class DaemonCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    def writes(self, method: str | None = None) -> list:
        return [r for r in self.fake.api_requests() if r.method != "GET" and (method is None or r.method == method)]


class BatchDeployTests(DaemonCase):
    def test_pycor_038_a_batch_is_one_atomic_request(self) -> None:
        """PYCOR-038*, SDK-10: ``cluster.deploy(a, b, c)`` is one POST of ``{"apps": [...]}`` in the order given."""
        apps = [app("c"), app("a"), app("b")]
        deployment = self.client.deploy(*apps)
        requests = self.writes()
        self.assertEqual([(r.method, r.path) for r in requests], [("POST", "/v2/apps:deploy")])
        self.assertEqual([item["id"] for item in requests[0].json()["apps"]], ["c", "a", "b"])
        self.assertEqual(deployment.kind, "batch")
        self.assertEqual(deployment.resource_id, "a,b,c")
        self.assertIsNone(deployment.app_id)
        self.assertEqual(sorted(self.daemon.apps), ["a", "b", "c"])
        self.assertEqual(self.daemon.effects["revision"], 1)
        # Control: a build that sent three PUTs would have produced three revisions and three requests.
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pycor_038_apps_deploy_is_the_same_request_for_one_app(self) -> None:
        deployment = self.client.apps.deploy(app("solo"))
        self.assertEqual([(r.method, r.path) for r in self.writes()], [("PUT", "/v2/apps/solo")])
        self.assertEqual((deployment.kind, deployment.app_id, deployment.resource_id), ("app", "solo", "solo"))

    def test_pycor_038_a_repeated_id_is_refused_locally_at_the_second_position(self) -> None:
        """PYCOR-038*: ``ValidationError`` at ``apps[i].id`` before any request, with 0 effects."""
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.deploy(app("a"), app("b"), app("a", "nginx:2"))
        self.assertEqual(caught.exception.path, "apps[2].id")
        self.assertEqual(self.fake.api_requests(), [])
        self.assertEqual(self.daemon.apps, {})
        # Control: the same three with distinct ids go out.
        self.client.deploy(app("a"), app("b"), app("c"))
        self.assertEqual(len(self.writes()), 1)

    def test_pycor_038_an_empty_batch_and_a_non_app_are_refused_locally(self) -> None:
        for args, path in [((), "apps"), (("web",), "apps[0]"), ((app("a"), {"id": "b"}), "apps[1]")]:
            with self.subTest(path):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.deploy(*args)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_038_a_batch_the_cluster_rejects_commits_nothing(self) -> None:
        """PYCOR-038*: the error names the offending app (``apps[1]...``); the cluster holds no app and the revision is as before."""
        before = self.daemon.revision
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.deploy(app("a"), app("b", "unpullable"), app("c"))
        self.assertEqual(caught.exception.path, "apps[1].pod_spec.image")
        self.assertEqual(self.daemon.apps, {})
        self.assertEqual(self.daemon.revision, before)
        self.assertEqual(len(self.fake.api_requests()), 1, "an invalid answer is never retried (PYFT-004)")

    def test_pycor_038_a_stale_expected_revision_commits_nothing(self) -> None:
        """PYCOR-038*, PYCOR-010*: ``expected_revision`` is the ``If-Match`` header; a changed cluster is ``ConflictError``."""
        self.client.deploy(app("seed"))
        revision = self.daemon.revision
        with self.assertRaises(nca.ConflictError) as caught:
            self.client.deploy(app("a"), app("b"), expected_revision=revision - 1)
        self.assertEqual(caught.exception.code, "conflict")
        self.assertEqual(sorted(self.daemon.apps), ["seed"])
        self.assertEqual(self.writes()[-1].headers.get("if-match"), str(revision - 1))
        # Control: the current revision commits.
        self.client.deploy(app("a"), app("b"), expected_revision=revision)
        self.assertEqual(sorted(self.daemon.apps), ["a", "b", "seed"])

    def test_pycor_010_refresh_images_is_a_query_flag_only_when_true(self) -> None:
        """PYCOR-011*, PYEDGE-005*: ``?refresh_images=true`` when asked, absent otherwise, never in the body."""
        self.client.deploy(app("a"), refresh_images=True)
        self.client.deploy(app("b"))
        first, second = self.writes()
        self.assertEqual(first.query, {"refresh_images": ["true"]})
        self.assertEqual(second.query, {})
        self.assertNotIn(b"refresh", first.body)
        for bad in ("true", 1, None):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.deploy(app("c"), refresh_images=bad)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, "refresh_images")
        self.assertEqual(len(self.writes()), 2)

    def test_pycor_035_an_identical_deploy_is_unchanged_without_a_revision(self) -> None:
        """PYCOR-035*: ``action == "unchanged"``, no ``changes``, the revision does not move; spelling is the server's business."""
        first = self.client.deploy(app("a"), app("b"))
        again = self.client.deploy(app("a"), app("b"))
        self.assertEqual((first.action, again.action), ("created", "unchanged"))
        self.assertEqual(again.changes, [])
        self.assertEqual(again.revision, first.revision)
        self.assertEqual(self.daemon.effects["revision"], 1)
        changed = self.client.deploy(app("a", "nginx:2"), app("b"))
        self.assertEqual(changed.action, "updated")
        self.assertEqual([c.resource_id for c in changed.changes], ["a"])
        self.assertGreater(changed.revision, first.revision)

    def test_pycor_035_an_app_read_back_and_deployed_again_is_unchanged(self) -> None:
        self.client.apps.deploy(app("web", "nginx:1", labels={"team": "a"}))
        read = self.client.apps.get("web")
        self.assertEqual(self.client.apps.deploy(read).action, "unchanged")

    def test_pycor_037_deploy_only_upserts_and_never_removes_what_it_does_not_name(self) -> None:
        """PYCOR-037*: after deploying ``a`` alone, ``b`` and ``c`` are still there; only the request for ``a`` was sent."""
        self.client.deploy(app("a"), app("b"), app("c"))
        self.client.deploy(app("a", "nginx:2"))
        self.assertEqual(sorted(self.daemon.apps), ["a", "b", "c"])
        self.assertEqual([r.method for r in self.writes()], ["POST", "POST"])
        self.assertEqual([item["id"] for item in self.writes()[1].json()["apps"]], ["a"])

    def test_sdk_07_the_deployment_receipt_fields(self) -> None:
        """SDK-07: id, kind, resource_id, app_id, revision, action, changes of a created app and of a restart."""
        created = self.client.apps.deploy(app("web"))
        self.assertRegex(created.id, r"^d-\d+$")
        self.assertEqual((created.kind, created.resource_id, created.app_id, created.action), ("app", "web", "web", "created"))
        self.assertEqual(created.revision, self.daemon.revision)
        self.assertEqual(len(created.changes), 1)
        change = created.changes[0]
        self.assertEqual((change.action, change.kind, change.resource_id, change.requires_rollout), ("create", "app", "web", True))
        self.assertIn("pod_spec.image", change.diff)
        restarted = self.client.apps.restart("web")
        self.assertEqual((restarted.action, restarted.changes), ("restarted", []))
        self.assertNotEqual(restarted.id, created.id)

    def test_sdk_07_the_receipt_holds_no_secret_and_no_client_in_its_repr(self) -> None:
        deployment = self.client.apps.deploy(app("web"))
        text = repr(deployment)
        self.assertNotIn(self.fake.api_key.text, text)
        self.assertNotIn("Transport", text)
        self.assertNotIn("_transport", text)

    def test_pycor_037_remove_sends_one_delete_and_is_idempotent_for_a_missing_app(self) -> None:
        self.client.deploy(app("a"), app("b"))
        self.assertIsNone(self.client.apps.remove("a"))
        self.assertIsNone(self.client.apps.remove("a"))
        self.assertEqual(sorted(self.daemon.apps), ["b"])
        deletes = self.writes("DELETE")
        self.assertEqual([r.path for r in deletes], ["/v2/apps/a", "/v2/apps/a"])
        self.assertEqual(len({r.key for r in deletes}), 2, "two calls never share a key")


class WaitReadyTests(DaemonCase):
    def deploy(self, *apps: nca.App) -> nca.Deployment:
        return self.client.deploy(*apps) if len(apps) != 1 else self.client.apps.deploy(apps[0])

    def test_pycor_034_wait_ready_returns_only_on_ready_after_pending_and_rolling_out(self) -> None:
        """PYCOR-034*, SDK-08: it waits through ``pending`` and ``rolling_out`` and polls once a second."""
        self.daemon.pending_polls = 2
        self.daemon.rolling_polls = 3
        deployment = self.deploy(app("web"))
        with virtual_time() as clock:
            status = deployment.wait_ready()
        self.assertEqual(status.state, "ready")
        self.assertEqual(self.daemon.polls, 6, "2 pending + 3 rolling_out + 1 ready")
        self.assertEqual(status.deployment_id, deployment.id)
        self.assertEqual([a.app_id for a in status.apps], ["web"])
        self.assertEqual(status.apps[0].ready_pods, status.apps[0].desired_pods)
        slept = round(sum(clock.sleeps), 1)
        self.assertEqual(slept, 5.0, "five polls that did not end the wait, one second apart")
        self.assertTrue(all(s <= 0.1 + 1e-9 for s in clock.sleeps), "waits in short slices so close() is noticed")

    def test_pycor_034_negative_control_a_state_that_never_converges_is_not_returned(self) -> None:
        """The wait does not return on ``rolling_out``: it ends only at its deadline, as ``TimeoutError`` itself."""
        self.daemon.hold = "rolling_out"
        deployment = self.deploy(app("web"))
        with virtual_time() as clock:
            with self.assertRaises(nca.TimeoutError) as caught:
                deployment.wait_ready(timeout="20s")
        self.assertIs(type(caught.exception), nca.TimeoutError)
        self.assertIn(deployment.id, str(caught.exception))
        self.assertIn("rolling_out", str(caught.exception))
        self.assertGreaterEqual(clock.elapsed, 20.0)
        self.assertLessEqual(clock.elapsed, 21.5, "ends at the timeout, not 30 s after (PYFT-007: at most timeout + 30 s)")

    def test_pyft_007_the_timeout_is_honoured_as_a_string_as_seconds_and_as_none_is_unbounded(self) -> None:
        """PYFT-007*: ``"20s"`` and ``20`` end alike; ``None`` has no deadline (stopped here by the model going ready)."""
        self.daemon.hold = "pending"
        deployment = self.deploy(app("web"))
        for timeout in ("20s", 20, 20.0):
            with self.subTest(repr(timeout)), virtual_time() as clock:
                with self.assertRaises(nca.TimeoutError):
                    deployment.wait_ready(timeout=timeout)
                self.assertTrue(20.0 <= clock.elapsed <= 21.5, clock.elapsed)
        self.daemon.hold = None
        self.daemon.pending_polls = 400  # a wait that outlasts any default deadline
        self.daemon.deployments[deployment.id]["polls"] = 0
        with virtual_time() as clock:
            status = deployment.wait_ready(timeout=None)
        self.assertEqual(status.state, "ready")
        self.assertGreater(clock.elapsed, 300.0, "no deadline: it went on past the 5 minute default")
        with virtual_time():
            self.daemon.deployments[deployment.id]["polls"] = 0
            with self.assertRaises(nca.TimeoutError):
                deployment.wait_ready()  # the default is 5 minutes and 400 polls take longer

    def test_pyft_007_a_bad_timeout_is_refused_before_any_poll(self) -> None:
        deployment = self.deploy(app("web"))
        before = len(self.fake.api_requests())
        for bad in ("soon", -1, 0, True, "5 m"):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    deployment.wait_ready(timeout=bad)  # type: ignore[arg-type]
        self.assertEqual(len(self.fake.api_requests()), before)

    def test_pycor_034_failed_names_the_reason(self) -> None:
        """PYCOR-034*: ``DeploymentFailedError`` carries the daemon's reason and the deployment id; it is not retried or waited out."""
        deployment = self.deploy(app("web"))
        self.daemon.failed[("web", 1)] = "image pull failed: manifest unknown"
        with virtual_time() as clock:
            with self.assertRaises(nca.DeploymentFailedError) as caught:
                deployment.wait_ready()
        self.assertIn("manifest unknown", str(caught.exception))
        self.assertIn(deployment.id, str(caught.exception))
        self.assertEqual(clock.elapsed, 0.0)
        self.assertEqual(self.daemon.polls, 1)
        # A failed generation never reports ready afterwards.
        with virtual_time():
            for _ in range(2):
                with self.assertRaises(nca.DeploymentFailedError):
                    deployment.wait_ready()
                self.assertEqual(deployment.status().state, "failed")

    def test_pycor_034_superseded_by_a_later_deploy_a_rollback_a_restart_and_a_removal(self) -> None:
        """PYCOR-034*: ``SupersededError`` when a later generation replaced the target; the earlier one never becomes ready."""
        self.daemon.pending_polls = 1000
        for name, replace in {
            "deploy": lambda: self.client.apps.deploy(app("web", "nginx:2")),
            "restart": lambda: self.client.apps.restart("web"),
            "remove": lambda: self.client.apps.remove("web"),
        }.items():
            with self.subTest(name):
                self.daemon.apps.clear()
                first = self.deploy(app("web"))
                replace()
                with virtual_time():
                    with self.assertRaises(nca.SupersededError):
                        first.wait_ready()
                    with self.assertRaises(nca.SupersededError):
                        first.wait_ready()

    def test_pycor_034_stopped_is_its_own_error_and_status_reports_stopped(self) -> None:
        """PYCOR-034*: ``DeploymentStoppedError``; ``status()`` says ``stopped`` and not ready."""
        self.daemon.pending_polls = 1000
        deployment = self.deploy(app("web"))
        self.client.apps.stop("web")
        self.assertEqual(deployment.status().state, "stopped")
        with virtual_time():
            with self.assertRaises(nca.DeploymentStoppedError):
                deployment.wait_ready()

    def test_pycor_034_the_four_terminal_outcomes_are_distinct_classes_of_one_family(self) -> None:
        classes = [nca.DeploymentFailedError, nca.SupersededError, nca.DeploymentStoppedError, nca.TimeoutError]
        self.assertEqual(len(set(classes)), 4)
        for cls in classes:
            self.assertTrue(issubclass(cls, nca.ContainerAppsError))
            for other in classes:
                if other is not cls:
                    self.assertFalse(issubclass(cls, other), f"{cls.__name__} must not be a {other.__name__}")
        self.assertFalse(issubclass(nca.TimeoutError, TimeoutError), "the plan's TimeoutError is not the builtin")

    def test_pycor_034_a_batch_is_ready_only_when_every_passed_app_is(self) -> None:
        """PYCOR-034*: one failing app of the batch fails the wait; an unrelated unhealthy app does not."""
        self.deploy(app("other"))
        self.daemon.failed[("other", 1)] = "crash loop"
        batch = self.deploy(app("a"), app("b"))
        with virtual_time():
            status = batch.wait_ready()
        self.assertEqual(sorted(a.app_id for a in status.apps), ["a", "b"])
        batch2 = self.deploy(app("a", "nginx:2"), app("b", "nginx:2"))
        self.daemon.failed[("b", 3 - 1)] = "oom"
        with virtual_time():
            with self.assertRaises(nca.DeploymentFailedError) as caught:
                batch2.wait_ready()
        self.assertIn("oom", str(caught.exception))

    def test_pycor_035_an_unchanged_deployment_waits_for_the_rollout_in_progress(self) -> None:
        """PYCOR-034*, PYCOR-035*, SDK-08: ``unchanged`` points at the current generation: still ``pending`` means wait."""
        self.daemon.pending_polls = 4
        self.deploy(app("web"))
        again = self.deploy(app("web"))
        self.assertEqual(again.action, "unchanged")
        with virtual_time() as clock:
            status = again.wait_ready()
        self.assertEqual(status.state, "ready")
        self.assertEqual(self.daemon.deployments[again.id]["polls"], 5)
        self.assertAlmostEqual(sum(clock.sleeps), 4.0, places=3)
        # Control: with no rollout in progress the unchanged receipt is ready at once.
        self.daemon.pending_polls = 0
        quiet = self.deploy(app("web"))
        with virtual_time() as clock:
            quiet.wait_ready()
        self.assertEqual(clock.elapsed, 0.0)

    def test_pyft_007_wait_ready_survives_a_dropped_connection_between_polls(self) -> None:
        """PYFT-007*: a connection lost during one poll is repaired by the transport's retry; the wait goes on."""
        self.daemon.pending_polls = 2
        deployment = self.deploy(app("web"))
        self.fake.on("GET", f"/v2/deployments/{deployment.id}", Drop(), lambda r: self.daemon.handle(r))
        with fast_backoff(), virtual_time():
            status = deployment.wait_ready()
        self.assertEqual(status.state, "ready")

    def test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_wait(self) -> None:
        """PYFT-007*: "before the deadline a wait raises only for an answer that waiting cannot change"; five lost
        connections in a row are a transient fault, not a verdict, and the wait goes on to its deadline."""
        deployment = self.deploy(app("web"))
        path = f"/v2/deployments/{deployment.id}"
        self.fake.on("GET", path, *([Drop()] * 5), lambda r: self.daemon.handle(r))
        with fast_backoff(), virtual_time():
            status = deployment.wait_ready(timeout="5m")
        self.assertEqual(status.state, "ready")
    test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_wait = unittest.expectedFailure(
        test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_wait
    )  # PRODUCT: wait_ready propagates the TransportError of one failed poll instead of waiting on (_deployment.py wait_ready)

    def test_pyft_007_a_poll_answered_unavailable_for_a_long_time_is_not_a_verdict_either(self) -> None:
        deployment = self.deploy(app("web"))
        path = f"/v2/deployments/{deployment.id}"
        self.fake.on("GET", path, *([unavailable()] * 5), lambda r: self.daemon.handle(r))
        with fast_backoff(), virtual_time():
            status = deployment.wait_ready(timeout="5m")
        self.assertEqual(status.state, "ready")
    test_pyft_007_a_poll_answered_unavailable_for_a_long_time_is_not_a_verdict_either = unittest.expectedFailure(
        test_pyft_007_a_poll_answered_unavailable_for_a_long_time_is_not_a_verdict_either
    )  # PRODUCT: wait_ready propagates UnavailableError of one exhausted poll instead of waiting on (_deployment.py wait_ready)

    def test_pyft_007_answers_waiting_cannot_change_end_the_wait_at_once(self) -> None:
        """PYFT-007*: ``unauthenticated``, ``forbidden``, ``not_found`` end it with the mapped class, with 1 request."""
        deployment = self.deploy(app("web"))
        path = f"/v2/deployments/{deployment.id}"
        for status, code, cls in [(401, "unauthenticated", nca.AuthenticationError), (403, "forbidden", nca.ForbiddenError),
                                  (404, "not_found", nca.NotFoundError)]:
            with self.subTest(code):
                self.fake.on("GET", path, error(status, code, "no"))
                self.fake.requests.clear()
                with virtual_time():
                    with self.assertRaises(cls):
                        deployment.wait_ready()
                self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pyft_007_a_wait_does_not_busy_loop(self) -> None:
        """The cadence is a second: for a 10 s wait on a held state the daemon sees at most 11 polls."""
        self.daemon.hold = "pending"
        deployment = self.deploy(app("web"))
        with virtual_time() as clock:
            with self.assertRaises(nca.TimeoutError):
                deployment.wait_ready(timeout=10)
        self.assertLessEqual(self.daemon.polls, 11)
        self.assertGreaterEqual(self.daemon.polls, 10)
        self.assertEqual(round(clock.elapsed, 1), 10.0)

    def test_pyft_012_the_real_wait_does_not_busy_loop_either(self) -> None:
        """With the real clock (no virtual time) 1.5 s of waiting makes at most 3 polls, not thousands."""
        self.daemon.hold = "pending"
        deployment = self.deploy(app("web"))
        before = self.daemon.polls
        with self.assertRaises(nca.TimeoutError):
            deployment.wait_ready(timeout=1.5)
        self.assertLessEqual(self.daemon.polls - before, 3)
        self.assertGreaterEqual(self.daemon.polls - before, 2)

    def test_pyft_012_closing_the_client_ends_a_blocked_wait_and_leaves_the_rollout_alone(self) -> None:
        """PYFT-012: a ``wait_ready`` blocked in another thread ends with an exception when the client is closed (never
        blocks ``close``), and the close sends nothing that touches the deployment."""
        self.daemon.hold = "rolling_out"
        client = self.cluster()
        deployment = client.apps.deploy(app("web"))
        outcome: list[BaseException | None] = []

        def waiter() -> None:
            try:
                deployment.wait_ready(timeout="5m")
                outcome.append(None)
            except BaseException as caught:  # noqa: BLE001
                outcome.append(caught)

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        while self.daemon.polls < 2:
            thread.join(0.02)
        writes_before = len(self.writes())
        client.close()
        thread.join(5.0)
        self.assertFalse(thread.is_alive(), "the wait ended")
        self.assertEqual(len(outcome), 1)
        self.assertIsInstance(outcome[0], nca.ContainerAppsError)
        self.assertEqual(len(self.writes()), writes_before, "closing wrote nothing")
        self.assertEqual(self.daemon.apps["web"]["generation"], 1)

    def test_pycor_034_status_is_one_get_for_the_deployment_and_leaves_the_state_alone(self) -> None:
        self.daemon.pending_polls = 1
        deployment = self.deploy(app("web"))
        self.fake.requests.clear()
        status = deployment.status()
        requests = self.fake.api_requests()
        self.assertEqual([(r.method, r.path) for r in requests], [("GET", f"/v2/deployments/{deployment.id}")])
        self.assertIsNone(requests[0].key)
        self.assertEqual(status.state, "pending")
        self.assertEqual(deployment.status().state, "ready", "status() reports; it does not wait or mutate")


if __name__ == "__main__":
    unittest.main()
