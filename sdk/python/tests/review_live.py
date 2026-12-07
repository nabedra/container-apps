"""Focused SDK rubric checks against the provisioned three-voter fleet."""

import base64
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import random
import socket
import ssl
import shutil
import subprocess
import sys
import tempfile
import time
import tracemalloc
import unittest
import uuid
from unittest.mock import patch
from urllib.parse import urlsplit

import nabedra_container_apps as nca

from .review_wire import Reply, certificates, emit, endpoint, unicode_bytes, unicode_corpus


ENDPOINTS = os.environ.get("NCA_ENDPOINTS", "").split(",")
TOKEN = os.environ.get("NCA_TOKEN")
CA = os.environ.get("NCA_CA")
PREFIX = os.environ.get("NCA_REVIEW_PREFIX")


def describe_difference(expected, actual, path="$"):
    """Localize the first JSON difference without including field values."""
    if type(expected) is not type(actual):
        return f"{path}: {type(expected).__name__} and {type(actual).__name__}"
    if isinstance(expected, dict):
        if expected.keys() != actual.keys():
            return f"{path}: field counts {len(expected)} and {len(actual)}"
        for key in expected:
            if expected[key] != actual[key]:
                return describe_difference(expected[key], actual[key], f"{path}.{key}")
    elif isinstance(expected, list):
        if len(expected) != len(actual):
            return f"{path}: list lengths {len(expected)} and {len(actual)}"
        for index, (left, right) in enumerate(zip(expected, actual)):
            if left != right:
                return describe_difference(left, right, f"{path}[{index}]")
    elif isinstance(expected, (str, bytes)):
        return f"{path}: differing {type(expected).__name__} of lengths {len(expected)} and {len(actual)}"
    return f"{path}: differing {type(expected).__name__}"


@unittest.skipUnless(PREFIX and TOKEN and CA and len(ENDPOINTS) == 3, "requires the isolated live fleet")
class LiveReview(unittest.TestCase):
    def setUp(self):
        self.credentials = nca.Credentials.from_token(TOKEN, ca=CA)
        self.cluster = self.connect(ENDPOINTS)

    def connect(self, endpoints):
        cluster = nca.Cluster.connect(endpoints, self.credentials, timeout=5)
        self.addCleanup(cluster.disconnect)
        return cluster

    def machine_command(self, machine, *command, timeout=65):
        result = subprocess.run(["docker", "exec", f"{PREFIX}-m{machine}", *command],
                                check=True, capture_output=True, text=True, timeout=timeout)
        return result.stdout

    def machine_json(self, machine, *command):
        return json.loads(self.machine_command(machine, "nca", "--json", *command))

    def report_cell_readiness(self, phase, pods):
        # Project only placement and runtime state. CLI specs and daemon journals
        # may contain credentials, environment variables, or workload output.
        def capture(read):
            try:
                return read()
            except (nca.ContainerAppsError, subprocess.SubprocessError, OSError, ValueError, TypeError, KeyError) as error:
                return {"error": type(error).__name__}

        def pod_state(app, pod):
            state = json.loads(self.machine_command(1, "nca", "--json", "pod", "get", f"{app}/{pod}", timeout=10))
            spec = state["pod"]["spec"]
            return {"replicas": spec.get("replicas"),
                    "instances": [{key: row.get(key) for key in ("name", "machine_id", "status", "generation")}
                                  for row in state["instances"]]}

        def nodes():
            return [{"machine": machine.id, "cell": machine.cell, "state": str(machine.status)}
                    for machine in self.cluster.machines.list()]

        journal_markers = (
            "leader task pass failed", "could not read volume retirement journal",
            "persisting volume receipts failed", "listing containers failed",
            "pull failed", "mount failed", "no such table", "database is locked",
            "report rejected", "status report", "view poll",
        )

        def runtime(machine):
            containers = self.machine_command(machine, "docker", "ps", "-a", "--filter", "label=nca.alloc",
                                              "--format", "{{.Names}}\t{{.State}}", timeout=10)
            journal = self.machine_command(machine, "journalctl", "-u", "nca", "-n", "160", "--no-pager",
                                           "--output", "cat", timeout=10).lower()
            return {"containers": [line for line in containers.splitlines() if line.startswith("nca-review-")],
                    "journal_counts": {marker: journal.count(marker) for marker in journal_markers}}

        emit("PYCOR-012", operation="cell_readiness_precondition", phase=phase,
             machines=capture(nodes),
             pods={f"{app}/{pod}": capture(lambda: pod_state(app, pod)) for app, pod in pods},
             runtime={node: capture(lambda: runtime(node)) for node in range(1, 4)})

    @contextmanager
    def transport_variant(self, source, replacement):
        with tempfile.TemporaryDirectory() as work:
            code = Path(work) / "nabedra_container_apps"
            source_package = Path(__file__).resolve().parents[1] / "src" / code.name
            shutil.copytree(source_package, code)
            module = code / "transport.py"
            contents = module.read_text(encoding="utf-8")
            self.assertEqual(contents.count(source), 1)
            module.write_text(contents.replace(source, replacement), encoding="utf-8")

            def execute(script, endpoints):
                env = {**os.environ, "PYTHONPATH": work, "NCA_ENDPOINTS": json.dumps(endpoints)}
                return subprocess.run([sys.executable, "-c", script], cwd=work, env=env,
                                      capture_output=True, timeout=35, text=True)

            yield execute

    def test_PYCMP_001_daemon_versions_match_cli(self):
        machines = list(self.cluster.machines.list())
        self.assertEqual(len(machines), 3)
        for expected, endpoint in enumerate(ENDPOINTS, 1):
            with self.subTest(machine=expected):
                ip = urlsplit(endpoint).hostname
                matches = [machine for machine in machines
                           if any(str(address).split(":", 1)[0] == ip for address in machine.addresses)]
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0].daemon_version, self.machine_json(expected, "version")["version"])
                emit("PYCMP-001", daemon=expected, version=matches[0].daemon_version, source="nca version")
        if sys.version_info >= (3, 13):
            flags = self.cluster._transport._ctx.verify_flags
            self.assertTrue(flags & ssl.VERIFY_X509_STRICT)
            emit("PYCMP-005", python=sys.version.split()[0], strict_tls=True, machine_count=3)

    def test_PYCMP_002_live_wire_errors_match_the_same_curl_response(self):
        events = []
        endpoint_url = ENDPOINTS[0]
        with tempfile.TemporaryDirectory() as work:
            cert = certificates(work)
            input_path = Path(work) / "request.json"

            def forward(request):
                configuration = [f"url = {json.dumps(endpoint_url + request.path)}",
                                 f"request = {json.dumps(request.method)}"]
                for name in ("Authorization", "Content-Type", "Idempotency-Key", "If-Match"):
                    if name in request.headers:
                        configuration.append(f"header = {json.dumps(name + ': ' + request.headers[name])}")
                if request.body:
                    input_path.write_bytes(request.body)
                    configuration.append(f"data-binary = {json.dumps('@' + str(input_path))}")
                response = subprocess.run(
                    ["curl", "-q", "--silent", "--show-error", "--max-time", "40", "--cacert", CA,
                     "--write-out", "\n%{http_code}", "--config", "-"],
                    input="\n".join(configuration).encode(), capture_output=True, check=True, timeout=41,
                )
                payload, _, status_text = response.stdout.rpartition(b"\n")
                status = int(status_text)
                try:
                    body = json.loads(payload)
                except json.JSONDecodeError:
                    body = None
                if isinstance(body, dict) and isinstance(body.get("error"), dict):
                    events.append((status, body["error"]))
                return Reply(status, payload, close=True)

            with endpoint(cert, forward) as (address, _):
                token = self.cluster.tokens.create("read")
                credentials = lambda secret: nca.Credentials.from_token(secret, ca=str(cert[0]))
                with nca.Cluster.connect(address, credentials(TOKEN), timeout=45) as admin:
                    with nca.Cluster.connect(address, credentials(token.token), timeout=45) as reader:
                        def verify(call, cls):
                            before = len(events)
                            with self.assertRaises(cls) as caught:
                                call()
                            self.assertEqual(len(events) - before, 1)
                            status, wire = events[-1]
                            err = caught.exception
                            self.assertIs(type(err), cls)
                            self.assertEqual((err.status, err.code, err.request_id, err.message),
                                             (status, wire["code"], wire["request_id"], wire["message"]))
                            emit("PYCMP-002", deployed=True, status=status, code=err.code,
                                 exception=cls.__name__, exact_curl_error=True, request_id_present=bool(err.request_id))

                        verify(lambda: reader.apply(nca.Blueprint()), nca.ForbiddenError)
                        verify(lambda: admin.apps.get("review-no-such-app"), nca.NotFoundError)
                        current = admin.status().revision
                        verify(lambda: admin.apply(self.template("review-errors", 1), expected_revision=current - 1),
                               nca.ConflictError)
                        verify(lambda: admin.apps.update("review-errors", nca.App("different-name")),
                               nca.ValidationError)
                        admin.tokens.revoke(token.id)
                        verify(reader.status, nca.AuthenticationError)
                        admin.apply(self.template("review-errors", 1))
                        pod = admin.apps.get("review-errors").pods.get("web")
                        leader = admin.status().leader
                        self.assertIsNotNone(leader)
                        leader_machine = admin.machines.get(leader)
                        leader_hosts = {str(address).split(":", 1)[0] for address in leader_machine.addresses}
                        survivor = next(index for index, value in enumerate(ENDPOINTS)
                                        if urlsplit(value).hostname not in leader_hosts)
                        endpoint_url = ENDPOINTS[survivor]
                        stopped = [index + 1 for index in range(3) if index != survivor]
                        for machine in stopped:
                            self.machine_command(machine, "systemctl", "stop", "nca")
                        try:
                            # A surviving follower can remember the old leader after the
                            # network drops. A cold restart clears that volatile view.
                            self.machine_command(survivor + 1, "systemctl", "restart", "nca")
                            with nca.Cluster.wait_for(ENDPOINTS[survivor], self.credentials, "30s"):
                                pass
                            deadline = time.monotonic() + 30
                            while admin.status().leader is not None:
                                self.assertLess(time.monotonic(), deadline, "surviving follower retained a leader")
                                time.sleep(0.25)
                            verify(lambda: pod.metrics_push("rate", 1), nca.UnavailableError)
                        finally:
                            for machine in stopped:
                                self.machine_command(machine, "systemctl", "start", "nca")
                        for value in ENDPOINTS:
                            with nca.Cluster.wait_for(value, self.credentials, "30s"):
                                pass

    def test_PYCOR_001_each_reachable_endpoint_position(self):
        cluster_id = self.machine_json(1, "cluster", "status")["id"]
        for position in range(3):
            with nca.Cluster.wait_for(ENDPOINTS[position], self.credentials, "30s"):
                pass
            stopped = (position + 1) % 3
            self.machine_command(stopped + 1, "systemctl", "stop", "nca")
            try:
                candidates = [ENDPOINTS[stopped], "sdk-review-does-not-exist.invalid:7400"]
                candidates.insert(position, ENDPOINTS[position])
                with self.subTest(position=position):
                    started = time.monotonic()
                    self.assertEqual(self.connect(candidates).status().id, cluster_id)
                    emit("PYCOR-001", position=position + 1, stopped_machine=stopped + 1,
                         elapsed_s=time.monotonic() - started)
                    with self.transport_variant("return [(self._preferred + k) % n for k in range(n)]",
                                                "return [0]") as run:
                        result = run(
                            "import json, os; from nabedra_container_apps import Cluster, Credentials; "
                            "c = Credentials.from_token(os.environ['NCA_TOKEN'], ca=os.environ['NCA_CA']); "
                            "with_cluster = Cluster.connect(json.loads(os.environ['NCA_ENDPOINTS']), c, timeout=5); "
                            "print(with_cluster.status().id); with_cluster.disconnect()",
                            candidates,
                        )
                    if position == 0:
                        self.assertEqual(result.returncode, 0)
                        self.assertEqual(result.stdout.strip(), cluster_id)
                    else:
                        self.assertEqual(result.returncode, 1)
                        self.assertIn("TransportError:", result.stderr)
                    emit("PYCOR-001", position=position + 1, negative="first endpoint only",
                         returncode=result.returncode)
            finally:
                self.machine_command(stopped + 1, "systemctl", "start", "nca")
        for machine in (1, 2, 3):
            self.machine_command(machine, "systemctl", "stop", "nca")
        try:
            started = time.monotonic()
            with self.assertRaises(nca.TransportError):
                nca.Cluster.connect(ENDPOINTS, self.credentials)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 95)
            emit("PYCOR-001", unreachable_endpoints=3, elapsed_s=elapsed)
        finally:
            for machine in (1, 2, 3):
                self.machine_command(machine, "systemctl", "start", "nca")
        with nca.Cluster.wait_for(ENDPOINTS, self.credentials, "30s") as cluster:
            bare_ip = urlsplit(ENDPOINTS[0]).hostname
            with nca.Cluster.connect(bare_ip, self.credentials) as default_port:
                self.assertEqual(default_port.status().id, cluster_id)
            reader = cluster.tokens.create("read")
            cluster.tokens.revoke(reader.id)
            with self.assertRaises(nca.AuthenticationError):
                nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(reader.token, ca=CA))
            emit("PYCOR-001", revoked_token_at_connect=True)

    def test_PYCOR_003_profile_reopens_in_fresh_process(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, {"XDG_CONFIG_HOME": home}):
            self.cluster.save_profile("primary")
            self.cluster.save_profile("secondary")
            path = Path(home) / "nca" / "contexts.json"
            original = json.loads(path.read_text(encoding="utf-8"))["contexts"]
            with self.connect(ENDPOINTS[1:] + ENDPOINTS[:1]) as reordered:
                reordered.save_profile("primary")
            saved = json.loads(path.read_text(encoding="utf-8"))["contexts"]
            self.assertEqual(saved["secondary"], original["secondary"])
            self.assertEqual(saved["primary"]["endpoints"], ENDPOINTS[1:] + ENDPOINTS[:1])
            self.machine_command(2, "systemctl", "stop", "nca")
            try:
                code = (
                    "from nabedra_container_apps import Cluster; "
                    "with_cluster = Cluster.load_profile('primary'); "
                    "print(with_cluster.status().id); with_cluster.disconnect()"
                )
                result = subprocess.run([sys.executable, "-I", "-c", code], check=True, capture_output=True,
                                        text=True, timeout=95, env={"XDG_CONFIG_HOME": home})
                self.assertEqual(result.stdout.strip(), self.cluster.status().id)
                self.assertTrue(nca.Credentials.load("primary") == self.credentials.__class__.from_token(
                    TOKEN, ca=Path(CA).read_text(encoding="utf-8")))
                emit("PYCOR-003", processes=2, profiles=2, saved_endpoints=3, first_endpoint_stopped=True)
            finally:
                self.machine_command(2, "systemctl", "start", "nca")

    @staticmethod
    def template(name, marker):
        return nca.Blueprint(apps=[nca.App(name, pods=[
            nca.Pod("web", "busybox:stable", replicas=0, env={"REVIEW_MARKER": str(marker)})
        ])])

    def test_PYCOR_009_thirty_plans_are_read_only(self):
        before = self.cluster.blueprint.get()
        revision = self.cluster.status().revision

        def lists():
            return [[repr(value) for value in collection.list()] for collection in
                    (self.cluster.apps, self.cluster.pods, self.cluster.routes,
                     self.cluster.volumes, self.cluster.secrets)]

        resources = lists()
        for marker in range(30):
            self.cluster.plan(self.template(f"review-plan-{marker % 10}", marker))
        self.assertTrue(before == self.cluster.blueprint.get())
        self.assertEqual(lists(), resources)
        self.assertEqual(self.cluster.status().revision, revision)
        emit("PYCOR-009", plans=30, blueprints=10, collection_lists=5, changed_revision=False)

    def test_PYCOR_010_PYCOR_011_revisions_and_rollback(self):
        current = self.cluster.status().revision
        revisions = []
        for marker in range(20):
            result = self.cluster.apply(self.template("review-revisions", marker))
            self.assertEqual(result.revision, current + 1)
            self.assertEqual(self.cluster.status().revision, result.revision)
            self.assertEqual([entry.revision for entry in self.cluster.blueprint.history()][-1], result.revision)
            current = result.revision
            revisions.append(result.revision)
        bp = self.cluster.blueprint.get()
        self.assertIn("review-revisions", [app.name for app in bp.apps])
        first_five = revisions[:5]
        self.assertEqual([entry.revision for entry in self.cluster.blueprint.history()
                          if entry.revision in first_five], first_five)
        rollback = self.cluster.blueprint.rollback(revisions[1])
        self.assertEqual(rollback.revision, current + 1)
        app, = [app for app in self.cluster.blueprint.get().apps if app.name == "review-revisions"]
        self.assertEqual(app.pods[0].env["REVIEW_MARKER"], "1")
        with self.assertRaises(nca.NotFoundError):
            self.cluster.blueprint.rollback(current + 100)
        emit("PYCOR-010", revisions=revisions, applies=20)
        emit("PYCOR-011", ordered_revisions=first_five, rolled_back_to=revisions[1],
             new_revision=rollback.revision)

    def test_PYCOR_016_blueprint_diff_and_committed_etag_replay(self):
        baseline = self.cluster.apply(self.template("review-etag", "baseline"), prune=True).revision
        route = "/v1/apps/review-etag/pods/web"
        parsed = urlsplit(ENDPOINTS[0])
        context = ssl.create_default_context(cafile=CA)
        def request(method, path, body=None, *, bearer=TOKEN, **headers):
            headers["Content-Type"] = "application/json"
            if bearer is not None:
                headers["Authorization"] = f"Bearer {bearer}"
            encoded = json.dumps(body).encode() if body is not None else None
            connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, context=context, timeout=5)
            try:
                # The raw probes exercise distinct principals. A denied request can
                # end its connection before the daemon consumes the request body.
                connection.request(method, path, body=encoded, headers=headers)
                reply = connection.getresponse()
                return reply.status, json.loads(reply.read()), reply.getheader("ETag")
            finally:
                connection.close()

        code, current, starting_tag = request("GET", route)
        self.assertEqual(code, 200)
        self.assertTrue(starting_tag)
        seed = str(uuid.uuid4())
        first_spec = {**current["spec"], "env": {"REVIEW_MARKER": "first"}}
        first_headers = {"Idempotency-Key": seed, "If-Match": starting_tag}
        code, first, first_tag = request("PUT", route, first_spec, **first_headers)
        self.assertEqual(code, 200)
        self.assertEqual(set(first), {"revision", "type"})
        self.assertTrue(first_tag)
        self.assertNotEqual(first_tag, starting_tag)
        code, second, second_tag = request("PUT", route, {**first_spec, "env": {"REVIEW_MARKER": "second"}},
                                          **{"If-Match": first_tag})
        self.assertEqual(code, 200)
        self.assertTrue(second_tag)
        self.assertNotEqual(second_tag, first_tag)
        self.assertEqual(request("PUT", route, first_spec, **first_headers), (200, first, first_tag))
        code, plan, _ = request("GET", f"/v1/blueprint/diff/{baseline}")
        self.assertEqual(code, 200)
        self.assertEqual(plan["revision"], second["revision"])
        self.assertTrue(any(change["name"] == "review-etag/web" for change in plan["changes"]))
        self.assertEqual(self.cluster.status().revision, second["revision"])
        fresh = self.cluster.apps.get("review-etag").pods.get("web")
        self.assertEqual(fresh.spec.env["REVIEW_MARKER"], "second")
        self.assertEqual(fresh.version, int(second_tag.strip('"')))
        reader = self.cluster.tokens.create("read")
        try:
            self.assertEqual(request("GET", f"/v1/blueprint/diff/{baseline}", bearer=reader.token)[0], 200)
            self.assertEqual(request("PUT", route, first_spec, bearer=reader.token)[0], 403)
            with nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(reader.token, ca=CA)) as read_client:
                with self.assertRaises(nca.ForbiddenError):
                    read_client.apply(self.template("review-etag", "denied"))
                self.assertEqual(read_client.status().revision, second["revision"])
        finally:
            self.cluster.tokens.revoke(reader.id)
        self.assertEqual(request("GET", f"/v1/blueprint/diff/{baseline}", bearer=reader.token)[0], 401)
        self.assertEqual(request("GET", f"/v1/blueprint/diff/{baseline}", bearer=None)[0], 401)
        emit("PYCOR-016", exact_write_etags=[starting_tag, first_tag, second_tag],
             replay_returned_original_etag=True, diff_revision=plan["revision"], revision_unchanged=True,
             read_roles_checked=True)

    def test_PYCOR_012_cell_drain_relocates_eligible_pods_and_allows_explicit_recovery(self):
        cell_name = "review-drain"
        app_name = "review-cell-workloads"
        # Other live checks can exercise blueprint pruning and rollback before this case.
        # Establish the expected named cells without replacing unrelated test resources.
        self.cluster.apply(nca.Blueprint(cells=[nca.Cell(cell_name), nca.Cell("review-outside")]))
        cell = self.cluster.cells.get(cell_name)
        (target,) = list(cell.machines.list())
        others = [machine for machine in self.cluster.machines.list() if machine.id != target.id]
        self.assertEqual(len(others), 2)
        lifecycle = nca.Lifecycle(grace_period="10s")
        movable = nca.Pod("movable", "busybox:stable", replicas=2, lifecycle=lifecycle,
                          command=["sh", "-c", "sleep 240"])
        pinned = nca.Pod("pinned", "busybox:stable", lifecycle=lifecycle,
                         placement=nca.Placement(cells=[cell_name]), command=["sh", "-c", "sleep 240"])

        def wait_until(condition, seconds, description):
            deadline = time.monotonic() + seconds
            while not condition():
                if time.monotonic() >= deadline:
                    self.report_cell_readiness(description, ((app_name, movable.name), (app_name, pinned.name)))
                self.assertLess(time.monotonic(), deadline, description)
                time.sleep(0.25)

        def ready(handle):
            return [instance for instance in handle.instances() if str(instance.status).lower() in ("ready", "running")]

        try:
            for machine in others:
                machine.cordon()
            self.cluster.apply(nca.Blueprint(apps=[nca.App(app_name, pods=[movable, pinned])]))
            self.addCleanup(self.cluster.apps.delete, app_name)
            app = self.cluster.apps.get(app_name)
            mobile_handle = app.pods.get(movable.name)
            pinned_handle = app.pods.get(pinned.name)
            wait_until(lambda: len(ready(mobile_handle)) == 2 and len(ready(pinned_handle)) == 1,
                       90, "placement did not put three Ready instances in the target cell")
            self.assertEqual({instance.machine_id for instance in ready(mobile_handle) + ready(pinned_handle)},
                             {target.id})
        finally:
            for machine in others:
                machine.uncordon()

        reader = self.cluster.tokens.create("read")
        self.addCleanup(self.cluster.tokens.revoke, reader.id)
        with nca.Cluster.connect(ENDPOINTS, nca.Credentials.from_token(reader.token, ca=CA)) as client:
            with self.assertRaises(nca.ForbiddenError):
                client.cells.get(cell_name).drain()
        started = time.monotonic()
        cell.drain()
        cell.drain()
        wait_until(lambda: len(instances := ready(mobile_handle)) == 2 and
                   all(instance.machine_id != target.id for instance in instances),
                   90, "portable instances did not relocate out of the cell")
        wait_until(lambda: [str(instance.status).lower() for instance in pinned_handle.instances()] == ["pending"],
                   90, "cell-only instance was not Pending")
        wait_until(lambda: not self.machine_command(3, "docker", "ps", "-q", "--filter", "label=nca.alloc").strip(),
                   90, "the drained machine still holds an nca workload container")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 90)
        self.assertEqual(self.cluster.machines.get(target.id).status().status, "draining")
        self.assertIn(cell_name, {found.name for found in self.cluster.cells.list()})

        def events():
            return [event for event in self.cluster.events.list(types=[nca.EventType.CELL_DRAINED])
                    if event.data.get("cell") == cell_name]

        wait_until(lambda: len(events()) == 1, 15, "drain did not commit exactly one completion")
        target.uncordon()
        wait_until(lambda: any(instance.machine_id == target.id for instance in ready(pinned_handle)),
                   90, "explicit machine uncordon did not recover cell placement")
        self.assertEqual(len(events()), 1)
        emit("PYCOR-012", operation="cells.drain", evacuated=2, pinned_pending=1, elapsed_s=elapsed,
             completion_events=1, read_role_denied=True, enrollment_preserved=True, uncordon_recovery=True)

    def test_PYCOR_012_cell_reads_are_scoped_to_placed_resources(self):
        left, right, empty = "review-drain", "review-outside", "review-empty"
        app_left, app_both, app_right, app_none = "review-read-a", "review-read-a-extra", "review-read-b", "review-read-c"
        self.cluster.apply(nca.Blueprint(cells=[nca.Cell(name) for name in (left, right, empty)]))
        (no_cell,) = [machine for machine in self.cluster.machines.list() if not machine.cell]
        self.addCleanup(no_cell.update_labels, no_cell.labels)
        no_cell.update_labels({**no_cell.labels, "sdk-review-scope": "no-cell"})

        def pod(name, cell):
            placement = nca.Placement(cells=[cell]) if cell else nca.Placement(
                selector=nca.MachineSelector(labels={"sdk-review-scope": "no-cell"}))
            return nca.Pod(name, "busybox:stable", placement=placement, resources=nca.Resources(cpu=0.25),
                           autoscaling=nca.Autoscaling(1, 1, metrics=[nca.Metric.cpu(0.5)]),
                           command=["sh", "-c", "sleep 240"])

        specs = [nca.App(app_left, pods=[pod("left", left)]),
                 nca.App(app_both, pods=[pod("left", left), pod("right", right)]),
                 nca.App(app_right, pods=[pod("right", right)]),
                 nca.App(app_none, pods=[pod("other", None)])]
        self.cluster.apply(nca.Blueprint(apps=specs))
        for app in specs:
            self.addCleanup(self.cluster.apps.delete, app.name)
        expected = {
            left: {(app_left, "left"), (app_both, "left")},
            right: {(app_both, "right"), (app_right, "right")},
            empty: set(),
        }
        deadline = time.monotonic() + 90
        for spec in specs:
            for placed in spec.pods:
                handle = self.cluster.apps.get(spec.name).pods.get(placed.name)
                while not any(str(entry.status).lower() in ("ready", "running") for entry in handle.instances()):
                    if time.monotonic() >= deadline:
                        self.report_cell_readiness("pre-scope placement",
                                                   [(app.name, pod.name) for app in specs for pod in app.pods])
                    self.assertLess(time.monotonic(), deadline, f"{spec.name}/{placed.name} did not become ready")
                    time.sleep(0.2)

        leader = self.cluster.machines.get(self.cluster.status().leader)
        leader_ips = [str(address).split(":", 1)[0] for address in leader.addresses]
        leader_endpoint = next(value for value in ENDPOINTS if urlsplit(value).hostname in leader_ips)
        observed = self.connect([leader_endpoint])
        observed_apps = {app.name for app in specs}
        deadline = time.monotonic() + 30
        while not observed_apps <= {row["instance"].split("/", 1)[0] for row in observed.metrics()["instances"]}:
            self.assertLess(time.monotonic(), deadline, "hosted leader did not receive usage from all three locations")
            time.sleep(0.2)

        for cell_name, pairs in expected.items():
            cell = observed.cells.get(cell_name)
            names = {app for app, _ in pairs}
            self.assertEqual({app.name for app in cell.apps.list()} & observed_apps, names)
            self.assertEqual({(item.app, item.name) for item in cell.pods.list() if item.app in observed_apps}, pairs)
            status = cell.status()
            self.assertEqual(set(status.get("apps")) & observed_apps, names)
            self.assertEqual({(item["app"], item["name"]) for item in status.get("pods")
                              if item["app"] in observed_apps}, pairs)
            members = list(cell.machines.list())
            self.assertEqual(set(status.get("machines")), {machine.id for machine in members})
            self.assertEqual(self.machine_json(1, "cell", "status", cell_name)["machines"], status.get("machines"))
            resources = cell.resources()
            for field in ("capacity", "allocatable", "allocated", "available"):
                observed_quantity = getattr(resources, field)
                if members:
                    (machine,) = members
                    self.assertEqual(observed_quantity, getattr(machine.resources(), field))
                else:
                    self.assertEqual(observed_quantity, nca.Quantity())
                self.assertEqual(observed_quantity, nca.Quantity.from_dict(status.get(field)))
            metric_pairs = {tuple(row["instance"].split("/")[:2]) for row in cell.metrics()["instances"]
                            if row["instance"].split("/", 1)[0] in observed_apps}
            self.assertEqual(metric_pairs, pairs)

        transport = observed._transport
        old_pages = []
        for view in ("apps", "pods"):
            path = f"/v1/cells/{left}/{view}"
            first = transport.get(path, limit=1)
            self.assertEqual(len(first["items"]), 1)
            token = first["next_page_token"]
            self.assertTrue(token)
            old_pages.append((path, token))
            continued = transport.get(path, limit=1, page_token=token)
            self.assertEqual(len(continued["items"]), 1)
            self.assertNotEqual(first["items"], continued["items"])
            with self.assertRaises(nca.ValidationError):
                transport.get(f"/v1/cells/{right}/{view}", limit=1, page_token=token)
            with self.assertRaises(nca.ValidationError):
                other_view = "pods" if view == "apps" else "apps"
                transport.get(f"/v1/cells/{left}/{other_view}", limit=1, page_token=token)

        observed.cells.update(left, nca.Cell(left, labels={"pagination-epoch": "updated"}))
        for path, token in old_pages:
            with self.assertRaises(nca.ValidationError):
                transport.get(path, limit=1, page_token=token)

        held = observed.cells.get(empty)
        observed.cells.delete(empty)
        for call in (held.status, held.resources, held.metrics, lambda: list(held.apps.list()),
                     lambda: list(held.pods.list())):
            with self.assertRaises(nca.NotFoundError):
                call()
        emit("PYCOR-012", operation="scoped_cell_reads", populated_cells=2, outside_any_cell=1, empty_cells=1,
             deleted_scoped_404s=5, paged_views=2, cross_scope_cursors_rejected=4,
             stale_version_cursors_rejected=2, leaked_workloads=0)

    def test_PYCOR_012_registry_test_authenticates_without_returning_registry_credentials(self):
        first_ip = urlsplit(ENDPOINTS[0]).hostname
        gateway = f"{first_ip.rsplit('.', 1)[0]}.1"
        password = f"synthetic-registry-fixture-{uuid.uuid4()}"
        authorization = "Basic " + base64.b64encode(f"review:{password}".encode()).decode("ascii")
        name = "review-registry"
        redirect = None
        delegate = None

        def authorization_of(request):
            return next((value for key, value in request.headers.items() if key.lower() == "authorization"), None)

        def registry(request):
            if request.path.rstrip("/") != "/v2":
                return Reply(404)
            if authorization_of(request) == authorization:
                return Reply(headers={"Docker-Distribution-Api-Version": "registry/2.0"})
            if redirect:
                return Reply(307, headers={"Location": redirect})
            if delegate:
                return Reply(401, headers={"WWW-Authenticate": f'Bearer realm="{delegate}"'})
            return Reply(401, headers={"Docker-Distribution-Api-Version": "registry/2.0",
                                       "WWW-Authenticate": 'Basic realm="SDK registry fixture"'})

        with tempfile.TemporaryDirectory() as work:
            cert = certificates(work, san=f"IP:{gateway}")
            with endpoint(cert, registry, host=gateway) as (address, requests):
                daemon_ca = "/usr/local/share/ca-certificates/nca-registry-fixture.crt"
                subprocess.run(
                    ["docker", "cp", str(cert[0]), f"{PREFIX}-m1:{daemon_ca}"],
                    check=True, capture_output=True, timeout=30,
                )
                self.machine_command(1, "update-ca-certificates")
                self.cluster.secrets.set(name, password)
                self.addCleanup(self.cluster.secrets.delete, name)
                registry_auth = nca.Credentials(username="review", password=nca.Secret(name))
                self.cluster.registries.create(nca.Registry(name, f"https://{address}", auth=registry_auth))
                self.addCleanup(self.cluster.registries.delete, name)
                reader = self.cluster.tokens.create("read")
                self.addCleanup(self.cluster.tokens.revoke, reader.id)
                before_denied = len(requests)
                with nca.Cluster.connect([ENDPOINTS[0]], nca.Credentials.from_token(reader.token, ca=CA)) as read_client:
                    with self.assertRaises(nca.ForbiddenError):
                        read_client.registries.test(name)
                self.assertEqual(len(requests), before_denied)
                # The certificate trust is installed only on machine 1, which also verifies
                # that the SDK is testing the selected daemon rather than a generic stub.
                with self.connect([ENDPOINTS[0]]) as registry_client:
                    self.assertEqual(registry_client.registries.test(name), {"ok": True})
                    self.assertTrue(any(authorization_of(r) == authorization for r in requests))
                    wrong_secret = "different-synthetic-registry-secret"
                    self.cluster.secrets.rotate(name, wrong_secret)
                    with self.assertRaises(nca.ContainerAppsError) as caught:
                        registry_client.registries.test(name)
                    self.assertNotIn(password, str(caught.exception))
                    self.assertNotIn(wrong_secret, str(caught.exception))
                    with endpoint(cert, lambda _: Reply(), host=gateway) as (elsewhere, other_requests):
                        redirect = f"https://{elsewhere}/v2/"
                        with self.assertRaises(nca.UnavailableError):
                            registry_client.registries.test(name)
                        redirect = None
                        delegate = f"https://{elsewhere}/token"
                        with self.assertRaises(nca.ValidationError):
                            registry_client.registries.test(name)
                        self.assertEqual(other_requests, [])
                emit("PYCOR-012", operation="registries.test", https_basic_auth=True,
                     accepted=True, rejected_rotated_password=True, read_role_denied=True, supplied_secret_visible=False,
                     redirect_followed=False, delegated_authority_contacted=False)

    def test_PYEDGE_005_stale_revision_conflicts(self):
        other = self.connect(ENDPOINTS[1:] + ENDPOINTS[:1])
        for marker in range(10):
            stale = self.cluster.status().revision
            revision = other.apply(self.template("review-stale", marker)).revision
            revisions = [entry.revision for entry in other.blueprint.history()]
            with self.assertRaises(nca.ConflictError) as caught:
                self.cluster.apply(self.template("review-stale", -1), expected_revision=stale)
            self.assertTrue(caught.exception.request_id)
            self.assertEqual(self.cluster.status().revision, revision)
            self.assertEqual([entry.revision for entry in self.cluster.blueprint.history()], revisions)
            with self.assertRaises(nca.ConflictError):
                self.cluster.blueprint.rollback(stale, expected_revision=stale)
            self.assertEqual(self.cluster.status().revision, revision)
            emit("PYEDGE-005", repeat=marker, stale=stale, revision=revision, operations=["apply", "rollback"])

    def test_PYEDGE_006_blueprint_body_limit(self):
        values = random.Random(1)

        def blueprint(size):
            bp = self.template("review-size", 1)
            data = bp.apps[0].pods[0].env
            alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
            remaining = size - len(json.dumps(bp.to_dict(), separators=(",", ":")).encode("utf-8"))
            while remaining:
                # Account for comma, quoted key, colon and quoted empty value.
                name = f"PAYLOAD_{len(data)}"
                overhead = len(name) + 6
                chunk = min(127_800, remaining - overhead)
                self.assertGreaterEqual(chunk, 0)
                if 0 < remaining - overhead - chunk < overhead + 2:
                    chunk -= overhead + 2
                data[name] = "".join(values.choices(alphabet, k=chunk))
                remaining -= overhead + chunk
            self.assertEqual(len(json.dumps(bp.to_dict(), separators=(",", ":")).encode("utf-8")), size)
            return bp

        bp = blueprint(int(3.9 * (1 << 20)))
        size = len(json.dumps(bp.to_dict(), separators=(",", ":")).encode("utf-8"))
        start = time.monotonic()
        bp.validate()
        validation = time.monotonic() - start
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "blueprint.json"
            bp.save(path)
            self.assertTrue(nca.Blueprint.load(path) == bp)
        start = time.monotonic()
        self.cluster.plan(bp)
        plan = time.monotonic() - start
        tracemalloc.start()
        try:
            start = time.monotonic()
            revision = self.cluster.apply(bp, prune=True).revision
            apply = time.monotonic() - start
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        emit("PYEDGE-006", bytes=size, validation_s=validation, plan_s=plan, apply_s=apply,
             apply_peak_bytes=peak, revision=revision)
        self.assertLess(validation, 10)
        self.assertLess(plan, 60)
        self.assertLess(apply, 60)
        self.assertLess(peak, 10 * size)
        exported = self.cluster.blueprint.get()
        if exported != bp:
            difference = describe_difference(bp.to_dict(), exported.to_dict())
            emit("PYEDGE-006", blueprint_difference=difference)
            self.fail(f"exported blueprint differs at {difference}")
        limit = 4 << 20
        at_limit = blueprint(limit)
        start = time.monotonic()
        revision = self.cluster.apply(at_limit, prune=True).revision
        emit("PYEDGE-006", accepted_bytes=limit, apply_s=time.monotonic() - start, revision=revision)
        self.assertTrue(self.cluster.blueprint.get() == at_limit)
        for size in (limit + 1, int(4.1 * (1 << 20))):
            over = blueprint(size)
            start = time.monotonic()
            with self.assertRaises(nca.ContainerAppsError) as caught:
                self.cluster.apply(over)
            rejection = time.monotonic() - start
            self.assertLess(rejection, 35)
            self.assertEqual(self.cluster.status().revision, revision)
            emit("PYEDGE-006", rejected_bytes=size, oversized_rejection_s=rejection,
                 revision_preserved=True, exception=type(caught.exception).__name__)

    @unittest.skipUnless(sys.version_info[:2] == (3, 11), "one live mutation witness is sufficient")
    def test_PYEDGE_006_one_mib_client_cap_negative_control(self):
        source = Path(nca.__file__).parent
        marker = "        extra: Dict[str, str] = {}"
        mutation = (
            '        if method == "PUT" and path == "/v1/blueprint" and payload is not None and len(payload) > 1 << 20:\n'
            '            raise ValidationError("negative control: 1 MiB SDK upload cap")\n'
        )
        with tempfile.TemporaryDirectory() as work:
            target = Path(work) / source.name
            shutil.copytree(source, target)
            path = target / "transport.py"
            original = path.read_text(encoding="utf-8")
            self.assertEqual(original.count(marker), 1)
            path.write_text(original.replace(marker, mutation + marker), encoding="utf-8")
            env = {**os.environ, "PYTHONPATH": work}
            env.pop("SDK_REVIEW_REPORT", None)
            result = subprocess.run(
                [sys.executable, "-m", "unittest", "-v",
                 "tests.review_live.LiveReview.test_PYEDGE_006_blueprint_body_limit"],
                env=env, capture_output=True, timeout=120, text=True,
            )
            self.assertEqual(result.returncode, 1)
            self.assertIn("negative control: 1 MiB SDK upload cap", result.stderr)
            emit("PYEDGE-006", negative_control="1 MiB client upload cap", expected_failure_detected=True)

    def test_PYFT_001_failover_after_idle_daemon_stop(self):
        self.cluster.apply(self.template("review-failover", 1))
        before = self.cluster.status().id
        ip = urlsplit(ENDPOINTS[0]).hostname
        firewall = ["OUTPUT", "-d", ip, "-p", "tcp", "--dport", "7400",
                    "-m", "comment", "--comment", "sdk-review-pyft001", "-j", "DROP"]

        def network_fault(command, items):
            subprocess.run([*command, *items], check=True, capture_output=True, timeout=30)

        for fault in ("daemon_stop", "paused_machine", "host_firewall_drop"):
            for attempt in range(5):
                with self.subTest(fault=fault, repeat=attempt):
                    with self.connect(ENDPOINTS) as other:
                        pod = other.apps.get("review-failover").pods.get("web")
                        self.assertEqual(other.status().id, before)
                        self.assertEqual(other._transport._preferred, 0)
                        if fault == "daemon_stop":
                            self.machine_command(1, "systemctl", "stop", "nca")
                        elif fault == "paused_machine":
                            network_fault(["docker", "pause"], [f"{PREFIX}-m1"])
                        else:
                            network_fault(["sudo", "iptables", "--wait", "-I"], firewall)
                        try:
                            started = time.monotonic()
                            self.assertEqual(other.status().id, before)
                            first = time.monotonic() - started
                            started = time.monotonic()
                            pod.scale(0)
                            write = time.monotonic() - started
                            subsequent = []
                            for _ in range(10):
                                started = time.monotonic()
                                self.assertEqual(other.status().id, before)
                                subsequent.append(time.monotonic() - started)
                            emit("PYFT-001", fault=fault, attempt=attempt, contacted_first=True,
                                 first_read_s=first, write_s=write, following_calls_s=subsequent)
                            self.assertLess(first, 35)
                            self.assertLess(write, 35)
                            self.assertLess(max(subsequent), 2)
                            if fault == "host_firewall_drop" and attempt == 4:
                                with self.transport_variant("return [(self._preferred + k) % n for k in range(n)]",
                                                            "return list(range(n))") as run:
                                    result = run(
                                        "import json, os, time; from nabedra_container_apps import Cluster, Credentials; "
                                        "c = Credentials.from_token(os.environ['NCA_TOKEN'], ca=os.environ['NCA_CA']); "
                                        "cluster = Cluster.connect(json.loads(os.environ['NCA_ENDPOINTS']), c, timeout=3); "
                                        "start = time.monotonic(); cluster.status(); print(time.monotonic() - start); "
                                        "cluster.disconnect()",
                                        ENDPOINTS,
                                    )
                                self.assertEqual(result.returncode, 0)
                                elapsed = float(result.stdout)
                                self.assertGreaterEqual(elapsed, 2)
                                emit("PYFT-001", negative="start from first endpoint", next_read_s=elapsed)
                        finally:
                            if fault == "daemon_stop":
                                self.machine_command(1, "systemctl", "start", "nca")
                            elif fault == "paused_machine":
                                network_fault(["docker", "unpause"], [f"{PREFIX}-m1"])
                            else:
                                network_fault(["sudo", "iptables", "--wait", "-D"], firewall)
                    with nca.Cluster.wait_for(ENDPOINTS[0], self.credentials, "30s"):
                        pass

    def test_PYEDGE_007_unicode_env_reaches_a_live_process(self):
        samples = unicode_corpus()
        key = "REVIEW_BOUNDARY"
        size = 131_072 - len(key.encode("utf-8")) - 2
        text = unicode_bytes(size)
        pod = nca.Pod("env", "busybox:stable", command=["sh", "-c", "sleep 240"], env={**samples, key: text})
        labels = nca.Pod("labels", "busybox:stable", replicas=0,
                         placement=nca.Placement(selector=nca.MachineSelector(labels=samples)))
        blueprint = nca.Blueprint(apps=[nca.App("review-unicode", pods=[pod, labels])])
        revision = self.cluster.apply(blueprint, prune=True).revision
        self.addCleanup(self.cluster.apps.delete, "review-unicode")
        self.cluster.wait_ready(timeout="3m")
        stored = self.cluster.blueprint.get()
        app, = stored.apps
        exported = {item.name: item for item in app.pods}

        def b64(value):
            return base64.b64encode(value.encode("utf-8"))

        def encoded_fields(mapping):
            return {k: b64(v) for k, v in mapping.items()}

        self.assertTrue(encoded_fields(exported["env"].env) == encoded_fields(pod.env))
        self.assertTrue(encoded_fields(exported["labels"].placement.selector.labels) == encoded_fields(samples))
        instance, = self.cluster.apps.get("review-unicode").pods.get("env").instances()
        result = instance.exec(["printenv", key])
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(b64(result.stdout.removesuffix("\n")) == b64(text))
        pod.env[key] = text + "x"
        with self.assertRaises(nca.ValidationError) as caught:
            self.cluster.apply(blueprint, prune=True)
        self.assertTrue(caught.exception.request_id)
        self.assertEqual(self.cluster.status().revision, revision)
        self.assertTrue(self.cluster.blueprint.get() == stored)
        emit("PYEDGE-007", live_samples=len(samples), env_value_bytes=size, accepted_entry_bytes=131_072,
             rejected_entry_bytes=131_073, request_id_present=True, process_value_preserved=True,
             revision_preserved=True)
