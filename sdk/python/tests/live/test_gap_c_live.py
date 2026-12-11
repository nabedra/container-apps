"""Live checks of the Python SDK's launch-blocker records that need a real cluster and the harness of
``scripts/live/sdk`` (part 1: deploy semantics, PYCOR-034 to PYCOR-038).

Each test is named after its record id and says which criterion of the record it shows. Every test
skips without a cluster (``NCA_ENDPOINT``/``NCA_API_KEY``) and without the harness piece it needs
(``tests/live/harness.py``). Counts of the records (20 identical redeploys, 10 rounds of two clients, ...)
are run in full with ``NCA_FULL=1`` and with a smaller count otherwise (decision 58c); the test says
which.
"""

from __future__ import annotations

import json
import threading
import time
import unittest
import uuid

import nabedra_container_apps as nca
from nabedra_container_apps import (
    App, Cluster, Connection, ContainerAppsError, Cron, PodSpec, Route, Secret, Volume,
)

from . import harness
from .harness import ProxyCase, count
from .support import API_KEY, ENDPOINT, IMAGE, LiveCase, serve_app, serve_spec, wait_until


def crash_spec(text: str = "boom") -> PodSpec:
    """A pod whose container exits at once, every time."""
    return PodSpec(IMAGE, port=8080, cpu=0.05, memory="32Mi", health="/", command=["sh", "-c", f"echo {text}; exit 1"])


class Snapshot:
    """What a refused write must not change: the app list, the revision and the history and pod ids of some apps."""

    def __init__(self, cluster: Cluster, watch: tuple[str, ...] = ()) -> None:
        self.apps = sorted(a.id for a in cluster.apps.list())
        self.revision = cluster.status().revision
        self.history = {a: [r.id for r in cluster.apps.history(a)] for a in watch}
        self.pods = {a: sorted(p.id for p in cluster.apps.pods(a)) for a in watch}

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Snapshot) and vars(self) == vars(other)

    def __repr__(self) -> str:
        return f"Snapshot({vars(self)})"


# ---- PYCOR-034 ------------------------------------------------------------------------------------------------------------------

class TestWaitReady034(LiveCase):
    """The six live cases of PYCOR-034 and its negative control, on three machines."""

    def test_pycor_034_case_1_a_healthy_three_pod_app_is_ready_with_three_ready_pods(self) -> None:
        app_id = self.own_app(self.name("w1"))
        deployment = self.cluster.apps.deploy(serve_app(app_id, "v1", scale=3))
        status = deployment.wait_ready(timeout="5m")
        self.assertEqual(status.state, "ready")
        self.assertEqual([(a.app_id, a.ready_pods, a.desired_pods) for a in status.apps], [(app_id, 3, 3)])
        self.assertEqual(deployment.status().state, "ready")

    def test_pycor_034_case_2_a_crash_looping_v2_fails_while_v1_keeps_serving_and_never_reports_ready(self) -> None:
        app_id = self.own_app(self.name("w2"))
        v1 = self.cluster.apps.deploy(serve_app(app_id, "v1", scale=2))
        v1.wait_ready(timeout="5m")
        served = sorted(p.id for p in self.cluster.apps.pods(app_id) if p.ready)
        v2 = self.cluster.apps.deploy(App(app_id, pod_spec=crash_spec(), scale=2))
        states: list[str] = []
        began = time.monotonic()

        def failed() -> bool:
            states.append(v2.status().state)
            return states[-1] in ("failed", "ready", "superseded")

        wait_until(failed, 600, "the crash-looping generation to fail", every=3.0)
        self.assertNotIn("ready", states, f"state timeline of v2: {states}")
        self.assertEqual(states[-1], "failed", f"state timeline of v2: {states}")
        with self.assertRaises(nca.DeploymentFailedError):
            v2.wait_ready(timeout="2m")
        self.assertEqual(v2.status().state, "failed", "a failed generation never reports ready on a later call")
        now = [p for p in self.cluster.apps.pods(app_id) if p.ready]
        self.assertTrue(now, "v1 pods keep serving")
        self.assertTrue(set(p.id for p in now) & set(served), "the serving pods are v1's")
        self.assertLess(time.monotonic() - began, 600)

    def test_pycor_034_case_3_superseded_by_v3_and_the_negative_control_of_a_poll_of_app_status(self) -> None:
        app_id = self.own_app(self.name("w3"))
        self.cluster.apps.deploy(serve_app(app_id, "v1")).wait_ready(timeout="5m")
        v2 = self.cluster.apps.deploy(serve_app(app_id, "v2", startup=30))
        v3 = self.cluster.apps.deploy(serve_app(app_id, "v3"))
        with self.assertRaises(nca.SupersededError):
            v2.wait_ready(timeout="3m")
        self.assertEqual(v3.wait_ready(timeout="5m").state, "ready")
        self.assertEqual(v2.status().state, "superseded")
        with self.assertRaises(nca.SupersededError):
            v2.wait_ready(timeout="30s")
        # negative control: a wait that polls the app's current state (what the record forbids) says ready for v2
        naive = self.cluster.apps.status(app_id).state
        self.assertEqual(naive, "ready", "the naive poll of apps.status() reads ready although v2 was superseded: the check is not vacuous")
        self.assertNotEqual(v2.status().state, "ready")

    def test_pycor_034_case_4_stop_during_a_wait_raises_stopped_and_status_is_stopped(self) -> None:
        app_id = self.own_app(self.name("w4"))
        deployment = self.cluster.apps.deploy(serve_app(app_id, "slow", startup=60))
        threading.Timer(4.0, lambda: Cluster(ENDPOINT, api_key=API_KEY).apps.stop(app_id)).start()
        with self.assertRaises(nca.DeploymentStoppedError):
            deployment.wait_ready(timeout="3m")
        self.assertEqual(deployment.status().state, "stopped")
        self.assertTrue(self.cluster.apps.status(app_id).stopped)

    def test_pycor_034_case_5_a_batch_with_a_crash_looping_app_fails_naming_it_and_the_good_app_alone_is_ready(self) -> None:
        good, bad, third = (self.own_app(self.name(n)) for n in ("w5g", "w5b", "w5t"))
        batch = self.cluster.deploy(serve_app(good, "good"), App(bad, pod_spec=crash_spec()))
        with self.assertRaises(nca.DeploymentFailedError) as raised:
            batch.wait_ready(timeout="10m")
        detail = str(raised.exception).split(") failed:", 1)[1]  # the head lists the ids of the batch; what failed follows it
        self.assertIn(bad, detail)
        self.assertNotIn(good, detail)
        # the crash-looping app stays in the cluster; the good app alone, with an unrelated crash-looping app, is ready
        self.cluster.apps.deploy(App(third, pod_spec=crash_spec("third")))
        alone = self.cluster.deploy(serve_app(good, "good"))
        self.assertEqual(alone.action, "unchanged")
        self.assertEqual(alone.wait_ready(timeout="3m").state, "ready")

    def test_pycor_034_case_6_an_identical_redeploy_during_a_rollout_follows_the_generation_in_progress(self) -> None:
        app_id = self.own_app(self.name("w6"))
        self.cluster.apps.deploy(serve_app(app_id, "v1")).wait_ready(timeout="5m")
        first = self.cluster.apps.deploy(serve_app(app_id, "v2", startup=40))
        again = self.cluster.apps.deploy(serve_app(app_id, "v2", startup=40))
        self.assertEqual(again.action, "unchanged")
        self.assertEqual(again.changes, [])
        status = again.wait_ready(timeout="5m")
        self.assertEqual(status.state, "ready")
        self.assertEqual(first.status().state, "ready", "the same generation")
        self.assertEqual(self.cluster.apps.status(app_id).generation, status.apps[0].generation)


# ---- PYCOR-035 ------------------------------------------------------------------------------------------------------------------

class TestNoOp035(LiveCase):
    def base(self, app_id: str, *, memory: str = "1Gi", env: dict[str, str] | None = None, labels: dict[str, str] | None = None,
             routes: list[str] | None = None, explicit_scale: bool = False, command_tail: tuple[str, ...] = ("a", "b")) -> App:
        pod = PodSpec(IMAGE, port=8080, cpu=0.05, memory=memory, health="/", env=env or {"A": "1", "B": "2"},
                      command=["sh", "-c", "mkdir -p /www && echo ok > /www/index.html && exec httpd -f -p 8080 -h /www", *command_tail])
        kw = {"scale": 1} if explicit_scale else {}
        return App(app_id, pod_spec=pod, labels=labels or {"x": "1", "y": "2"},
                   routes=[Route(h, https=False) for h in (routes or [f"a.{app_id}.live.test", f"b.{app_id}.live.test"])], **kw)

    def test_pycor_035_twenty_identical_and_twenty_spelling_variant_redeploys_change_nothing_and_a_reordered_command_does(self) -> None:
        app_id = self.own_app(self.name("n35"))
        hosts = [f"a.{app_id}.live.test", f"b.{app_id}.live.test"]
        created = self.cluster.apps.deploy(self.base(app_id))
        self.assertEqual(created.action, "created")
        self.cluster.apps.deploy(self.base(app_id)).wait_ready(timeout="5m")
        revision = self.revision()
        history = [r.id for r in self.cluster.apps.history(app_id)]
        generation = self.cluster.apps.status(app_id).generation
        pods = sorted(p.id for p in self.cluster.apps.pods(app_id))

        def unchanged(app: App, label: str) -> None:
            deployment = self.cluster.apps.deploy(app)
            self.assertEqual((deployment.action, deployment.changes), ("unchanged", []), label)
            self.assertEqual(deployment.revision, revision, label)

        runs = 0
        for index in range(count(20, 20)):
            unchanged(self.base(app_id), f"identical {index}")
            runs += 1
        variants = []
        for memory in ("1Gi", "1024Mi"):
            for env in ({"A": "1", "B": "2"}, {"B": "2", "A": "1"}):
                for labels in ({"x": "1", "y": "2"}, {"y": "2", "x": "1"}):
                    for order in (hosts, hosts[::-1]):
                        for explicit in (False, True):
                            variants.append(self.base(app_id, memory=memory, env=env, labels=labels, routes=order, explicit_scale=explicit))
        for index, variant in enumerate(variants[:count(20, 20)]):
            unchanged(variant, f"variant {index}")
            runs += 1
        # the same spellings as raw JSON documents with the keys of every object in the opposite order
        document = json.loads(json.dumps(self.base(app_id).to_dict()))

        def reverse(value):  # type: ignore[no-untyped-def]
            if isinstance(value, dict):
                return {k: reverse(v) for k, v in reversed(list(value.items()))}
            return [reverse(v) for v in value] if isinstance(value, list) else value

        from .test_gap_a_live import raw_request
        status, _, answer = raw_request("PUT", f"/v2/apps/{app_id}", body=reverse(document))
        self.assertEqual((status, answer.get("action")), (200, "unchanged"), answer)
        # an app read back and deployed again
        unchanged(self.cluster.apps.get(app_id), "apps.get result")
        self.assertEqual(self.revision(), revision)
        self.assertEqual([r.id for r in self.cluster.apps.history(app_id)], history)
        self.assertEqual(self.cluster.apps.status(app_id).generation, generation)
        self.assertEqual(sorted(p.id for p in self.cluster.apps.pods(app_id)), pods)
        # a meaningful order is not a spelling: the argv tail reordered is an update
        reordered = self.cluster.apps.deploy(self.base(app_id, command_tail=("b", "a")))
        self.assertEqual(reordered.action, "updated")
        self.assertGreater(reordered.revision, revision)
        self.assertGreater(runs, 39)

    def test_pycor_035_negative_control_a_body_with_a_random_nonce_makes_every_redeploy_an_update(self) -> None:
        app_id = self.own_app(self.name("n35x"))
        self.cluster.apps.deploy(self.base(app_id))
        actions = [self.cluster.apps.deploy(self.base(app_id, env={"A": "1", "NONCE": uuid.uuid4().hex})).action for _ in range(3)]
        self.assertEqual(actions, ["updated"] * 3, "the no-op checks above would fail on such a build")

    def test_pycor_035_eight_clients_deploying_the_same_new_app_at_once_commit_once(self) -> None:
        control = self.own_app(self.name("n35k"))
        self.cluster.apps.deploy(serve_app(control, "c")).wait_ready(timeout="5m")
        one_rollout = self.cluster.apps.status(control).generation
        for round_ in range(count(5, 3)):
            app_id = self.own_app(self.name(f"n35r{round_}"))
            barrier = threading.Barrier(8)
            actions: list[str] = []
            errors: list[BaseException] = []

            def run() -> None:
                try:
                    with Cluster(ENDPOINT, api_key=API_KEY, timeout="30s") as client:
                        barrier.wait(timeout=30)
                        actions.append(client.apps.deploy(serve_app(app_id, "c")).action)
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            threads = [threading.Thread(target=run) for _ in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
            self.assertEqual(errors, [])
            self.assertEqual(sorted(actions), ["created"] + ["unchanged"] * 7, f"round {round_}")
            self.assertEqual(len(self.cluster.apps.history(app_id)), 1)
            self.cluster.apps.deploy(serve_app(app_id, "c")).wait_ready(timeout="5m")
            self.assertEqual(self.cluster.apps.status(app_id).generation, one_rollout, "one rollout, as one client alone makes")


# ---- PYCOR-036 ------------------------------------------------------------------------------------------------------------------

class TestImagePins036(ProxyCase):
    """The registry sequence of PYCOR-036: three different images ``live/pin:v1..v3`` and the tag ``latest`` moved by the test."""

    def spec(self, image: str) -> PodSpec:
        return PodSpec(image, port=8080, cpu=0.05, memory="32Mi", health="/",
                       command=["sh", "-c", "mkdir -p /www && cp /marker /www/index.html && exec httpd -f -p 8080 -h /www"])

    def images_of(self, app_id: str) -> set[str]:
        return {p.image for p in self.cluster.apps.pods(app_id) if p.ready}

    def wait_image(self, app_id: str, digest: str, count_: int = 1) -> None:
        def check() -> bool:
            pods = [p for p in self.cluster.apps.pods(app_id) if p.status not in ("stopped", "stopping")]
            return len(pods) == count_ and all(p.ready and digest in p.image for p in pods)

        wait_until(check, 300, f"{count_} pod(s) running {digest[:19]}", every=2.0)

    def test_pycor_036_a_tag_pins_moves_only_on_refresh_and_a_rollback_runs_the_historical_digest(self) -> None:
        reg = harness.REGISTRY
        if not reg:
            self.skipTest("NCA_LIVE_REGISTRY is not set")
        tag = f"{reg}/live/pin:latest"
        d1 = harness.registry_retag("live/pin", "v1", "latest")
        app_id = self.own_app(self.name("p36"))
        first = self.cluster.apps.deploy(App(app_id, pod_spec=self.spec(tag)))
        self.assertEqual(first.action, "created")
        first.wait_ready(timeout="5m")
        self.wait_image(app_id, d1)
        self.assertEqual(list(self.cluster.apps.history(app_id)[-1].resolved_images.values()), [f"{reg}/live/pin@{d1}"])
        pods_before = sorted(p.id for p in self.cluster.apps.pods(app_id))
        revision = self.revision()

        d2 = harness.registry_retag("live/pin", "v2", "latest")
        self.assertNotEqual(d1, d2)
        same = self.cluster.apps.deploy(App(app_id, pod_spec=self.spec(tag)))
        self.assertEqual((same.action, same.revision), ("unchanged", revision))
        self.assertEqual(sorted(p.id for p in self.cluster.apps.pods(app_id)), pods_before)
        self.assertTrue(all(d1 in p.image for p in self.cluster.apps.pods(app_id)))

        refreshed = self.cluster.apps.deploy(App(app_id, pod_spec=self.spec(tag)), refresh_images=True)
        self.assertEqual(refreshed.action, "updated", "the control: a refresh after the tag moved is an update (a build that always refreshes fails the step above)")
        refreshed.wait_ready(timeout="5m")
        self.wait_image(app_id, d2)
        again = self.cluster.apps.deploy(App(app_id, pod_spec=self.spec(tag)), refresh_images=True)
        self.assertEqual(again.action, "unchanged")

        d3 = harness.registry_retag("live/pin", "v3", "latest")
        rolled = self.cluster.apps.rollback(app_id, first.revision)
        rolled.wait_ready(timeout="5m")
        self.wait_image(app_id, d1)
        self.assertEqual(self.cluster.images.resolve(tag), f"{reg}/live/pin@{d3}")

    def test_pycor_036_a_missing_tag_a_private_image_without_a_login_and_an_unreachable_registry_are_refused_with_the_path(self) -> None:
        reg, private = harness.REGISTRY, harness.PRIVATE_REGISTRY
        if not reg or not private:
            self.skipTest("NCA_LIVE_REGISTRY and NCA_LIVE_PRIVATE_REGISTRY are not set")
        host = reg.split(":")[0]
        user, password = harness_env("NCA_LIVE_PRIVATE_USER"), harness_env("NCA_LIVE_PRIVATE_PASSWORD")
        good = self.own_app(self.name("p36g"))
        self.cluster.apps.deploy(serve_app(good, "g"))
        revision = self.revision()
        cases = {"a missing tag": f"{reg}/live/pin:no-such-tag", "a private image without a login": f"{private}/live/pin:v1",
                 "an unreachable registry": f"{host}:5999/live/pin:v1"}
        for label, image in cases.items():
            with self.subTest(label):
                proxy, client = self.through()
                with self.assertRaises(nca.ValidationError) as raised:
                    client.apps.deploy(App(self.name("p36x"), pod_spec=self.spec(image)))
                self.assertEqual(type(raised.exception), nca.ValidationError, "the exact class")
                self.assertEqual(raised.exception.path, "pod_spec.image")
                self.assertTrue(raised.exception.request_id)
                self.assertEqual(proxy.count("PUT", r"^/v2/apps/"), 1, "not retried")
                with self.assertRaises(nca.ValidationError) as batch:
                    client.deploy(serve_app(self.name("p36a"), "a"), App(self.name("p36b"), pod_spec=self.spec(image)))
                self.assertEqual(batch.exception.path, "apps[1].pod_spec.image")
                with self.assertRaises(nca.ValidationError) as resolved:
                    client.images.resolve(image)
                self.assertEqual(type(resolved.exception), nca.ValidationError)
                self.assertEqual(self.revision(), revision)
        # with the login the private image deploys (what "without a login" lacked)
        self.cluster.registries.set(private, username=user, password=password)
        self.addCleanup(self.cluster.registries.remove, private)
        private_app = self.own_app(self.name("p36p"))
        self.cluster.apps.deploy(App(private_app, pod_spec=self.spec(f"{private}/live/pin:v1"))).wait_ready(timeout="5m")


def harness_env(name: str) -> str:
    import os

    value = os.environ.get(name, "")
    if not value:
        raise unittest.SkipTest(f"{name} is not set")
    return value


# ---- PYCOR-037 ------------------------------------------------------------------------------------------------------------------

class TestUpsertOnly037(ProxyCase):
    def test_pycor_037_deploy_upserts_remove_deletes_only_what_it_names_and_a_referenced_app_is_a_conflict(self) -> None:
        private, user, password = harness.PRIVATE_REGISTRY, harness_env("NCA_LIVE_PRIVATE_USER"), harness_env("NCA_LIVE_PRIVATE_PASSWORD")
        a, b, c = (self.own_app(self.name(n)) for n in ("u37a", "u37b", "u37c"))
        secret = self.own_secret(self.name("u37s"))
        volume = Volume("state", type="persistent", size="16Mi", retain=True)
        app_a = App(a, pod_spec=serve_spec("a"), volumes={"/data": volume})
        self.cluster.deploy(app_a, serve_app(b, "b"), serve_app(c, "c")).wait_ready(timeout="5m")
        self.cluster.secrets.set(secret, "v")
        self.cluster.registries.set(private, username=user, password=password)
        self.addCleanup(self.cluster.registries.remove, private)
        connection = Connection(a, b)
        self.cluster.connections.deploy(connection)
        self.addCleanup(self.cluster.connections.remove, connection.id)

        def snapshot() -> dict[str, object]:
            return {"b": self.cluster.apps.get(b).to_dict(), "c": self.cluster.apps.get(c).to_dict(),
                    "connections": [x.to_dict() for x in self.cluster.connections.list()],
                    "secrets": sorted(s.name for s in self.cluster.secrets.list()),
                    "registries": sorted(r.host for r in self.cluster.registries.list())}

        before = snapshot()
        self.cluster.apps.deploy(App(a, pod_spec=serve_spec("a"), volumes={"/data": volume}, labels={"changed": "yes"}))
        self.assertEqual(snapshot(), before, "deploying a changed A leaves B, C, the connection, the secret and the registry alone")
        # negative control: the same comparison does notice a prune (here C removed explicitly)
        self.cluster.apps.remove(c)
        self.assertNotEqual(snapshot(), before, "the snapshot check is not vacuous: a build that prunes would fail it")
        self.assertEqual({x.id for x in self.cluster.apps.list()} & {a, b, c}, {a, b})
        self.assertEqual(self.cluster.apps.get(b).to_dict(), before["b"])
        # A is referenced by the connection: one request, no retry, nothing removed
        proxy, client = self.through()
        revision = self.revision()
        with self.assertRaises(nca.ConflictError) as raised:
            client.apps.remove(a)
        self.assertEqual(type(raised.exception), nca.ConflictError)
        self.assertEqual(proxy.count("DELETE", rf"^/v2/apps/{a}$"), 1)
        self.assertEqual(self.revision(), revision)
        self.assertIn(a, [x.id for x in self.cluster.apps.list()])
        self.cluster.connections.remove(connection.id)
        cron_id = self.own_cron(self.name("u37cr"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=PodSpec(IMAGE, command=["sh", "-c", "true"], cpu=0.05, memory="32Mi"), app_id=a))
        with self.assertRaises(nca.ConflictError):
            self.cluster.apps.remove(a)
        self.cluster.crons.remove(cron_id)
        self.assertIsNone(self.cluster.apps.remove(a))
        self.assertNotIn(a, [x.id for x in self.cluster.apps.list()])
        retained = self.cluster.volumes.status(a, "state")
        self.assertEqual([v.slot for v in retained], [0], "the retained volume outlives the app")
        self.assertEqual(self.cluster.apps.get(b).to_dict(), before["b"])
        revision = self.revision()
        self.assertIsNone(self.cluster.apps.remove(a), "a second remove is idempotent")
        self.assertIsNone(self.cluster.registries.remove("no-such-registry.example.test"))
        self.assertEqual(self.revision(), revision)
        self.assertIn(secret, [s.name for s in self.cluster.secrets.list()])


# ---- PYCOR-038 ------------------------------------------------------------------------------------------------------------------

class TestRejectedBatch038(LiveCase):
    def test_pycor_038_six_defect_kinds_in_the_second_app_of_a_batch_of_three_commit_nothing(self) -> None:
        existing = self.own_app(self.name("b38e"))
        self.cluster.apps.deploy(serve_app(existing, "e", host=f"{existing}.live.test")).wait_ready(timeout="5m")
        taken_host = f"{existing}.live.test"
        big_handler = nca.Handler("app.deployed", pod_spec=PodSpec(IMAGE, cpu=512, memory="4Ti"))
        kinds = {
            "a missing secret": lambda i: App(i, pod_spec=PodSpec(IMAGE, memory="32Mi", env={"X": Secret(self.name("nosecret"))})),
            "a route already in use": lambda i: App(i, pod_spec=serve_spec("r"), routes=[Route(taken_host, https=False)]),
            "an unresolvable image": lambda i: App(i, pod_spec=PodSpec(f"{harness.REGISTRY or '127.0.0.1:5999'}/live/pin:no-such-tag", memory="32Mi")),
            "a handler that does not fit": lambda i: App(i, pod_spec=serve_spec("h"), handlers=[big_handler]),
            "an environment entry over 128 KiB": lambda i: App(i, pod_spec=PodSpec(IMAGE, memory="32Mi", env={"BIG": "x" * (129 * 1024)})),
        }
        before = Snapshot(self.cluster, (existing,))
        for label, make in kinds.items():
            with self.subTest(label):
                first, second, third = (self.name(f"b38{n}") for n in "abc")
                with self.assertRaises(ContainerAppsError) as raised:
                    self.cluster.deploy(serve_app(first, "1"), make(second), serve_app(third, "3"))
                text = f"{raised.exception} {getattr(raised.exception, 'path', '')}"
                self.assertTrue(second in text or "apps[1]" in text, f"names the offending app: {text!r}")
                self.assertFalse(isinstance(raised.exception, (nca.TransportError, nca.UnavailableError)), repr(raised.exception))
                self.assertEqual(Snapshot(self.cluster, (existing,)), before)
        with self.subTest("a stale expected_revision"):
            stale = self.revision() - 1
            first, second, third = (self.name(f"b38{n}") for n in "abc")
            with self.assertRaises(nca.ConflictError):
                self.cluster.deploy(serve_app(first, "1"), serve_app(second, "2"), serve_app(third, "3"), expected_revision=stale)
            self.assertEqual(Snapshot(self.cluster, (existing,)), before)
        with self.subTest("negative control"):
            # three separate requests leave a partial result, and the snapshot comparison sees it
            first, second = self.own_app(self.name("b38p")), self.name("b38q")
            self.cluster.apps.deploy(serve_app(first, "1"))
            with self.assertRaises(ContainerAppsError):
                self.cluster.apps.deploy(kinds["a missing secret"](second))
            self.assertNotEqual(Snapshot(self.cluster, (existing,)), before)

    def test_pycor_038_rounds_of_two_clients_with_the_same_expected_revision_commit_exactly_one_batch(self) -> None:
        for round_ in range(count(10, 4)):
            ids = [self.own_app(self.name(f"b38r{round_}{n}")) for n in "ab"]
            revision = self.revision()
            barrier = threading.Barrier(2)
            outcomes: dict[str, object] = {}

            def run(tag: str) -> None:
                with Cluster(ENDPOINT, api_key=API_KEY, timeout="30s") as client:
                    barrier.wait(timeout=30)
                    try:
                        outcomes[tag] = client.deploy(*(serve_app(i, tag) for i in ids), expected_revision=revision)
                    except ContainerAppsError as error:
                        outcomes[tag] = error

            threads = [threading.Thread(target=run, args=(t,)) for t in ("x", "y")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            won = [t for t, o in outcomes.items() if isinstance(o, nca.Deployment)]
            lost = [o for o in outcomes.values() if isinstance(o, ContainerAppsError)]
            self.assertEqual((len(won), len(lost)), (1, 1), f"round {round_}: {outcomes}")
            self.assertIsInstance(lost[0], nca.ConflictError)
            present = {i: self.cluster.apps.get(i).pod_spec.command[2].split("echo ")[1].split()[0] for i in ids}
            self.assertEqual(len(set(present.values())), 1, f"all apps from one batch: {present}")
            self.assertEqual(set(present.values()) - {"'x'", "x", "'y'", "y"}, set())
            self.assertEqual([len(self.cluster.apps.history(i)) for i in ids], [1, 1])
            for app_id in ids:
                self.cluster.apps.remove(app_id)


if __name__ == "__main__":
    unittest.main()
