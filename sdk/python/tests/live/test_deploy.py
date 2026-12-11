"""SDK-03, 05, 06, 07, 09, 10 and 16 against a real cluster: deploy semantics and rollouts."""

from __future__ import annotations

import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from nabedra_container_apps import (
    App, Autoscale, Cluster, ConflictError, DeploymentStoppedError, Metric, NotFoundError, PodSpec,
    Secret, SupersededError, TimeoutError as SdkTimeout, TransportError, ValidationError, Volume,
)

from .support import API_KEY, ENDPOINT, IMAGE, LiveCase, serve_app, serve_spec, wait_until


class TestDeploy(LiveCase):
    def test_sdk_03_identical_deploy_is_a_no_op(self) -> None:
        app_id = self.name("s03")
        app = serve_app(app_id, "one")
        first = self.cluster.apps.deploy(app)
        self.own_app(app_id)
        self.assertEqual(first.action, "created")
        first.wait_ready(timeout="3m")
        revision, generation = self.revision(), self.cluster.apps.status(app_id).generation
        history = len(self.cluster.apps.history(app_id))

        again = self.cluster.apps.deploy(app)
        self.assertEqual((again.action, again.changes, again.revision), ("unchanged", [], revision))
        # The same effective declaration spelled differently is the same declaration.
        spelled = App(app_id, pod_spec=PodSpec(("docker.io/library/" + IMAGE) if "/" not in IMAGE else IMAGE, port=8080, cpu=0.05, memory=32 * 1024 * 1024,
                                               health="/", env={}, command=app.pod_spec.command), scale=1, routes=[])
        self.assertEqual(self.cluster.apps.deploy(spelled).action, "unchanged")

        # Concurrent identical submissions: no new revision, generation or history entry.
        def submit(_: int) -> str:
            with Cluster(ENDPOINT, api_key=API_KEY) as client:
                return client.apps.deploy(app).action

        with ThreadPoolExecutor(8) as pool:
            actions = list(pool.map(submit, range(8)))
        self.assertEqual(set(actions), {"unchanged"})
        self.assertEqual(self.revision(), revision)
        self.assertEqual(self.cluster.apps.status(app_id).generation, generation)
        self.assertEqual(len(self.cluster.apps.history(app_id)), history)

    def test_sdk_03_concurrent_identical_creates_commit_once(self) -> None:
        app_id = self.own_app(self.name("s03c"))
        app = serve_app(app_id, "once")
        before = self.revision()
        barrier = threading.Barrier(8)

        def submit(_: int) -> str:
            with Cluster(ENDPOINT, api_key=API_KEY) as client:
                barrier.wait(timeout=30)
                return client.apps.deploy(app).action

        with ThreadPoolExecutor(8) as pool:
            actions = list(pool.map(submit, range(8)))
        self.assertEqual(sorted(actions).count("created"), 1, actions)
        self.assertEqual(set(actions) - {"created"}, {"unchanged"})
        self.assertEqual(self.revision(), before + 1)
        self.assertEqual(len(self.cluster.apps.history(app_id)), 1)

    def test_sdk_05_runtime_state_survives_identical_redeploys(self) -> None:
        app_id = self.name("s05")
        spec = serve_spec("rt")
        app = App(app_id, pod_spec=spec, scale=Autoscale(
            min=1, max=3, rules=[Metric.custom("queue_depth", target=10, source="external", aggregation="total", max_age="5m")],
            scale_up_cooldown="10s", scale_down_cooldown="5m"))
        self.deploy_ready(app)
        self.cluster.apps.metrics_push(app_id, "queue_depth", 25.0)
        wait_until(lambda: self.cluster.apps.status(app_id).desired_pods == 3, 120, "the autoscaler to reach 3 pods")
        # Identical redeploy keeps the autoscaled count.
        self.assertEqual(self.cluster.apps.deploy(app).action, "unchanged")
        self.assertEqual(self.cluster.apps.status(app_id).desired_pods, 3)
        self.cluster.apps.deploy(app).wait_ready(timeout="3m")
        wait_until(lambda: self.cluster.apps.status(app_id).ready_pods == 3, 120, "3 ready pods")

        # Stopped state survives an identical redeploy; only start() resumes the app.
        self.cluster.apps.stop(app_id)
        wait_until(lambda: self.cluster.apps.status(app_id).running_pods == 0, 120, "all pods to stop")
        self.assertEqual(self.cluster.apps.deploy(app).action, "unchanged")
        status = self.cluster.apps.status(app_id)
        self.assertTrue(status.stopped)
        self.assertEqual(status.running_pods, 0)
        self.cluster.apps.start(app_id)
        wait_until(lambda: self.cluster.apps.status(app_id).ready_pods == 3, 180, "3 ready pods after start")

        # restart: a new generation, the same revision.
        generation, revision = self.cluster.apps.status(app_id).generation, self.revision()
        restarted = self.cluster.apps.restart(app_id)
        self.assertEqual((restarted.action, restarted.changes), ("restarted", []))
        restarted.wait_ready(timeout="3m")
        self.assertGreater(self.cluster.apps.status(app_id).generation, generation)
        self.assertEqual(self.revision(), revision)

    def test_sdk_06_deploy_never_deletes_and_remove_deletes_only_the_named_app(self) -> None:
        a, b = self.own_app(self.name("s06a")), self.own_app(self.name("s06b"))
        self.cluster.deploy(serve_app(a, "a"), serve_app(b, "b")).wait_ready(timeout="3m")
        keep = self.cluster.apps.get(b).to_dict()
        changed = App(a, pod_spec=serve_spec("a"), labels={"changed": "yes"})
        self.cluster.apps.deploy(changed)
        self.assertEqual(self.cluster.apps.get(b).to_dict(), keep)
        self.assertEqual({app.id for app in self.cluster.apps.list()} >= {a, b}, True)
        self.cluster.apps.remove(a)
        with self.assertRaises(NotFoundError):
            self.cluster.apps.get(a)
        self.assertEqual(self.cluster.apps.get(b).to_dict(), keep)
        self.cluster.apps.remove(a)  # idempotent for a missing app

    def test_sdk_06_remove_keeps_a_retained_volume(self) -> None:
        app_id = self.own_app(self.name("s06v"))
        app = App(app_id, pod_spec=serve_spec("vol"), volumes={"/data": Volume("data", type="persistent", size="16Mi")})
        self.cluster.deploy(app).wait_ready(timeout="3m")
        before = self.cluster.volumes.status(app_id, "data")
        self.assertEqual(len(before), 1)
        self.cluster.apps.remove(app_id)
        after = self.cluster.volumes.status(app_id, "data")
        self.assertEqual([v.volume_id for v in after], [v.volume_id for v in before])
        self.assertEqual({v.state for v in after}, {"retained"})

    def test_sdk_07_stale_expected_revision_conflicts_and_applies_nothing(self) -> None:
        first, second = self.name("s07a"), self.name("s07b")
        self.own_app(first), self.own_app(second)
        revision = self.revision()
        self.cluster.apps.deploy(serve_app(first), expected_revision=revision)
        self.assertEqual(self.revision(), revision + 1)
        with self.assertRaises(ConflictError):
            self.cluster.apps.deploy(serve_app(second), expected_revision=revision)
        with self.assertRaises(NotFoundError):
            self.cluster.apps.get(second)
        self.assertEqual(self.revision(), revision + 1)

    def test_sdk_07_invalid_resource_in_a_batch_commits_nothing(self) -> None:
        good, bad = self.own_app(self.name("s07g")), self.own_app(self.name("s07x"))
        broken = App(bad, pod_spec=PodSpec(IMAGE, env={"X": Secret(self.name("nosuch"))}, command=["sleep", "1"]))
        revision = self.revision()
        with self.assertRaises(ValidationError) as caught:
            self.cluster.deploy(serve_app(good), broken)
        self.assertIn("apps[1]", caught.exception.path or "")
        self.assertEqual(self.revision(), revision)
        for app_id in (good, bad):
            with self.assertRaises(NotFoundError):
                self.cluster.apps.get(app_id)

    def test_sdk_07_concurrent_incompatible_deploys_one_wins(self) -> None:
        names = [self.own_app(self.name("s07c")), self.own_app(self.name("s07d"))]
        revision = self.revision()
        barrier = threading.Barrier(2)

        def submit(app_id: str) -> str:
            with Cluster(ENDPOINT, api_key=API_KEY) as client:
                barrier.wait(timeout=30)
                try:
                    client.apps.deploy(serve_app(app_id), expected_revision=revision)
                    return "ok"
                except ConflictError:
                    return "conflict"

        with ThreadPoolExecutor(2) as pool:
            outcomes = sorted(pool.map(submit, names))
        self.assertEqual(outcomes, ["conflict", "ok"])
        self.assertEqual(self.revision(), revision + 1)

    def test_sdk_09_app_centric_reads(self) -> None:
        app_id = self.name("s09")
        app = serve_app(app_id, "nine", scale=2)
        self.deploy_ready(app)
        got = self.cluster.apps.get(app_id)
        self.assertIsInstance(got, App)
        self.assertEqual(got.id, app_id)
        self.assertTrue(all(isinstance(item, App) for item in self.cluster.apps.list()))
        pods = self.cluster.apps.pods(app_id)
        self.assertEqual(len(pods), 2)
        self.assertEqual({pod.app_id for pod in pods}, {app_id})
        self.assertEqual({pod.kind for pod in pods}, {"app"})
        self.assertFalse(hasattr(got, "pods"))
        with self.cluster.apps.logs(app_id, tail=20) as lines:
            texts = [line.message for line in lines]
        self.assertTrue(any("started-nine" in text for text in texts), texts)
        self.assertEqual({line.app_id for line in self.cluster.apps.logs(app_id, tail=5)}, {app_id})

    def test_sdk_10_wait_ready_tracks_the_intended_generation(self) -> None:
        app_id = self.name("s10")
        self.deploy_ready(serve_app(app_id, "v1"))
        slow = self.cluster.apps.deploy(serve_app(app_id, "v2", startup=10))
        with self.assertRaises(SdkTimeout):
            slow.wait_ready(timeout="2s")  # the new generation is not ready yet: never reports ready early
        status = slow.wait_ready(timeout="3m")
        self.assertEqual(status.state, "ready")
        current = self.cluster.apps.status(app_id)
        self.assertEqual(current.ready_pods, current.desired_pods)
        self.assertEqual({pod.generation for pod in self.cluster.apps.pods(app_id)}, {current.generation})

    def test_sdk_10_a_superseded_generation_cannot_report_ready(self) -> None:
        app_id = self.name("s10s")
        self.deploy_ready(serve_app(app_id, "v1"))
        slow = self.cluster.apps.deploy(serve_app(app_id, "v2", startup=40))
        newer = self.cluster.apps.deploy(serve_app(app_id, "v3"))
        with self.assertRaises(SupersededError):
            slow.wait_ready(timeout="2m")
        self.assertEqual(newer.wait_ready(timeout="3m").state, "ready")

    def test_sdk_10_stopped_and_removed_targets(self) -> None:
        stopped = self.own_app(self.name("s10t"))
        deployment = self.cluster.apps.deploy(serve_app(stopped, "slow", startup=30))
        self.cluster.apps.stop(stopped)
        with self.assertRaises(DeploymentStoppedError):
            deployment.wait_ready(timeout="1m")
        removed = self.own_app(self.name("s10r"))
        deployment = self.cluster.apps.deploy(serve_app(removed, "gone", startup=30))
        self.cluster.apps.remove(removed)
        with self.assertRaises(SupersededError):
            deployment.wait_ready(timeout="1m")

    def test_sdk_16_closing_the_client_does_not_interrupt_a_rollout(self) -> None:
        app_id = self.own_app(self.name("s16"))
        client = Cluster(ENDPOINT, api_key=API_KEY)
        client.apps.deploy(serve_app(app_id, "first")).wait_ready(timeout="3m")
        generation = client.apps.status(app_id).generation
        rollout = client.apps.deploy(serve_app(app_id, "second", startup=8))
        client.close()
        with self.assertRaises(TransportError):
            rollout.status()
        with self.assertRaises(TransportError):
            client.status()

        def converged() -> bool:
            status = self.cluster.apps.status(app_id)
            return status.generation > generation and status.state == "ready" and status.ready_pods == status.desired_pods

        wait_until(converged, 180, "the rollout to finish after the client closed")

    def test_sdk_16_streams_close_safely(self) -> None:
        app_id = self.name("s16s")
        self.deploy_ready(serve_app(app_id, "streams"))
        watch = self.cluster.watch(events=["app.*"])
        outcome: list[object] = []

        def iterate() -> None:
            try:
                outcome.extend(watch)  # blocks until the watch is closed
                outcome.append("ended")
            except Exception as error:  # noqa: BLE001
                outcome.append(error)

        thread = threading.Thread(target=iterate, daemon=True)
        thread.start()
        time.sleep(1.5)
        watch.close()
        thread.join(15)
        self.assertFalse(thread.is_alive(), "close() must end a blocked iteration")
        self.assertEqual(outcome, ["ended"])
        # A following log stream is released when its with-block ends early.
        with self.cluster.apps.logs(app_id, follow=True, tail=1) as lines:
            first = next(lines)
        self.assertEqual(first.app_id, app_id)
        self.assertEqual(self.cluster.status().quorum_available, True)


if __name__ == "__main__":
    unittest.main()
