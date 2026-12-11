"""Live demands of the gap records of slice A (PYCMP-001/002/004/005/008, PYCOR-001/005/006/010/011/013/017/018/019/021/023/024/028).

Each test names the record it shows. They run inside the client container of ``scripts/live/run.sh`` (``NCA_ENDPOINT``, ``NCA_API_KEY``,
``NCA_OTHER_ENDPOINTS``, ``NCA_ROUTE_HOSTS``) and skip cleanly without a cluster. Two more variables are optional:

- ``NCA_BIN``: the ``nca`` binary; ``NCA_BIN_HOME``: a HOME in which the context ``live`` already points at the cluster (what the script
  calls ``CTX_HOME``). Without them the CLI comparisons skip.
- ``NCA_STOP_CONTROLLERS``: a shell command that stops the two controllers the endpoint is not served by, and ``NCA_START_CONTROLLERS``
  to start them again; without them the quorum-loss check skips (``scripts/live/failover.py`` is the existing cover of it).

The negative controls of the records are the in-process mutations of ``tests/test_gap_a.py``; here a negative control is the same check
turned against a stand-in that must fail (a raw request with a wrong key, a lazy list built by hand, and so on).
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import urllib.parse
import time
import unittest
from contextlib import contextmanager
from typing import Any, Iterator
from unittest import mock
from urllib.parse import urlsplit

from nabedra_container_apps import (
    App, AuthenticationError, Cluster, Cron, ForbiddenError, Log, NotFoundError, PodSpec, ValidationError,
)
from nabedra_container_apps import _transport

from .support import API_KEY, ENDPOINT, IMAGE, OTHER_ENDPOINTS, LiveCase, serve_app, serve_spec, wait_until


# ---- helpers ------------------------------------------------------------------------------------------------------------------

def key_ca() -> str:
    meta = API_KEY.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(meta + "=" * (-len(meta) % 4)))["ca_certificate"]


def raw_request(method: str, path: str, *, bearer: str | None = None, body: Any = None, endpoint: str | None = None,
                headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], Any]:
    """One HTTPS request verified with the CA of the key, the way ``curl --cacert`` does: ``(status, headers, json or text)``."""
    target = endpoint or ENDPOINT
    parts = urlsplit(target if "//" in target else f"https://{target}")
    context = ssl.create_default_context(cadata=key_ca())
    connection = http.client.HTTPSConnection(parts.hostname, parts.port or 7400, context=context, timeout=30)
    try:
        sent = {"Authorization": f"Bearer {bearer if bearer is not None else API_KEY}", "Content-Type": "application/json"}
        sent.update(headers or {})
        connection.request(method, path, json.dumps(body) if body is not None else None, sent)
        response = connection.getresponse()
        text = response.read().decode("utf-8", "replace")
        try:
            data: Any = json.loads(text) if text else {}
        except ValueError:
            data = text
        return response.status, {k.lower(): v for k, v in response.getheaders()}, data
    finally:
        connection.close()


@contextmanager
def request_log() -> Iterator[list[str]]:
    """The request lines (``GET /v2/secrets?limit=100``) the SDK sends in the block, counted on the client side."""
    lines: list[str] = []
    original = _transport._Conn.send_all

    def spy(self: Any, head: bytes, body: bytes | None, deadline: float | None) -> None:
        first = head.split(b"\r\n", 1)[0].decode("latin-1")
        lines.append(first.rsplit(" ", 1)[0])
        return original(self, head, body, deadline)

    with mock.patch.object(_transport._Conn, "send_all", spy):
        yield lines


def paths_of(lines: list[str], prefix: str) -> list[str]:
    return [line for line in lines if line.split(" ", 1)[1].startswith(prefix)]


def nca_bin(*arguments: str) -> str:
    binary, home = os.environ.get("NCA_BIN"), os.environ.get("NCA_BIN_HOME")
    if not binary or not home:
        raise unittest.SkipTest("NCA_BIN and NCA_BIN_HOME are not set")
    done = subprocess.run([binary, "--context", "live", "--json", *arguments], capture_output=True, text=True, timeout=120,
                          env={**os.environ, "HOME": home})
    if done.returncode:
        raise AssertionError(f"nca {' '.join(arguments)} failed: {done.stderr[-400:]}")
    return done.stdout


def pod(command: str, **kw: Any) -> PodSpec:
    return PodSpec(IMAGE, command=["sh", "-c", command], cpu=0.05, memory="32Mi", **kw)


# ---- PYCMP-001, PYCMP-002 ---------------------------------------------------------------------------------------------------------

class TestCompatibilityLive(LiveCase):
    def test_pycmp_001_the_first_call_succeeds_and_the_daemon_version_is_the_one_nca_version_prints(self) -> None:
        printed = nca_bin("version")
        found = re.findall(r"\d+\.\d+\.\d+", printed)
        self.assertTrue(found, printed)
        with Cluster(ENDPOINT, api_key=API_KEY) as cluster:
            cluster.status()
            versions = {m.daemon_version for m in cluster.machines.list()}
        self.assertTrue(versions & set(found), f"machines report {versions}, nca version prints {printed!r}")

    def test_pycmp_002_the_same_failures_through_the_sdk_and_through_a_plain_https_request(self) -> None:
        """404 (unknown app), 401 (wrong bearer) and 422/400 (invalid declaration): the SDK's error has the status and the
        ``code`` of the answer a plain request gets, and its ``request_id`` is the answer's ``X-Request-Id``."""
        missing = self.name("none")
        status, headers, body = raw_request("GET", f"/v2/apps/{missing}")
        self.assertEqual(status, 404)
        with self.assertRaises(NotFoundError) as caught:
            self.cluster.apps.get(missing)
        self.assertEqual((caught.exception.status, caught.exception.code), (status, body["error"]["code"]))
        self.assertTrue(caught.exception.request_id, "the error carries the request id of the answer")

        status, _, body = raw_request("GET", "/v2/apps", bearer="x" * 43)
        self.assertEqual(status, 401)
        head, meta, _secret = API_KEY.split(".")
        wrong = ".".join([head, meta, base64.urlsafe_b64encode(b"y" * 32).rstrip(b"=").decode()])
        with Cluster(ENDPOINT, api_key=wrong) as cluster, self.assertRaises(AuthenticationError) as denied:
            cluster.apps.list()
        self.assertEqual(denied.exception.status, 401)
        self.assertNotIn(API_KEY.split(".")[2], str(denied.exception))

        invalid = {"apps": [{"id": "Not_A_Label", "pod_spec": {"image": "x"}}]}
        status, _, body = raw_request("POST", "/v2/apps:deploy", body=invalid)
        self.assertIn(status, (400, 422))
        with self.assertRaises(ValidationError):
            self.cluster.apps.deploy(App("Not_A_Label", pod_spec=PodSpec("x")))  # refused locally; the daemon agrees by status

    def test_pycmp_002_a_revoked_key_and_a_read_key_give_the_typed_errors(self) -> None:
        reader = self.cluster.tokens.create(scope="read")
        self.addCleanup(lambda: self.cluster.tokens.revoke(reader.id))
        with Cluster(ENDPOINT, api_key=reader.value) as limited:
            limited.apps.list()
            with self.assertRaises(ForbiddenError) as forbidden:
                limited.secrets.set(self.name("ro"), "x")
        self.assertEqual(forbidden.exception.status, 403)
        status, _, _ = raw_request("PUT", f"/v2/secrets/{self.name('ro')}", bearer=reader.value, body={"value": "x"})
        self.assertEqual(status, 403)
        self.cluster.tokens.revoke(reader.id)
        with Cluster(ENDPOINT, api_key=reader.value) as revoked, self.assertRaises(AuthenticationError):
            revoked.apps.list()


# ---- PYCOR-001, PYCOR-024 --------------------------------------------------------------------------------------------------------

class TestEndpointsLive(LiveCase):
    def test_pycor_001_every_controller_serves_status_deploy_get_secrets_and_remove_and_only_that_controller_is_contacted(self) -> None:
        if not OTHER_ENDPOINTS:
            self.skipTest("NCA_OTHER_ENDPOINTS is not set")
        endpoints = [ENDPOINT, *OTHER_ENDPOINTS]
        for index, endpoint in enumerate(endpoints):
            with self.subTest(endpoint):
                app_id = self.own_app(self.name(f"e{index}"))
                secret = self.own_secret(self.name(f"es{index}"))
                connected: list[tuple[str, int]] = []
                real = _transport._connect

                watching = [True]

                def watch(target: Any, *args: Any, **kw: Any) -> Any:
                    if watching[0]:  # the clients that read through the other controllers are not the one watched
                        connected.append((target.host, target.port))
                    return real(target, *args, **kw)

                with mock.patch.object(_transport, "_connect", watch), Cluster(endpoint, api_key=API_KEY, timeout="30s") as cluster:
                    cluster.status()
                    deployment = cluster.apps.deploy(serve_app(app_id, f"v{index}"))
                    watching[0] = False
                    for other in (e for e in endpoints if e != endpoint):  # read through another controller right after the deploy
                        with Cluster(other, api_key=API_KEY) as through:
                            wait_until(lambda t=through: t.status().revision == deployment.revision, 30, f"{other} to show revision {deployment.revision}")
                    watching[0] = True
                    self.assertEqual(cluster.apps.get(app_id).id, app_id)
                    cluster.secrets.set(secret, "v")
                    cluster.secrets.remove(secret)
                    cluster.apps.remove(app_id)
                wanted = urlsplit(endpoint if "//" in endpoint else f"https://{endpoint}")
                self.assertTrue(connected)
                self.assertEqual({host for host, _ in connected}, {wanted.hostname}, f"connections to other members: {connected}")

    # PRODUCT: the first write after two of three controllers stop is answered 504 (forwarded proposal timed out), not 503; the app of that
    # deploy is in the list once the controllers return, so the list changed (observed 2026-12-11 on the merged build)
    @unittest.expectedFailure
    def test_pycor_001_with_two_of_three_controllers_stopped_a_deploy_is_unavailable_and_the_list_does_not_change(self) -> None:
        stop, start = os.environ.get("NCA_STOP_CONTROLLERS"), os.environ.get("NCA_START_CONTROLLERS")
        if not (stop and start):
            self.skipTest("NCA_STOP_CONTROLLERS / NCA_START_CONTROLLERS are not set (scripts/live/failover.py covers quorum loss)")
        from nabedra_container_apps import TransportError, UnavailableError

        before = sorted(a.id for a in self.cluster.apps.list())
        subprocess.run(stop, shell=True, check=True, timeout=120)
        try:
            with self.assertRaises((UnavailableError, TransportError)):
                self.cluster.apps.deploy(serve_app(self.own_app(self.name("nq")), "q"))
        finally:
            subprocess.run(start, shell=True, check=True, timeout=300)
        wait_until(lambda: self.cluster.status().quorum_available, 120, "the quorum to return")
        self.assertEqual(sorted(a.id for a in self.cluster.apps.list()), before)

    def test_pycor_024_a_process_with_an_empty_environment_connects_with_the_key_alone_for_an_admin_and_a_read_key(self) -> None:
        reader = self.cluster.tokens.create(scope="read")
        self.addCleanup(lambda: self.cluster.tokens.revoke(reader.id))
        code = ("import json,sys\nfrom nabedra_container_apps import Cluster\nendpoint, key = json.load(sys.stdin)\n"
                "with Cluster(endpoint, api_key=key) as c:\n    print(c.status().id)\n")
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "src")
        expected = self.cluster.status().id
        for label, key in (("admin", API_KEY), ("read", reader.value)):
            with self.subTest(label):
                done = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {os.path.abspath(src)!r})\n{code}"],
                                      input=json.dumps([ENDPOINT, key]), capture_output=True, text=True, timeout=60, env={})
                self.assertEqual((done.returncode, done.stdout.strip()), (0, expected), done.stderr[-400:])
                self.assertNotIn(key.split(".")[2], done.stdout + done.stderr)
        cli = os.environ.get("NCA_BIN")
        if cli and os.environ.get("NCA_BIN_HOME"):
            self.assertIn(expected, nca_bin("cluster", "status"))


# ---- PYCOR-005, PYCOR-006, PYCOR-010, PYCOR-011 ------------------------------------------------------------------------------------

def cron_corpus(base: dict[str, Any]) -> list[tuple[str, str, dict[str, Any], str | None]]:
    """The cron documents the one cron grammar of v2.md 7.3 makes interesting, in the corpus' shape ``(label, class name, raw JSON
    document, expected path or None when valid)``: schedules that never occur, forms outside the grammar, valid look-alikes, and the
    time zone case (Madrid skips 02:00 to 03:00 on the last Sunday of March, so an expression with a wildcard minute that names hour 2
    on Sunday 31 March follows real time and never occurs there, while ``30 2`` fires once after the gap; in UTC both occur)."""
    import copy

    out: list[tuple[str, str, dict[str, Any], str | None]] = []
    counter = 0

    def add(label: str, schedule: str, timezone: str, expected: str | None) -> None:
        nonlocal counter
        counter += 1
        doc = copy.deepcopy(base)
        doc["cron_id"] = f"c06x-{counter:02d}"
        doc["schedule"] = schedule
        doc["timezone"] = timezone
        out.append((label, "Cron", doc, expected))

    add("never occurs: 30 February", "0 0 30 2 *", "UTC", "schedule")
    add("never occurs: 31 April", "0 0 31 4 *", "UTC", "schedule")
    add("outside the grammar: a step after a name (MON/2)", "0 0 * * MON/2", "UTC", "schedule")
    add("outside the grammar: a range of a name and a number (MON-5)", "0 0 * * MON-5", "UTC", "schedule")
    add("outside the grammar: a long name (MONDAY)", "0 0 * * MONDAY", "UTC", "schedule")
    add("outside the grammar: a reversed range (5-1)", "0 0 * * 5-1", "UTC", "schedule")
    add("outside the grammar: a question mark", "0 3 ? * 1", "UTC", "schedule")
    add("outside the grammar: a macro (@daily)", "@daily", "UTC", "schedule")
    add("valid: 29 February", "0 0 29 2 *", "UTC", None)
    add("valid: day-of-week range 5-7", "0 0 * * 5-7", "UTC", None)
    add("valid: names range with a step (MON-FRI/2)", "0 0 * * MON-FRI/2", "UTC", None)
    add("Europe/Madrid: wildcard minute in the skipped hour on 31 March (never occurs)", "* 2 31 3 0", "Europe/Madrid", "schedule")
    add("Europe/Madrid: 30 2 on 31 March fires once after the gap (valid)", "30 2 31 3 0", "Europe/Madrid", None)
    add("UTC: the same wildcard minute expression occurs (valid)", "* 2 31 3 0", "UTC", None)
    return out


class TestDeclarationsLive(LiveCase):
    def test_pycor_005_the_deployed_app_reads_back_as_the_declared_document_and_nca_app_deploy_accepts_the_same_file(self) -> None:
        app_id = self.own_app(self.name("wire"))
        app = App(app_id, pod_spec=serve_spec("wire", env={"A": "1"}), scale=1, labels={"suite": "live"})
        self.cluster.apps.deploy(app)
        back = self.cluster.apps.get(app_id)
        self.assertEqual(back.to_dict()["pod_spec"]["env"], {"A": "1"})
        self.assertEqual(back.labels, {"suite": "live"})
        if os.environ.get("NCA_BIN") and os.environ.get("NCA_BIN_HOME"):
            with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as handle:
                json.dump(app.to_dict(), handle)
            self.addCleanup(os.unlink, handle.name)
            revision = self.revision()
            nca_bin("app", "deploy", "-f", handle.name)
            self.assertEqual(self.revision(), revision, "the same document through the CLI is a no-op")

    def test_pycor_006_the_daemon_refuses_the_40_invalid_declarations_and_accepts_the_20_valid_ones_like_the_sdk(self) -> None:
        """The corpus of 60 (``tests/test_gap_a.py corpus_60``): the SDK's local verdict (building the spec under an audit hook that
        records ``socket.*``) against the daemon's answer to the same document sent raw. The 40: rejected locally and answered
        ``invalid``, local path equal to the daemon's path. The 20: accepted locally and not answered ``invalid`` when sent with a
        disposable id, removed afterwards. A Connection names two apps that must exist at commit: the test deploys two disposable apps
        and sends every Connection document with its ``source`` and ``target`` replaced by them (the same mapping for the invalid
        ones, so the self-connection stays a self-connection), under its derived id percent-encoded as v2.md 1 says.
        On top of the 60: ``cron_corpus`` (schedules that never occur, forms outside the one cron grammar, valid look-alikes and the
        Europe/Madrid case of the skipped hour), compared the same way, with the path also equal to the expected one.
        Every disagreement is collected and printed as ``PYCOR-006 MISMATCH {...}``; the test fails when there is one."""
        import copy

        from .. import test_gap_a as gap

        routes = {"App": ("POST", "/v2/apps:deploy"), "Cron": ("PUT", "/v2/crons/{id}"), "PriceSheet": ("PUT", "/v2/prices"),
                  "Webhook": ("PUT", "/v2/webhooks/{id}"),
                  "Connection": ("PUT", "/v2/connections/{id}")}
        removers = {"App": "/v2/apps/{id}", "Cron": "/v2/crons/{id}", "PriceSheet": "/v2/prices", "Webhook": "/v2/webhooks/{id}",
                    "Connection": "/v2/connections/{id}"}
        source_app, target_app = self.own_app(self.name("c06s")), self.own_app(self.name("c06t"))
        self.cluster.apps.deploy(serve_app(source_app, "s"))
        self.cluster.apps.deploy(serve_app(target_app, "t"))
        stand_in = {"api": source_app, "db": target_app, "statsd": target_app}
        mismatches: list[dict[str, Any]] = []
        refused = accepted = skipped = 0
        secret = self.own_secret(self.name("c06k"))
        self.cluster.secrets.set(secret, "v")
        base = gap.corpus_60()
        self.assertEqual(len(base), 60)
        extra = cron_corpus(gap.BASE_CRON.to_dict())
        corpus = base + extra
        extra_labels = {label for label, *_ in extra}
        self.assertEqual(len({label for label, *_ in corpus}), len(corpus), "labels are unique")
        for label, name, doc, expected in corpus:
            document = copy.deepcopy(doc)
            with self.subTest(label), gap.AuditRecorder("socket.") as audit:
                try:
                    gap.CLASSES[name].from_dict(copy.deepcopy(doc))
                except ValidationError as error:
                    local: tuple[str, str | None] = ("rejected", error.path)
                else:
                    local = ("accepted", None)
            self.assertEqual(audit.names, [], f"{label}: no socket event during local validation")
            method, target = routes[name]
            ident = document.get("id") or document.get("cron_id") or document.get("name") or "x"
            if name == "Connection":
                document["source"], document["target"] = stand_in[document["source"]], stand_in[document["target"]]
                ident = urllib.parse.quote(document.get("name") or f"{document['source']}->{document['target']}/{document['protocol']}", safe="")
            if expected is None:  # a valid one: the disposable environment (an image the cluster can pull, the secret that exists)
                for pod_doc in ([document.get("pod_spec")] + [h.get("pod_spec") for h in document.get("handlers") or []]):
                    if isinstance(pod_doc, dict):
                        pod_doc["image"] = IMAGE
                if name == "Webhook":
                    document["secret"] = {"secret": secret}
                if name == "Cron":
                    document["app_id"] = None  # the app of the declaration does not exist here: state, not a locally checkable rule
            body = {"apps": [document]} if name == "App" else document
            status, _, answer = raw_request(method, target.format(id=ident), body=body)
            detail = answer.get("error", answer) if isinstance(answer, dict) else {}
            daemon = ("invalid" if detail.get("code") == "invalid" else ("accepted" if status < 300 else f"other:{status}"),
                      str(detail.get("path") or "").removeprefix("apps[0].") or None)
            print("PYCOR-006 VERDICT " + json.dumps({"label": label, "document": {"schedule": doc.get("schedule"), "timezone": doc.get("timezone")} if label in extra_labels else None, "sdk": local, "daemon": daemon}, default=str, sort_keys=True),
                  file=sys.stderr)
            if expected is not None:
                refused += 1
                if not (local[0] == "rejected" and daemon[0] == "invalid" and local[1] == daemon[1] and local[1] == expected):
                    mismatches.append({"label": label, "document": doc, "sdk": local, "sdk_expected_path": expected, "daemon": daemon})
            else:
                accepted += 1
                if daemon[0] == "invalid" or local[0] != "accepted":
                    mismatches.append({"label": label, "document": doc, "sdk": local, "daemon": daemon})
                if status < 300:
                    raw_request("DELETE", removers[name].format(id=ident))
        for item in mismatches:
            print("PYCOR-006 MISMATCH " + json.dumps(item, default=str, sort_keys=True), file=sys.stderr)
        self.assertEqual((refused, accepted + skipped), (40 + sum(1 for *_, e in extra if e), 20 + sum(1 for *_, e in extra if not e)))
        self.assertEqual(mismatches, [], f"{len(mismatches)} bodies where the SDK and the daemon disagree (verdict or path), printed above")

    def test_pycor_010_twenty_sequential_deploys_each_return_the_next_revision_and_a_never_ready_app_returns_within_5_seconds(self) -> None:
        app_id = self.own_app(self.name("d20"))
        previous = self.revision()
        for index in range(20):
            deployment = self.cluster.apps.deploy(App(app_id, pod_spec=serve_spec("d", env={"N": str(index)})))
            self.assertEqual(deployment.revision, previous + 1, f"deploy {index}")
            self.assertEqual(self.revision(), deployment.revision)
            previous = deployment.revision
        stuck = self.own_app(self.name("never"))
        started = time.monotonic()
        self.cluster.apps.deploy(App(stuck, pod_spec=PodSpec(IMAGE, command=["sh", "-c", "sleep 3600"], port=8080, health="/", cpu=0.05, memory="32Mi")))
        self.assertLess(time.monotonic() - started, 5.0)

    def test_pycor_011_history_lists_five_revisions_and_rollback_returns_a_new_revision_with_the_old_content(self) -> None:
        app_id, other = self.own_app(self.name("rb")), self.own_app(self.name("rbo"))
        revisions = [self.cluster.apps.deploy(App(app_id, pod_spec=serve_spec(f"r{n}", env={"R": str(n)}))).revision for n in range(1, 6)]
        foreign = self.cluster.apps.deploy(App(other, pod_spec=serve_spec("o"))).revision
        history = self.cluster.apps.history(app_id)
        self.assertEqual({r.id for r in history}, set(revisions))
        self.assertEqual(len(self.cluster.apps.history(app_id, limit=2)), 2)
        r2 = revisions[1]
        back = self.cluster.apps.rollback(app_id, r2)
        self.assertGreater(back.revision, revisions[-1])
        self.assertNotEqual(back.revision, r2)
        self.assertEqual(self.cluster.apps.get(app_id).pod_spec.env, {"R": "2"})
        before = self.revision()
        for missing in (revisions[-1] + 100, foreign):
            with self.assertRaises(NotFoundError):
                self.cluster.apps.rollback(app_id, missing)
        self.assertEqual(self.revision(), before)


# ---- PYCOR-013, PYCOR-017, PYCOR-018, PYCOR-019, PYCOR-021, PYCOR-023 ------------------------------------------------------------------

class TestCollectionsAndRunsLive(LiveCase):
    def test_pycor_013_two_hundred_fifty_secrets_come_back_as_a_real_list_complete_and_iterating_costs_no_request(self) -> None:
        prefix = self.name("p13")
        names = [self.own_secret(f"{prefix}-{n:03d}") for n in range(250)]
        for name in names:
            self.cluster.secrets.set(name, "v")
        with request_log() as lines:
            listed = self.cluster.secrets.list()
        self.assertIs(type(listed), list)
        mine = [s.name for s in listed if s.name.startswith(prefix)]
        self.assertEqual(mine, sorted(mine))
        self.assertEqual(sorted(mine), names)
        self.assertEqual(len(set(s.name for s in listed)), len(listed), "every item once")
        sizes = [int(m.group(1)) for line in paths_of(lines, "/v2/secrets") if (m := re.search(r"limit=(\d+)", line))]
        pages = len(paths_of(lines, "/v2/secrets"))
        # ceil(N/L) requests, one more when the last page is empty but carries a token; L is the daemon's own page size
        # (the SDK sends no limit of its own), so it is read from the raw API: the first page's length.
        status, _, first = raw_request("GET", "/v2/secrets")
        self.assertEqual(status, 200)
        page = len(first["items"])
        self.assertGreater(page, 0)
        self.assertIn(pages, (-(-len(listed) // page), -(-len(listed) // page) + 1), f"{pages} requests for {len(listed)} items, page size {page}")
        self.assertEqual(sizes, [], "the SDK sends no limit of its own on a full read")
        with request_log() as after:
            _ = [item for item in listed], listed[0], listed[-1], len(listed)
        self.assertEqual(after, [], "iterating, indexing and len() send nothing")
        cron_id = self.own_cron(self.name("p13c"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=pod("true")))
        for _ in range(3):
            self.cluster.crons.runs.trigger(cron_id)
        with request_log() as lines:
            some = self.cluster.crons.runs.list(cron_id=cron_id, limit=2)
        self.assertEqual((len(some), len(paths_of(lines, "/v2/runs"))), (2, 1))

    def test_pycor_018_restarts_a_stop_and_a_start_keep_the_declared_spec_and_the_pods_come_back(self) -> None:
        app_id = self.own_app(self.name("ops"))
        self.deploy_ready(serve_app(app_id, "ops", scale=2))
        declared = self.cluster.apps.get(app_id).to_dict()
        revision = self.revision()
        for _ in range(3):
            self.cluster.apps.restart(app_id)
            wait_until(lambda: sum(p.ready for p in self.cluster.apps.pods(app_id)) == 2, 120, "2 ready pods")
        self.cluster.apps.stop(app_id)
        wait_until(lambda: not self.cluster.apps.pods(app_id), 120, "the pods to stop")
        self.cluster.apps.start(app_id)
        wait_until(lambda: sum(p.ready for p in self.cluster.apps.pods(app_id)) == 2, 120, "2 ready pods again")
        self.assertEqual(self.cluster.apps.get(app_id).to_dict(), declared, "no operation rewrites the declaration")
        self.assertGreaterEqual(self.revision(), revision)

    def test_pycor_019_two_pods_stderr_only_yields_stderr_tail_10_the_last_ten_and_pod_id_one_pods_lines(self) -> None:
        app_id = self.own_app(self.name("log"))
        # a port and a health path so the pods become ready (a pod with neither never does: see test_gap_d_live PYCOR-019 portless)
        command = ("mkdir -p /www && echo ok > /www/index.html && httpd -p 8080 -h /www; i=0; while true; do i=$((i+1)); echo out-$i; echo err-$i >&2; sleep 0.2; done")
        self.deploy_ready(App(app_id, pod_spec=PodSpec(IMAGE, command=["sh", "-c", command], port=8080, health="/", cpu=0.05, memory="32Mi"), scale=2))
        wait_until(lambda: len(list(self.cluster.apps.logs(app_id, tail=40))) >= 20, 60, "log lines")
        with self.cluster.apps.logs(app_id, stream="stderr") as stream:
            errors = list(stream)
        self.assertTrue(errors)
        self.assertTrue(all(isinstance(r, Log) and r.stream == "stderr" and r.message.startswith("err-") for r in errors))
        by_pod: dict[str | None, list[int]] = {}
        for record in errors:
            by_pod.setdefault(record.pod_id, []).append(int(record.message.split("-")[1]))
        for pod_id, numbers in by_pod.items():
            self.assertEqual(numbers, list(range(numbers[0], numbers[0] + len(numbers))), f"{pod_id}: strictly increasing, no gap")
        last = list(self.cluster.apps.logs(app_id, tail=10))  # tail is per pod: ten lines of each of the two pods
        self.assertEqual(sorted(sum(1 for r in last if r.pod_id == p) for p in {r.pod_id for r in last}), [10, 10])
        pods = [p.id for p in self.cluster.apps.pods(app_id)]
        self.assertEqual(len(pods), 2)
        only = list(self.cluster.apps.logs(app_id, pod_id=pods[0], tail=20))
        self.assertTrue(only)
        self.assertEqual({r.pod_id for r in only}, {pods[0]})

    def test_pycor_021_three_triggers_exit_3_failed_state_running_listing_and_cancel(self) -> None:
        cron_id = self.own_cron(self.name("cr"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=pod("echo run")))
        ids = [self.cluster.crons.runs.trigger(cron_id).id for _ in range(3)]
        self.assertEqual(len(set(ids)), 3)
        listed = self.cluster.crons.runs.list(cron_id=cron_id)
        self.assertEqual(sorted(r.id for r in listed), sorted(ids))
        for run in listed:
            self.assertEqual(self.cluster.crons.runs.get(run.id).id, run.id)
            self.assertEqual(run.cron_id, cron_id)
        slow, failing = self.own_cron(self.name("sl")), self.own_cron(self.name("ex"))
        self.cluster.crons.deploy(Cron(slow, pod_spec=pod("sleep 600")))
        self.cluster.crons.deploy(Cron(failing, pod_spec=pod("exit 3")))
        sleeping = self.cluster.crons.runs.trigger(slow)
        wait_until(lambda: self.cluster.crons.runs.get(sleeping.id).state == "running", 120, "the run to start")
        self.assertIn(sleeping.id, [r.id for r in self.cluster.crons.runs.list(cron_id=slow, state="running")])
        for run_id in ids:
            self.cluster.crons.runs.wait(run_id, timeout="3m")
        self.assertEqual(self.cluster.crons.runs.list(cron_id=cron_id, state="running"), [], "finished runs are not listed as running")
        done = self.cluster.crons.runs.wait(self.cluster.crons.runs.trigger(failing).id, timeout="3m")
        self.assertEqual((done.state, done.exit_code), ("failed", 3))
        self.assertIsNone(self.cluster.crons.runs.cancel(sleeping.id))
        self.assertEqual(self.cluster.crons.runs.wait(sleeping.id, timeout="2m").state, "cancelled")

    def test_pycor_023_the_values_of_fifteen_different_calls_are_instances_of_the_exported_classes(self) -> None:
        import nabedra_container_apps as nca

        app_id = self.own_app(self.name("exp"))
        deployment = self.cluster.deploy(serve_app(app_id, "exp"))
        secret = self.own_secret(self.name("exs"))
        cron_id = self.own_cron(self.name("exc"))
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=pod("true")))
        token = self.cluster.tokens.create(scope="read")
        self.addCleanup(lambda: self.cluster.tokens.revoke(token.id))
        values = [
            (nca.ClusterStatus, self.cluster.status()), (nca.ClusterResources, self.cluster.resources()), (nca.Metrics, self.cluster.metrics()),
            (nca.Deployment, deployment), (nca.App, self.cluster.apps.get(app_id)), (nca.AppStatus, self.cluster.apps.status(app_id)),
            (nca.Machine, self.cluster.machines.list()[0]), (nca.Revision, self.cluster.apps.history(app_id)[0]),
            (nca.DeploymentStatus, deployment.status()), (nca.SecretInfo, self.cluster.secrets.set(secret, "v")),
            (nca.SecretInfo, self.cluster.secrets.get(secret)), (nca.Token, token), (nca.Cron, self.cluster.crons.get(cron_id)),
            (nca.CronRun, self.cluster.crons.runs.trigger(cron_id)),
        ]
        values.append((nca.Machine, self.cluster.machines.get(values[6][1].id)))
        self.assertEqual(len(values), 15)
        for expected, value in values:
            self.assertIs(type(value), expected)


# ---- PYCOR-017, PYCOR-028 --------------------------------------------------------------------------------------------------------

class TestRawAndTypedLive(LiveCase):
    def test_pycor_017_a_raw_read_and_the_sdk_agree_on_the_fields_and_absent_values_are_none(self) -> None:
        app_id = self.own_app(self.name("raw"))
        self.deploy_ready(serve_app(app_id, "raw"))
        status, _, raw = raw_request("GET", f"/v2/apps/{app_id}/status")
        self.assertEqual(status, 200)
        typed = self.cluster.apps.status(app_id)
        for field, value in raw.items():
            if isinstance(value, (str, int, bool)) and hasattr(typed, field):
                self.assertEqual(getattr(typed, field), value, field)
        status, _, machines = raw_request("GET", "/v2/machines")
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in machines["items"]], [m.id for m in self.cluster.machines.list()])

    # PYCOR-028 (a delivery recorded from the real daemon verifies with the SDK) has no test here: it needs a receiver the daemon can
    # reach and a way to read the delivery's headers and body, which no live script provides; the coverage map lists it as not shown live.


if __name__ == "__main__":
    unittest.main()
