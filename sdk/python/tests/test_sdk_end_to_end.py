"""T8 `sdk_end_to_end` (plans/1.0.0.md, Tests): every SDK collection against a real cluster.

Runs inside the live check (scripts/live/run.sh, step 9), standard library only:

    NCA_ENDPOINTS=https://10.0.0.1:7400,https://10.0.0.2:7400  NCA_TOKEN=<admin token> \
    NCA_CA=/path/to/ca.pem  PYTHONPATH=sdk/python/src  python3 -m unittest -v tests.test_sdk_end_to_end

Optional: NCA_ROUTE_HOSTS (comma-separated ingress addresses for the route check; default the
endpoint hosts). Without NCA_ENDPOINTS and NCA_TOKEN every test is skipped.

Written from the plan's SDK reference only. The tests run in name order and share one app,
`t8`, which the class creates and deletes. Should-ship features (cells, exec, webhooks,
autoscaling, roles) are cut by removing them from the SDK surface; a missing name is reported
as a skip, never a pass.
"""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from urllib.parse import urlparse

ENDPOINTS = [e.strip() for e in os.environ.get("NCA_ENDPOINTS", "").split(",") if e.strip()]
TOKEN = os.environ.get("NCA_TOKEN", "")
CA = os.environ.get("NCA_CA") or None
APP = "t8"
DOMAIN = "t8.live.test"
SECRET_VALUE = "t8-value-%d" % int(time.time())

try:
    import nabedra_container_apps as nca
except ImportError:  # pragma: no cover - reported by the skip below
    nca = None


def duration_s(text):
    return float(text[:-1]) * {"s": 1, "m": 60}[text[-1]]


def poll(fn, timeout="3m", every=2.0, what="condition"):
    """Calls fn until it returns a truthy value; fails the test at the deadline."""
    deadline = time.monotonic() + duration_s(timeout)
    last_error = None
    while time.monotonic() < deadline:
        try:
            value = fn()
            if value:
                return value
        except nca.ContainerAppsError as e:  # a transient error during a rollout or election
            last_error = e
        time.sleep(every)
    raise AssertionError("timed out waiting for %s (last error: %r)" % (what, last_error))


def state_name(status):
    """An instance or run state as a lowercase string, whatever its Python type."""
    for attr in ("value", "name", "state", "status"):
        inner = getattr(status, attr, None)
        if isinstance(inner, str):
            return inner.lower()
    return str(status).split(".")[-1].lower()


def rev_number(rev):
    if isinstance(rev, int):
        return rev
    for attr in ("revision", "id", "number"):
        value = getattr(rev, attr, None)
        if isinstance(value, int):
            return value
    raise AssertionError("cannot read a revision number from %r" % (rev,))


def collection(owner, name, test):
    value = getattr(owner, name, None)
    if value is None:
        test.skipTest("%s is not in the SDK surface (cut should-ship feature)" % name)
    return value


def t8_blueprint(replicas=1, env_value="1"):
    web = nca.Pod(
        "web",
        "nginx:stable-alpine",
        replicas=replicas,
        ports=[80],
        env={"T8": env_value},
        readiness=nca.HealthCheck.http("/", port=80, interval="2s", timeout="1s", retries=2),
    )
    app = nca.App(
        APP,
        pods=[web],
        routes=[nca.Route("t8", DOMAIN, "web:80", https=False)],
        jobs=[nca.Job("tock", "busybox:stable", command=["sh", "-c", "echo t8-cron"])],
        crons=[nca.Cron("tick", "* * * * *", "tock", concurrency="forbid")],
        secrets={"T8_SECRET": "t8-secret"},
    )
    return nca.Blueprint(apps=[app])


@unittest.skipUnless(ENDPOINTS and TOKEN, "NCA_ENDPOINTS and NCA_TOKEN are not set")
class SdkEndToEnd(unittest.TestCase):
    cluster = None
    first_revision = None

    @classmethod
    def setUpClass(cls):
        if nca is None:
            raise unittest.SkipTest("nabedra_container_apps is not importable")
        credentials = nca.Credentials.from_token(TOKEN, ca=CA)
        cls.cluster = nca.Cluster.connect(ENDPOINTS, credentials)
        cls.cluster.secrets.set("t8-secret", SECRET_VALUE)

    @classmethod
    def tearDownClass(cls):
        if cls.cluster is None:
            return
        for cleanup in (lambda: cls.cluster.apps.delete(APP), lambda: cls.cluster.secrets.delete("t8-secret")):
            try:
                cleanup()
            except nca.ContainerAppsError:
                pass
        cls.cluster.disconnect()

    def app(self):
        return self.cluster.apps.get(APP)

    def pod(self):
        return self.app().pods.get("web")

    def ready_instances(self):
        return [i for i in self.pod().instances() if state_name(i.status) in ("ready", "running")]

    # ── cluster ──────────────────────────────────────────────────────────────────────────

    def test_00_status_and_resources(self):
        status = self.cluster.status()
        self.assertTrue(status.name)
        self.assertGreaterEqual(len(status.voters), 1)
        self.assertIsNotNone(status.leader)
        self.assertIsNotNone(self.cluster.resources())
        self.assertIsInstance(self.cluster.metrics(), dict)

    def test_01_blueprint_round_trip(self):
        bp = t8_blueprint()
        bp.validate()
        data = bp.to_dict()
        json.dumps(data)  # the blueprint JSON is plain JSON
        self.assertEqual(nca.Blueprint.from_dict(data).to_dict(), data)
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "bp.json")
            bp.save(path)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), data)
            self.assertEqual(nca.Blueprint.load(path).to_dict(), data)
        self.assertNotIn(SECRET_VALUE, json.dumps(data))

    def test_02_plan_changes_nothing_then_apply(self):
        before = rev_number(self.cluster.status().revision)
        plan = self.cluster.plan(t8_blueprint())
        self.assertTrue(any(c.name == APP or APP in str(c.name) for c in plan.changes))
        self.assertEqual(rev_number(self.cluster.status().revision), before)
        rev = self.cluster.apply(t8_blueprint())
        type(self).first_revision = rev_number(rev)
        self.assertGreater(self.first_revision, before)
        # Identical apply adds no revision (B05).
        self.assertEqual(rev_number(self.cluster.apply(t8_blueprint())), self.first_revision)

    def test_03_wait_ready(self):
        self.cluster.wait_ready(timeout="5m")
        poll(lambda: len(self.ready_instances()) == 1, "3m", what="t8/web ready")
        status = self.app().status()
        self.assertIsNotNone(status)
        exported = json.dumps(self.cluster.blueprint.get().to_dict())
        self.assertIn(APP, exported)
        self.assertNotIn(SECRET_VALUE, exported)

    def test_04_scale(self):
        self.pod().scale(2)
        poll(lambda: len(self.ready_instances()) == 2, "3m", what="t8/web scaled to 2")
        instances = self.pod().instances()
        self.assertEqual(sorted(i.name for i in instances), ["web-0", "web-1"])
        for i in instances:
            self.assertTrue(i.machine_id)
            self.assertTrue(i.ip)
            self.assertTrue(i.image_digest)

    def test_05_logs(self):
        instance = self.ready_instances()[0]
        lines = []
        for line in instance.logs(follow=False):
            lines.append(line)
            if len(lines) >= 200:
                break
        self.assertTrue(any("nginx" in l or "start" in l for l in lines), lines[:10])

    def test_06_exec_and_secret_in_env(self):
        instance = self.ready_instances()[0]
        if not hasattr(instance, "exec"):
            self.skipTest("exec is not in the SDK surface (cut should-ship feature)")
        result = instance.exec(["printenv", "T8_SECRET"])
        code = getattr(result, "exit_code", getattr(result, "code", 0))
        out = getattr(result, "stdout", result)
        if isinstance(out, bytes):
            out = out.decode()
        self.assertEqual(code, 0)
        self.assertEqual(str(out).strip(), SECRET_VALUE)

    def test_07_route(self):
        routes = self.app().routes.list()
        self.assertIn("t8", [r.name for r in routes])
        hosts = [h for h in os.environ.get("NCA_ROUTE_HOSTS", "").split(",") if h] or [
            urlparse(e if "://" in e else "https://" + e).hostname for e in ENDPOINTS
        ]

        def answers():
            req = urllib.request.Request("http://%s/" % hosts[0], headers={"Host": DOMAIN})
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status == 200 and b"nginx" in resp.read().lower()

        poll(answers, "2m", what="route %s via %s" % (DOMAIN, hosts[0]))

    def test_08_secrets(self):
        names = [getattr(s, "name", s) for s in self.cluster.secrets.list()]
        self.assertIn("t8-secret", names)
        self.assertNotIn(SECRET_VALUE, repr(list(self.cluster.secrets.list())))
        self.cluster.secrets.rotate("t8-secret", SECRET_VALUE)  # same value, new version
        with self.assertRaises(nca.NotFoundError):
            self.cluster.secrets.delete("t8-no-such-secret")

    def test_09_job(self):
        jobs = self.app().jobs
        run = jobs.create(nca.Job("once", "busybox:stable", command=["sh", "-c", "echo t8-job"]))
        run.wait(timeout="3m")
        self.assertIn(state_name(run.status()), ("completed", "succeeded"))
        self.assertIn("t8-job", "".join(run.logs()))
        self.assertEqual([entry.id for entry in jobs.list()].count(run.id), 1)
        self.assertEqual(state_name(jobs.get(run.id)), state_name(run))

    def test_10_cron(self):
        crons = self.app().crons
        crons.pause("tick")
        crons.resume("tick")
        crons.run("tick")

        def ran():
            return [r for r in crons.history("tick") if state_name(r.status()) in ("completed", "succeeded")]

        poll(ran, "4m", every=5, what="a completed run of cron tick")

    def test_11_watch(self):
        events = list(self.cluster.events.list())
        cursor = events[-1].cursor if events else None
        seen = []

        def consume():
            for event in self.cluster.watch(cursor=cursor):
                seen.append(event)
                return

        thread = threading.Thread(target=consume, daemon=True)
        thread.start()
        self.pod().scale(1)  # commits events the watcher must see
        thread.join(120)
        self.assertTrue(seen, "watch yielded no event within 120 s")
        self.assertTrue(seen[0].type)
        if cursor is not None:
            self.assertGreater(seen[0].cursor, cursor)

    def test_12_history_and_rollback(self):
        self.assertIsNotNone(self.first_revision, "apply did not run")
        second = rev_number(self.cluster.apply(t8_blueprint(replicas=1, env_value="2")))
        self.assertGreater(second, self.first_revision)
        with self.assertRaises(nca.ConflictError):  # G20: expected_revision is checked
            self.cluster.apply(t8_blueprint(env_value="3"), expected_revision=self.first_revision)
        history = [rev_number(r) for r in self.cluster.blueprint.history()]
        self.assertIn(self.first_revision, history)
        self.assertIn(second, history)
        third = rev_number(self.cluster.blueprint.rollback(self.first_revision, expected_revision=second))
        self.assertGreater(third, second)  # rollback commits a new revision (B07)
        current = self.cluster.blueprint.get().to_dict()
        t8 = [a for a in current["apps"] if a["name"] == APP][0]
        self.assertEqual(t8["pods"][0]["env"], {"T8": "1"})
        self.assertIsNotNone(self.cluster.blueprint.diff(second))
        self.pod().rollback()  # pod-level rollback to the previous revision

    def test_13_every_collection_lists(self):
        for name in ("blueprint", "machines", "apps", "pods", "registries", "connections", "routes",
                     "volumes", "jobs", "crons", "events", "secrets", "tokens"):
            with self.subTest(collection=name):
                self.assertIsNotNone(getattr(self.cluster, name))
        for name in ("machines", "apps", "pods", "registries", "connections", "volumes", "events",
                     "secrets", "tokens"):
            with self.subTest(list=name):
                list(getattr(self.cluster, name).list())
        machines = list(self.cluster.machines.list())
        self.assertGreaterEqual(len(machines), 3)
        self.assertEqual(self.cluster.machines.get(machines[0].id).id, machines[0].id)
        self.assertIsNotNone(machines[0].status)
        self.assertIn(APP, [a.name for a in self.cluster.apps.list()])
        self.assertTrue(any(getattr(p, "name", "") == "web" for p in self.cluster.pods.list()))
        image = self.cluster.images.resolve(nca.Image("busybox:stable"))
        self.assertTrue(getattr(image, "digest", None))

    def test_14_should_ship_collections(self):
        for name in ("cells", "webhooks", "autoscaling", "roles"):
            with self.subTest(collection=name):
                coll = getattr(self.cluster, name, None)
                if coll is None:
                    self.skipTest("%s cut" % name)
                list(coll.list())

    def test_15_tokens_and_errors(self):
        token = self.cluster.tokens.create("read", expires_in="15m")
        ids = [t.id for t in self.cluster.tokens.list()]
        self.assertIn(token.id, ids)
        value = getattr(token, "secret", None) or getattr(token, "token", None) or getattr(token, "value", None)
        self.assertTrue(value, "Token carries no secret value")
        reader = nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(value, ca=CA))
        reader.status()
        with self.assertRaises(nca.ForbiddenError):  # a read token on a write
            reader.secrets.set("t8-forbidden", "x")
        self.cluster.tokens.revoke(token.id)
        with self.assertRaises(nca.AuthenticationError):  # revoked
            nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(value, ca=CA)).status()
        with self.assertRaises(nca.NotFoundError):
            self.cluster.apps.get("t8-no-such-app").status()
        self.assertTrue(issubclass(nca.ConflictError, nca.ContainerAppsError))

    def test_16_volumes_connections(self):
        self.cluster.connections.create(nca.Connection(APP, f"{APP}/web", ports=[80]))
        ids = [getattr(c, "name", None) or getattr(c, "id", None) for c in self.cluster.connections.list()]
        self.assertIn("t8->t8/web", ids)
        self.cluster.connections.delete("t8->t8/web")
        self.assertIsNotNone(list(self.app().volumes.list()))


if __name__ == "__main__":
    unittest.main(verbosity=2)
