"""Gap tests of slice A: the pass criteria of 23 launch-blocker records that no earlier test shows.

Records covered (launch blockers): PYCMP-001, PYCMP-002, PYCMP-003, PYCMP-004, PYCMP-005, PYCMP-008, PYCOR-001, PYCOR-005,
PYCOR-006, PYCOR-010, PYCOR-011, PYCOR-012, PYCOR-013, PYCOR-017, PYCOR-018, PYCOR-019, PYCOR-021, PYCOR-023, PYCOR-024,
PYCOR-025, PYCOR-026, PYCOR-027, PYCOR-028.

Every test goes through the public SDK against the scripted fake endpoint (``support``). A test that has a negative control
in the record (a build that must fail) plays it as a *mutation*: a ``mock.patch`` of one private attribute that makes the
SDK behave as the wrong build would, and shows that the same check fails there. That is a use of the product's own code,
not a unit test of a private helper. The criteria that can only be shown on real machines are in ``live/test_gap_a_live.py``.
Where a record and a later decision disagree the decision holds (see the coverage map ``notes/coverage/u8-sdk-a.md``).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import hashlib
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import App, Cluster, Connection, Cron, PodSpec, Price, PriceSheet, Secret, Webhook
from nabedra_container_apps import _transport, errors as errors_module, specs as specs_module
from support import (
    AuditRecorder, Cut, Drop, FakeCase, FakeCluster, FakeDaemon, Raw, Reply, Stream, error, exception_text, fast_backoff, leaks,
    make_key, ok, pki, unavailable, unknown_outcome,
)
from support import fixtures as fx

UTC = timezone.utc
HERE = Path(__file__).resolve().parent
SDK_ROOT = HERE.parent  # sdk/python
REPO_ROOT = SDK_ROOT.parent.parent


def web(app_id: str = "web", image: str = "nginx:1", **kw: Any) -> App:
    return App(app_id, pod_spec=PodSpec(image=image, memory="64Mi"), **kw)


def paths(fake: FakeCluster) -> list[str]:
    """The paths of the requests the fake received, in order (the handshake included)."""
    return [r.path for r in fake.requests]


# ══ PYCOR-001: any reachable trusted controller serves every call ═══════════════════════════════════════════════════


class SingleEndpointTests(FakeCase):
    """Three controllers (three fake endpoints in front of ONE daemon model, as followers forward to the leader) and a
    ``Cluster`` per entry point. ``accepted`` of each fake is the counting proxy of the record: TCP connections opened."""

    LEADER = 0

    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.members = [self.fake, self.new_fake(), self.new_fake()]
        self.key = self.fake.api_key.text
        ids = ["00000000000000a1", "00000000000000a2", "00000000000000a3"]
        machines = [
            dict(fx.MACHINE, id=mid, address=f"{member.host}:{member.port}", role="controller",
                 raft_role="leader" if index == self.LEADER else "follower")
            for index, (member, mid) in enumerate(zip(self.members, ids))
        ]
        for member, mid in zip(self.members, ids):
            member.info_doc["machine_id"] = mid
            member.accepted_keys.add(self.key)  # one key, the same on every controller
            member.on("GET", "/v2/machines", fx.page(*machines))
            member.fallback = self.daemon.handle  # a follower relays writes to the leader: one model for all
        self.machines = machines

    def client(self, entry: int) -> Cluster:
        return self.cluster(self.members[entry], api_key=self.key)

    def accepted(self) -> list[int]:
        return [member.accepted for member in self.members]

    def foreign(self, entry: int, before: list[int], expected_extra: dict[int, int] | None = None) -> dict[int, int]:
        """Connections the other members accepted since ``before`` beyond what the test itself opened on them."""
        extra = expected_extra or {}
        now = self.accepted()
        return {i: now[i] - before[i] - extra.get(i, 0) for i in range(3) if i != entry and now[i] - before[i] - extra.get(i, 0)}

    def test_pycor_001_each_controller_serves_every_call_and_no_other_member_is_contacted(self) -> None:
        for entry in range(3):
            with self.subTest(f"entry controller {entry}" + (" (leader)" if entry == self.LEADER else " (follower)")):
                before = self.accepted()
                client = self.client(entry)
                app_id = f"entry{entry}"
                secret = f"s{entry}"
                self.assertTrue(client.status().quorum_available)
                deployment = client.apps.deploy(web(app_id, image=f"nginx:{entry + 1}"))
                self.assertEqual(deployment.action, "created")
                # the revision read through ANOTHER controller equals the one the deploy returned
                other = (entry + 1) % 3
                cross_before = self.accepted()[other]
                with Cluster(self.members[other].endpoint, api_key=self.key) as cross:
                    self.assertEqual(cross.status().revision, deployment.revision)
                    self.assertEqual(cross.apps.get(app_id).pod_spec.image, f"nginx:{entry + 1}")
                cross_connections = self.members[other].accepted - cross_before
                self.assertGreaterEqual(cross_connections, 1)
                self.assertEqual(client.apps.get(app_id).id, app_id)
                self.assertEqual(client.secrets.set(secret, "v").name, secret)
                client.apps.remove(app_id)
                self.assertNotIn(app_id, self.daemon.apps)
                # the counting proxy: connections to any member but the entry point, beyond the cross-check's own
                self.assertEqual(self.foreign(entry, before, {other: cross_connections}), {})
                # every request of this client reached its own entry point (and the daemon applied them once)
                self.assertGreaterEqual(self.members[entry].accepted - before[entry], 1)
        self.assertEqual(self.daemon.effects["revision"], 6, "three deploys and three removes, each applied once")

    def test_pycor_001_the_contacted_controller_is_not_asked_for_the_leader_nor_for_any_topology(self) -> None:
        client = self.client(1)
        client.status()
        client.apps.deploy(web())
        client.apps.remove("web")
        for request in self.members[1].requests:
            self.assertNotIn(request.path, ("/v2/machines",), "the SDK never reads the member list to pick a controller")
        for other in (0, 2):
            self.assertEqual(self.members[other].requests, [])
            self.assertEqual(self.members[other].accepted, 0)

    def test_pycor_001_the_constructor_takes_one_endpoint_and_no_list_of_members(self) -> None:
        import inspect

        parameters = inspect.signature(Cluster).parameters
        self.assertEqual(list(parameters), ["endpoint", "api_key", "timeout"])
        for bad in ([self.members[0].endpoint], (self.members[0].endpoint, self.members[1].endpoint)):
            with self.subTest(type(bad).__name__):
                with self.assertRaises(nca.ValidationError):
                    Cluster(bad, api_key=self.key)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            Cluster(self.members[0].endpoint, self.members[1].endpoint, api_key=self.key)  # type: ignore[call-arg]

    def test_pycor_001_without_quorum_a_write_raises_unavailable_or_transport_and_never_succeeds(self) -> None:
        survivor = self.members[2]
        survivor.on("GET", "/v2/apps", fx.page())
        client = self.client(2)
        before = client.apps.list()
        survivor.on("PUT", "/v2/apps/web", unavailable("no leader"))
        with fast_backoff(), self.assertRaises(nca.ContainerAppsError) as caught:
            client.apps.deploy(web())
        self.assertIs(type(caught.exception), nca.UnavailableError, "the survivor answered unavailable")
        self.assertEqual(caught.exception.code, "unavailable")
        self.assertEqual(self.daemon.apps, {}, "nothing was applied")
        survivor.on("PUT", "/v2/apps/web", Drop())
        with fast_backoff(), self.assertRaises(nca.ContainerAppsError) as caught:
            client.apps.deploy(web())
        self.assertIs(type(caught.exception), nca.TransportError, "the survivor did not answer")
        self.assertEqual(self.daemon.apps, {})
        self.assertEqual(client.apps.list(), before, "apps.list shows no change")

    def test_pycor_001_negative_control_a_build_that_follows_the_leader_is_seen_by_the_counting_proxy(self) -> None:
        """The mutant reads ``leader_id`` from ``status()`` and connects to that member: the follower's client then makes
        the leader accept connections, so the measurement of the test above is not zero (it would fail)."""
        follower = 1
        before = self.accepted()
        client = self.client(follower)
        status = client.status()
        leader = next(m for m in self.machines if m["id"] == status.leader_id)
        with Cluster(leader["address"], api_key=self.key) as followed:
            followed.apps.deploy(web("followed"))
        self.assertEqual(self.foreign(follower, before), {self.LEADER: self.members[self.LEADER].accepted - before[self.LEADER]})
        self.assertGreaterEqual(self.members[self.LEADER].accepted - before[self.LEADER], 1)


# ══ PYCMP-001: SDK and daemon API versions must match ══════════════════════════════════════════════════════════════════


class VersionTests(FakeCase):
    SDK = nca.__version__

    def test_pycmp_001_matching_majors_proceed_whatever_the_minor_and_patch(self) -> None:
        for version in ("1.1.0", "1.1.7", "1.4.0", "1.99.99"):
            with self.subTest(version):
                fake = self.new_fake()
                fake.info_doc["daemon_version"] = version
                fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
                client = self.cluster(fake)
                self.assertEqual(client.status().id, fx.CLUSTER_STATUS["id"])
                self.assertEqual(paths(fake), ["/v2/info", "/v2/cluster/status"], "one compatibility read, no machine listing")
                self.assertEqual(client.status().revision, 42)

    def test_pycmp_001_other_majors_raise_unavailable_incompatible_api_naming_both_versions_and_stay_unusable(self) -> None:
        for version in ("0.9.0", "2.0.0", "3.1.0"):
            for api_version in (2, 3):
                with self.subTest(f"daemon {version}, admin API {api_version}"):
                    fake = self.new_fake()
                    fake.info_doc.update({"daemon_version": version, "api_version": api_version})
                    client = self.cluster(fake)
                    with self.assertRaises(nca.ContainerAppsError) as first:
                        client.status()
                    self.assertIs(type(first.exception), nca.UnavailableError, "exactly this class")
                    self.assertEqual(first.exception.code, "incompatible_api")
                    message = first.exception.message
                    self.assertIn(self.SDK, message, "the SDK version")
                    self.assertIn(version, message, "the daemon version")
                    self.assertRegex(message, r"use .*matches nca " + re.escape(version), "the version to use")
                    self.assertEqual(paths(fake), ["/v2/info"], "no request after the compatibility read")
                    # the same error from later calls (reads and a write), with no further I/O
                    for later in (lambda: client.status(), lambda: client.apps.list(), lambda: client.apps.deploy(web()),
                                  lambda: client.secrets.set("a", "b")):
                        with self.assertRaises(nca.UnavailableError) as again:
                            later()
                        self.assertEqual((again.exception.code, again.exception.message), ("incompatible_api", message))
                    self.assertEqual(paths(fake), ["/v2/info"])
                    self.assertEqual(fake.accepted, 1)

    def test_pycmp_001_a_1_0_0_daemon_answers_v1_with_410_and_v2_with_404_and_no_v1_request_is_ever_sent(self) -> None:
        self.fake.on("GET", "/v2/info", error(404, "not_found", "no such route"))
        self.fake.fallback = lambda r: error(410, "incompatible_api", "admin API v1 is retired") if r.path.startswith("/v1") else None
        client = self.cluster()
        with self.assertRaises(nca.ContainerAppsError) as first:
            client.status()
        self.assertIs(type(first.exception), nca.UnavailableError)
        self.assertEqual(first.exception.code, "incompatible_api")
        self.assertIn(self.SDK, first.exception.message)
        self.assertIn("1.0", first.exception.message, "names the release to use")
        self.assertIn("nabedra-container-apps 1.0", first.exception.message)
        with self.assertRaises(nca.UnavailableError) as second:
            client.apps.list()
        self.assertEqual(second.exception.message, first.exception.message)
        self.assertEqual(paths(self.fake), ["/v2/info"])
        self.assertFalse([r for r in self.fake.requests if r.path.startswith("/v1")], "no request of an incompatible shape")

    def test_pycmp_001_a_410_incompatible_api_on_the_first_or_a_later_call_raises_the_same_error(self) -> None:
        # the very first call (the handshake itself answered 410)
        self.fake.on("GET", "/v2/info", error(410, "incompatible_api", "this daemon serves another version"))
        client = self.cluster()
        with self.assertRaises(nca.UnavailableError) as caught:
            client.status()
        self.assertEqual(caught.exception.code, "incompatible_api")
        self.assertEqual(paths(self.fake), ["/v2/info"])
        # a later call
        later = self.new_fake()
        later.on("GET", "/v2/apps", error(410, "incompatible_api", "upgraded in place"))
        later.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
        client = self.cluster(later)
        client.status()
        with self.assertRaises(nca.UnavailableError) as caught:
            client.apps.list()
        self.assertIs(type(caught.exception), nca.UnavailableError)
        self.assertEqual(caught.exception.code, "incompatible_api")
        self.assertIn(self.SDK, caught.exception.message)
        count = len(later.requests)
        with self.assertRaises(nca.UnavailableError) as again:
            client.status()
        self.assertEqual(again.exception.message, caught.exception.message)
        self.assertEqual(len(later.requests), count, "the client is unusable: no request is sent")

    def test_pycmp_001_negative_control_a_build_without_the_check_proceeds_against_the_2_0_0_daemon(self) -> None:
        def daemon_2_0_0() -> Cluster:
            fake = self.new_fake()
            fake.info_doc.update({"daemon_version": "2.0.0", "api_version": 2})
            fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
            return self.cluster(fake)

        with self.assertRaises(nca.UnavailableError):
            daemon_2_0_0().status()
        with mock.patch.object(_transport, "_major", lambda version: None):  # the build without the comparison
            self.assertEqual(daemon_2_0_0().status().revision, 42, "it goes on: the assertions above would fail on it")


# ══ PYCMP-002: each API error code maps to one class ═══════════════════════════════════════════════════════════════════

CODES: list[tuple[int, str, type[Exception]]] = [
    (401, "unauthenticated", nca.AuthenticationError), (403, "forbidden", nca.ForbiddenError),
    (404, "not_found", nca.NotFoundError), (409, "conflict", nca.ConflictError), (400, "invalid", nca.ValidationError),
    (503, "unavailable", nca.UnavailableError), (504, "unknown_outcome", nca.UnknownOutcomeError),
]
# (name, method, path, call, non-repeatable write): a 504 reaches the caller as UnknownOutcomeError only for a non-repeatable
# write; a read or a repeatable write that got only 504 raises TransportError (v2.md 6.2 table, PYFT-011), not a mapping fault.
TEN_ROUTES: list[tuple[str, str, str, Callable[[Cluster], Any], bool]] = [
    ("cluster.status", "GET", "/v2/cluster/status", lambda c: c.status(), False),
    ("apps.get", "GET", "/v2/apps/web", lambda c: c.apps.get("web"), False),
    ("apps.list", "GET", "/v2/apps", lambda c: c.apps.list(), False),
    ("apps.deploy", "PUT", "/v2/apps/web", lambda c: c.apps.deploy(web()), False),
    ("apps.remove", "DELETE", "/v2/apps/web", lambda c: c.apps.remove("web"), False),
    ("secrets.set", "PUT", "/v2/secrets/token", lambda c: c.secrets.set("token", "value"), False),
    ("crons.runs.trigger", "POST", "/v2/crons/nightly/runs", lambda c: c.crons.runs.trigger("nightly"), True),
    ("tokens.revoke", "DELETE", "/v2/tokens/abc123", lambda c: c.tokens.revoke("abc123"), False),
    ("machines.get", "GET", "/v2/machines/00000000000000a1", lambda c: c.machines.get("00000000000000a1"), False),
    ("images.resolve", "POST", "/v2/images:resolve", lambda c: c.images.resolve("nginx:1"), False),
    ("apps.rollback", "POST", "/v2/apps/web:rollback", lambda c: c.apps.rollback("web", 3), True),
    ("apps.logs (stream)", "GET", "/v2/apps/web/logs", lambda c: list(c.apps.logs("web")), False),
]


class ErrorMappingGap(FakeCase):
    def raised(self, route: tuple[str, str, str, Callable[[Cluster], Any], bool], reply: Reply) -> nca.ContainerAppsError:
        _, method, path, run, _ = route
        fake = self.new_fake()
        fake.on(method, path, reply)
        client = self.cluster(fake)
        with fast_backoff(), self.assertRaises(Exception) as caught:
            run(client)
        self.assertIsInstance(caught.exception, nca.ContainerAppsError)
        return caught.exception  # type: ignore[return-value]

    def matrix(self, codes: list[tuple[int, str, type[Exception]]]) -> dict[type, set[str]]:
        seen: dict[type, set[str]] = {}
        n = 0
        for status, code, cls in codes:
            for route in TEN_ROUTES:
                n += 1
                request_id = f"req_{n:032x}"
                with self.subTest(f"{route[0]} <- {status} {code}"):
                    caught = self.raised(route, error(status, code, f"{code} on {route[0]}", request_id=request_id))
                    want = nca.TransportError if code == "unknown_outcome" and not route[4] else cls
                    self.assertIs(type(caught), want)
                    if want is cls:
                        self.assertEqual((caught.code, caught.status, caught.request_id), (code, status, request_id))
                        self.assertEqual(caught.message, f"{code} on {route[0]}")
                        seen.setdefault(type(caught), set()).add(caught.code)
        return seen

    def test_pycmp_002_each_of_the_7_codes_on_12_routes_and_a_stream_through_the_public_calls(self) -> None:
        """7 codes x (10 routes + rollback + a log stream) = 84 answers, every call a public method. Only ``unknown_outcome`` on a
        read or a repeatable write is not ``UnknownOutcomeError`` (retry table, PYFT-011); the 2 non-repeatable routes show it."""
        seen = self.matrix(CODES)
        self.assertEqual(len(seen), 7, "the 7 codes give 7 distinct classes")
        for cls, codes in seen.items():
            self.assertEqual(len(codes), 1, f"{cls.__name__} carries exactly one code")
        self.assertEqual({next(iter(c)) for c in seen.values()}, {code for _, code, _ in CODES})
        self.assertEqual(sum(1 for r in TEN_ROUTES if r[4]), 2)

    def test_pycmp_002_an_unknown_code_and_a_body_that_is_not_the_error_json_raise_the_base_class_with_the_status(self) -> None:
        for route in TEN_ROUTES:
            with self.subTest(route[0] + " unknown code"):
                caught = self.raised(route, error(418, "teapot", "short and stout"))
                self.assertIs(type(caught), nca.ContainerAppsError)
                self.assertEqual((caught.code, caught.status), ("teapot", 418))
            with self.subTest(route[0] + " non-JSON 502"):
                caught = self.raised(route, Reply(502, raw_body=b"<html>502 Bad Gateway</html>"))
                self.assertIs(type(caught), nca.ContainerAppsError)
                self.assertEqual(caught.status, 502)

    def test_pycmp_002_negative_control_mapping_unavailable_to_transport_error_is_noticed(self) -> None:
        """The 503 reaches the caller through two places (``error_from_wire`` and the retry table); a build that maps the code
        to ``TransportError`` changes both, and the matrix check for the ``unavailable`` row fails on it."""
        route = TEN_ROUTES[0]
        self.assertIs(type(self.raised(route, error(503, "unavailable", "no leader"))), nca.UnavailableError)
        wrong = {**errors_module._BY_CODE, "unavailable": nca.TransportError}  # noqa: SLF001
        with mock.patch.object(errors_module, "_BY_CODE", wrong), mock.patch.object(_transport, "UnavailableError", nca.TransportError):
            caught = self.raised(route, error(503, "unavailable", "no leader"))
        self.assertIs(type(caught), nca.TransportError)
        self.assertIsNot(type(caught), nca.UnavailableError, "the matrix above would fail on this build")


# ══ PYCMP-003: no standard exception escapes a public call ═════════════════════════════════════════════════════════════

from datetime import date  # noqa: E402

RESET, CLOSE = Drop("reset"), Drop("close")
WRONG_TYPES = {"id": 5, "name": None, "revision": "x", "items": [5, "a", None], "next_page_token": 7, "state": [], "apps": "x",
               "changes": {}, "app_id": 3, "resources": "x"}


def _api_faults() -> list[tuple[str, Any]]:
    """Faults played by every route except the handshake: an action, or a function of the request."""
    faults: list[tuple[str, Any]] = [
        ("connection reset", RESET), ("connection closed", CLOSE),
        ("cut inside the headers", Cut(ok({"a": 1}), "mid_head")), ("cut after the headers", Cut(ok({"a": 1}), "head")),
        ("cut inside the body", Cut(ok({"a": 1, "b": [1, 2, 3]}), "mid_body")),
        ("chunked body without its end", Cut(Reply(200, chunks=[b'{"a":', b"1}"]), "before_terminator")),
        ("malformed JSON", Reply(200, raw_body=b"{not json")), ("JSON null", Reply(200, raw_body=b"null")),
        ("a list instead of an object", Reply(200, [1, 2, 3])), ("a string", Reply(200, "x")),
        ("an empty object", Reply(200, {})), ("items that are not a list", Reply(200, {"items": "x", "next_page_token": None})),
        ("every field of the wrong type", Reply(200, WRONG_TYPES)),
        ("invalid UTF-8 body", Reply(200, raw_body=b"\xff\xfe{}")), ("invalid UTF-8 inside a string", Reply(200, raw_body=b'{"name":"\xff\xfe"}')),
        ("an empty body", Reply(200, raw_body=b"")),
        ("not HTTP at all", Raw(b"this is not http\r\n\r\n")), ("an invalid status line", Raw(b"HTTP/1.1 abc OK\r\n\r\n")),
        ("a body shorter than its length", Raw(b"HTTP/1.1 200 OK\r\nContent-Length: 50\r\n\r\nab")),
        ("a bad chunk size", Raw(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\nzz\r\n")),
        ("a redirect", Reply(302, headers={"Location": "https://127.0.0.1:1/elsewhere"})),
        ("a stream of broken lines", Stream(["{bad", "[1]", "null", "7"], end="cut")),
        ("an error envelope of the wrong types", Reply(400, {"error": {"code": 7, "message": []}})),
        ("an unknown code", error(418, "teapot")), ("a non-JSON 502", Reply(502, raw_body=b"<html>bad gateway</html>")),
    ]
    faults += [(f"error {code}", error(status, code, f"the cluster said {code}")) for status, code, _ in CODES]
    return faults


# 8 faults of the handshake and the connection; with the 32 answers above they make the 40 of the record
HANDSHAKE_FAULTS = ["info dropped", "info malformed", "info of the wrong types", "connection refused", "TLS handshake refused",
                    "expired certificate", "certificate of another CA", "certificate for another host"]


def _thirty_calls(c: Cluster) -> list[tuple[str, Callable[[], Any]]]:
    day = date(2026, 12, 1)
    return [
        ("cluster.status", lambda: c.status()), ("cluster.resources", lambda: c.resources()), ("cluster.metrics", lambda: c.metrics()),
        ("cluster.deploy", lambda: c.deploy(web("a"), web("b"))), ("apps.list", lambda: c.apps.list()),
        ("apps.get", lambda: c.apps.get("web")), ("apps.deploy", lambda: c.apps.deploy(web())), ("apps.remove", lambda: c.apps.remove("web")),
        ("apps.start", lambda: c.apps.start("web")), ("apps.stop", lambda: c.apps.stop("web")),
        ("apps.restart", lambda: c.apps.restart("web")), ("apps.status", lambda: c.apps.status("web")),
        ("apps.history", lambda: c.apps.history("web")), ("apps.rollback", lambda: c.apps.rollback("web", 3)),
        ("apps.pods", lambda: c.apps.pods("web")), ("machines.list", lambda: c.machines.list()),
        ("machines.get", lambda: c.machines.get("00000000000000a1")), ("secrets.list", lambda: c.secrets.list()),
        ("secrets.set", lambda: c.secrets.set("a", "b")), ("registries.list", lambda: c.registries.list()),
        ("connections.list", lambda: c.connections.list()), ("crons.list", lambda: c.crons.list()),
        ("crons.runs.trigger", lambda: c.crons.runs.trigger("nightly")), ("crons.runs.get", lambda: c.crons.runs.get("r-1")),
        ("tokens.list", lambda: c.tokens.list()), ("usage.query", lambda: c.usage.query(day, day)),
        ("prices.get", lambda: c.prices.get()), ("webhooks.list", lambda: c.webhooks.list()),
        ("images.resolve", lambda: c.images.resolve("nginx:1")), ("apps.logs", lambda: list(c.apps.logs("web"))),
    ]


def run_calls(endpoint: str, key: str) -> tuple[int, list[str]]:
    """Plays the 30 public calls against ``endpoint``; ``(calls made, descriptions of the exceptions that are not ContainerAppsError)``."""
    escaped: list[str] = []
    made = 0
    with Cluster(endpoint, api_key=key, timeout="5s") as client:
        for name, run in _thirty_calls(client):
            made += 1
            try:
                run()
            except nca.ContainerAppsError:
                pass
            except BaseException as caught:  # noqa: BLE001 - the point of the test
                escaped.append(f"{name}: {type(caught).__module__}.{type(caught).__name__}: {caught}")
    return made, escaped


class NothingEscapesTests(FakeCase):
    def play(self, label: str) -> tuple[int, list[str]]:
        if label in _API:
            fake = self.new_fake()
            action = _API[label]
            fake.fallback = lambda request: action
            return run_calls(fake.endpoint, fake.api_key.text)
        fake = self.new_fake(cert={"expired certificate": "expired", "certificate of another CA": "other_ca",
                                   "certificate for another host": "wrong_san"}.get(label, "good"))
        key = fake.api_key.text
        if label == "info dropped":
            fake.on("GET", "/v2/info", RESET)
        elif label == "info malformed":
            fake.on("GET", "/v2/info", Reply(200, raw_body=b"{nope"))
        elif label == "info of the wrong types":
            fake.on("GET", "/v2/info", {"api_version": "2", "cluster_id": 5, "daemon_version": [], "machine_id": None})
        elif label == "TLS handshake refused":
            fake.refuse_tls = True
        elif label == "connection refused":
            dead = self.new_fake()
            endpoint = dead.endpoint
            dead.stop()
            return run_calls(endpoint, key)
        return run_calls(fake.endpoint, key)

    def test_pycmp_003_forty_faults_against_thirty_public_calls_raise_only_container_apps_errors(self) -> None:
        labels = [name for name, _ in _api_faults()] + HANDSHAKE_FAULTS
        self.assertEqual(len(labels), 40)
        self.assertEqual(len(set(labels)), 40)
        total = 0
        with fast_backoff(0.002):
            results = support.run_parallel(self.play, labels, workers=4)
        for label, result in zip(labels, results):
            with self.subTest(label):
                self.assertNotIsInstance(result, BaseException, result)
                made, escaped = result
                total += made
                self.assertEqual(made, 30)
                self.assertEqual(escaped, [], "a standard exception escaped a public call")
        self.assertEqual(total, 1200)

    def test_pycmp_003_negative_control_an_ssl_error_escaping_the_first_call_is_caught_by_the_check(self) -> None:
        fake = self.new_fake()
        fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
        self.assertEqual(run_calls(fake.endpoint, fake.api_key.text), (30, []))
        with mock.patch.object(_transport.Transport, "_ensure_handshake", side_effect=ssl.SSLError("certificate verify failed")):
            made, escaped = run_calls(fake.endpoint, fake.api_key.text)
        self.assertEqual(made, 30)
        self.assertEqual(len(escaped), 30, "every call now leaks the SSLError, and the check above would fail")
        self.assertIn("ssl.SSLError", escaped[0])


_API = dict(_api_faults())


# ══ shared helpers for the spec records (PYCOR-005, 006, 025, 026, 027) ═══════════════════════════════════════════════

import random  # noqa: E402
from urllib.parse import unquote  # noqa: E402

import test_specs as ts  # noqa: E402  (the corpus and the case tables of the spec tests)
import test_spec_rules_v2 as rules_v2  # noqa: E402
from nabedra_container_apps import Autoscale, Handler, Metric, Route, Volume  # noqa: E402


def serve(fake: FakeCluster, reads: dict[str, Any] | None = None) -> None:
    """The catalogue of example answers (``fixtures.catalogue``), plus ``reads``: exact (unquoted) GET path -> body."""
    answers = reads or {}

    def handle(request: Any) -> Any:
        if request.method == "GET" and unquote(request.path) in answers:
            return ok(answers[unquote(request.path)])
        return fx.catalogue(request)

    fake.fallback = handle


def deploy_spec(client: Cluster, spec: Any, **kw: Any) -> Any:
    """The public deploy call that sends ``spec`` (sub-specs are wrapped into the smallest valid declaration around them)."""
    pod = PodSpec("nginx:1", memory="64Mi")
    if isinstance(spec, App):
        return client.apps.deploy(spec, **kw)
    if isinstance(spec, Cron):
        return client.crons.deploy(spec, **kw)
    if isinstance(spec, Connection):
        return client.connections.deploy(spec, **kw)
    if isinstance(spec, Webhook):
        return client.webhooks.deploy(spec, **kw)
    if isinstance(spec, PriceSheet):
        return client.prices.deploy(spec, **kw)
    if isinstance(spec, PodSpec):
        return client.apps.deploy(App("wrapped", pod_spec=spec), **kw)
    if isinstance(spec, Handler):
        return client.apps.deploy(App("wrapped", handlers=[spec]), **kw)
    if isinstance(spec, Route):
        return client.apps.deploy(App("wrapped", pod_spec=pod, routes=[spec]), **kw)
    if isinstance(spec, Volume):
        return client.apps.deploy(App("wrapped", pod_spec=pod, volumes={"/data": spec}), **kw)
    if isinstance(spec, Autoscale):
        return client.apps.deploy(App("wrapped", pod_spec=pod, scale=spec), **kw)
    if isinstance(spec, Metric):
        return client.apps.deploy(App("wrapped", pod_spec=PodSpec("nginx:1", memory="64Mi", metrics_port=9100),
                                      scale=Autoscale(min=1, max=3, rules=[spec])), **kw)
    if isinstance(spec, Price):
        return client.prices.deploy(PriceSheet(rules=[spec, Price()]), **kw)
    raise AssertionError(f"no deploy call for {type(spec).__name__}")


# ══ PYCOR-005: specs round trip, and the calls that send or return them add, drop and rename nothing ═════════════════


class SpecWireTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        serve(self.fake)
        self.client = self.cluster()
        self.items = ts.corpus()

    def deployables(self) -> list[tuple[str, Any]]:
        return [(label, spec) for label, spec in self.items if isinstance(spec, (App, Cron, Connection, Webhook, PriceSheet))]

    def test_pycor_005_every_deploy_call_sends_exactly_the_to_dict_of_its_argument(self) -> None:
        seen = set()
        for label, spec in self.deployables():
            with self.subTest(label):
                before = len(self.fake.api_requests())
                deploy_spec(self.client, spec)
                sent = self.fake.api_requests()[before:]
                self.assertEqual(len(sent), 1, "one request per spec")
                self.assertEqual(sent[0].method, "PUT")
                self.assertEqual(json.loads(sent[0].body), spec.to_dict())
                seen.add(type(spec))
        self.assertEqual(seen, {App, Cron, Connection, Webhook, PriceSheet})

    def test_pycor_005_a_batch_of_three_apps_is_one_request_with_three_documents(self) -> None:
        apps = [spec for _, spec in self.items if isinstance(spec, App)][:3]
        self.assertEqual(len(apps), 3)
        self.client.deploy(*apps)
        sent = self.fake.api_requests()
        self.assertEqual([(r.method, r.path) for r in sent], [("POST", "/v2/apps:deploy")])
        self.assertEqual(json.loads(sent[0].body), {"apps": [app.to_dict() for app in apps]})

    def test_pycor_005_serving_each_to_dict_as_the_answer_returns_an_equal_object(self) -> None:
        apps = [s for _, s in self.items if isinstance(s, App)]
        crons = [s for _, s in self.items if isinstance(s, Cron)]
        connections = [s for _, s in self.items if isinstance(s, Connection)]
        webhooks = [s for _, s in self.items if isinstance(s, Webhook)]
        sheets = [s for _, s in self.items if isinstance(s, PriceSheet)]
        c = self.client
        for kind, specs, one, many, key in [
            ("apps", apps, lambda s: c.apps.get(s.id), lambda: c.apps.list(), lambda s: f"/v2/apps/{s.id}"),
            ("crons", crons, lambda s: c.crons.get(s.cron_id), lambda: c.crons.list(), lambda s: f"/v2/crons/{s.cron_id}"),
            ("connections", connections, lambda s: c.connections.get(s.id), lambda: c.connections.list(),
             lambda s: f"/v2/connections/{s.id}"),
            ("webhooks", webhooks, lambda s: c.webhooks.get(s.name), lambda: c.webhooks.list(), lambda s: f"/v2/webhooks/{s.name}"),
        ]:
            with self.subTest(kind):
                self.assertGreaterEqual(len(specs), 1)
                serve(self.fake, {key(s): s.to_dict() for s in specs} | {f"/v2/{kind}": fx.page(*[s.to_dict() for s in specs])})
                for s in specs:
                    got = one(s)
                    self.assertIs(type(got), type(s))
                    self.assertEqual(got, s)
                    self.assertEqual(got.to_dict(), s.to_dict())
                self.assertEqual(many(), specs)
        with self.subTest("prices"):
            for sheet in sheets:
                serve(self.fake, {"/v2/prices": sheet.to_dict()})
                self.assertEqual(c.prices.get(), sheet)
                self.assertEqual(c.prices.get().to_dict(), sheet.to_dict())

    def test_pycor_005_the_wire_equality_check_is_not_vacuous_a_handler_without_timeout_fails_it(self) -> None:
        """Negative control: the documented example (fixtures.APP_DOC) read and deployed again is byte-for-byte the document;
        a build whose ``Handler.to_dict`` drops ``timeout`` sends something else."""
        def resent() -> Any:
            app = App.from_dict(copy.deepcopy(fx.APP_DOC))
            before = len(self.fake.api_requests())
            self.client.apps.deploy(app)
            return json.loads(self.fake.api_requests()[before].body)

        self.assertEqual(resent(), fx.APP_DOC)
        original = specs_module.Handler.to_dict

        def dropping(self: Any) -> Any:
            data = original(self)
            data.pop("timeout", None)
            return data

        with mock.patch.object(specs_module.Handler, "to_dict", dropping):
            self.assertNotEqual(resent(), fx.APP_DOC)
            self.assertNotIn("timeout", resent()["handlers"][0])


# ══ PYCOR-006: local validation agrees with the server, first defect in document order ═══════════════════════════════

P_OK = PodSpec("ghcr.io/acme/web:1", port=8080, cpu=0.5, memory="256Mi", health="/h", metrics_port=9100)
BASE_APP = App("web", pod_spec=P_OK, scale=Autoscale(min=1, max=3, rules=[Metric.cpu(target=70)]),
               routes=[Route("web.example.com")], volumes={"/data": Volume("data", type="persistent", size="1Gi")},
               labels={"team": "web"}, handlers=[Handler("app.*", pod_spec=PodSpec("ghcr.io/acme/h:1"), timeout="30s")])
BASE_CRON = Cron("nightly", pod_spec=P_OK, schedule="0 3 * * *", timezone="Europe/Madrid", app_id="reports", retries=2, timeout="1h")
BASE_HOOK = Webhook("ops", url="https://hooks.example.com/x", events=["app.*"], secret=Secret("ops-key"))
BASE_SHEET = PriceSheet(currency="USD", basis="reserved", rules=[Price(match={"tier": "gpu"}, cpu_core_hour="0.04"), Price()])
BASE_CONN = Connection("api", "db")
B = {"App": BASE_APP, "PodSpec": P_OK, "Cron": BASE_CRON, "Handler": Handler("app.*", pod_spec=PodSpec("ghcr.io/acme/h:1"), timeout="30s"),
     "Webhook": BASE_HOOK, "PriceSheet": BASE_SHEET, "Autoscale": Autoscale(min=1, max=3), "Route": Route("web.example.com"),
     "Volume": Volume("data", type="persistent", size="1Gi"), "Connection": BASE_CONN}

# class -> defects in DOCUMENT order: (keys into the document, bad value, the path the error must name)
IN_ORDER: dict[str, list[tuple[tuple[Any, ...], Any, str]]] = {
    "App": [(("id",), "Bad_ID", "id"), (("pod_spec", "image"), "A b", "pod_spec.image"), (("pod_spec", "port"), 0, "pod_spec.port"),
            (("scale",), -1, "scale"), (("routes", 0, "domain"), "BAD", "routes[0].domain")],
    "PodSpec": [(("image",), "A b", "image"), (("port",), 0, "port"), (("cpu",), 0.0005, "cpu"), (("memory",), "1Mi", "memory"),
                (("health",), "h", "health"), (("metrics_port",), 70000, "metrics_port")],
    "Cron": [(("cron_id",), "Bad_ID", "cron_id"), (("pod_spec", "image"), "A b", "pod_spec.image"), (("schedule",), "30s", "schedule"),
             (("timezone",), "not a zone", "timezone"), (("app_id",), "Bad_ID", "app_id"), (("retries",), -1, "retries"),
             (("timeout",), "0s", "timeout")],
    "Handler": [(("event",), "nope.*", "event"), (("pod_spec", "image"), "A b", "pod_spec.image"), (("timeout",), "0s", "timeout")],
    "Webhook": [(("name",), "Bad_Name", "name"), (("url",), "http://h.example.com/x", "url"), (("events",), [], "events"),
                (("secret",), "plain", "secret")],
    "PriceSheet": [(("currency",), "usd", "currency"), (("basis",), "weekly", "basis"), (("rules",), [], "rules")],
    "Autoscale": [(("min",), -1, "min"), (("max",), 0, "max"), (("rules",), [], "rules")],
    "Route": [(("domain",), "Bad", "domain"), (("path",), "a", "path"), (("https",), "yes", "https")],
    "Volume": [(("name",), "Bad_Name", "name"), (("type",), "weird", "type"), (("size",), "0", "size")],
    "Connection": [(("source",), "Bad_ID", "source"), (("target",), "Bad_ID", "target"), (("protocol",), "icmp", "protocol")],
}
CLASSES = {"App": App, "PodSpec": PodSpec, "Cron": Cron, "Handler": Handler, "Webhook": Webhook, "PriceSheet": PriceSheet,
           "Autoscale": Autoscale, "Route": Route, "Volume": Volume, "Connection": Connection}


def put(doc: Any, keys: tuple[Any, ...], value: Any) -> None:
    for key in keys[:-1]:
        doc = doc[key]
    doc[keys[-1]] = value


def shuffled(doc: dict[str, Any], rng: random.Random) -> dict[str, Any]:
    names = list(doc)
    rng.shuffle(names)
    return {name: doc[name] for name in names}


def defective(name: str, depth: int, rng: random.Random | None = None) -> dict[str, Any]:
    """``name``'s valid document with the defects ``depth`` and after it in place, the top-level keys in the caller's order."""
    doc = copy.deepcopy(B[name].to_dict())
    for keys, bad, _ in IN_ORDER[name][depth:]:
        put(doc, keys, bad)
    return shuffled(doc, rng) if rng else doc


def repeated_run_problems(outcomes: list[tuple[str, str]], defects: list[tuple[tuple[Any, ...], Any, str]]) -> list[str]:
    """PYCOR-006's repeated-run check on the ``(path, message)`` answers of repeated runs of one declaration whose defects are
    ``defects`` (in document order): every run names the first path, the message names that path and none of the later ones, and
    every run gives the same answer. Returns what is wrong; empty when the check passes."""
    first, later = defects[0][2], [path for *_, path in defects[1:]]
    answers = sorted(set(outcomes))
    problems = [] if len(answers) == 1 else [f"{len(answers)} different answers in {len(outcomes)} runs"]
    for path, message in answers:
        if path != first:
            problems.append(f"path {path!r}, not the first in document order {first!r}")
        if not message.startswith(f"{first}: ") or any(name in message for name in later):
            problems.append(f"message {message!r} does not name {first!r} alone")
    return problems


# A child process that reads one App declaration through from_dict and prints the (path, message) of the ValidationError, or
# null. argv[1]: the directory the tests imported the package from. stdin: {"declaration", "valid", "mutant"}. With "mutant" it
# first replaces App._read (the reader App.from_dict calls) by the set-order build described in the control below.
SET_ORDER_CHILD = r'''
import json, re, sys
sys.path.insert(0, sys.argv[1])
from nabedra_container_apps import App, ValidationError
job = json.loads(sys.stdin.read())
if job["mutant"]:
    real_read = App._read

    def repair(doc, path, valid):
        keys = [int(k) if k.isdigit() else k for k in re.findall(r"[^.\[\]]+", path)]
        for key in keys[:-1]:
            doc, valid = doc[key], valid[key]
        doc[keys[-1]] = valid[keys[-1]]

    def set_order_read(cls, data, path):
        found, doc = {}, json.loads(json.dumps(data))
        while True:
            try:
                real_read(doc, path)
                break
            except ValidationError as error:
                if error.path in found:
                    raise
                found[error.path] = error
                repair(doc, error.path, job["valid"])
        if not found:
            return real_read(data, path)
        raise found[next(iter(set(found)))]

    App._read = classmethod(set_order_read)
try:
    App.from_dict(job["declaration"])
    print(json.dumps(None))
except ValidationError as error:
    print(json.dumps([error.path, error.message]))
'''


class FirstDefectTests(FakeCase):
    def first_defect_at_every_depth(self, name: str) -> None:
        cls, defects = CLASSES[name], IN_ORDER[name]
        self.assertEqual(cls.from_dict(copy.deepcopy(B[name].to_dict())), B[name], "the base declaration is valid")
        for depth, (_, _, path) in enumerate(defects):
            with self.subTest(f"{name}: {len(defects) - depth} defect(s), the first is {path}"):
                with self.assertRaises(nca.ValidationError) as caught:
                    cls.from_dict(defective(name, depth))
                self.assertEqual(caught.exception.path, path)
                self.assertTrue(caught.exception.message.startswith(f"{path}: "), caught.exception.message)
                for _, _, later in defects[depth + 1:]:
                    self.assertNotIn(f"{later}:", caught.exception.message, "the message names the first defect only")

    def test_pycor_006_first_defect_in_document_order_podspec(self) -> None:
        self.first_defect_at_every_depth("PodSpec")

    def test_pycor_006_first_defect_in_document_order_cron(self) -> None:
        self.first_defect_at_every_depth("Cron")

    def test_pycor_006_first_defect_in_document_order_autoscale_route_volume_connection(self) -> None:
        for name in ("Autoscale", "Route", "Volume", "Connection"):
            self.first_defect_at_every_depth(name)

    def test_pycor_006_first_defect_in_document_order_app(self) -> None:
        self.first_defect_at_every_depth("App")

    def test_pycor_006_first_defect_in_document_order_handler(self) -> None:
        self.first_defect_at_every_depth("Handler")

    def test_pycor_006_first_defect_in_document_order_webhook(self) -> None:
        self.first_defect_at_every_depth("Webhook")

    def test_pycor_006_first_defect_in_document_order_pricesheet(self) -> None:
        self.first_defect_at_every_depth("PriceSheet")

    def test_pycor_006_twenty_runs_and_any_order_of_the_callers_keys_give_the_same_error(self) -> None:
        for name in IN_ORDER:
            with self.subTest(name):
                outcomes = []
                for seed in range(20):
                    with self.assertRaises(nca.ValidationError) as caught:
                        CLASSES[name].from_dict(defective(name, 0, random.Random(seed)))
                    outcomes.append((caught.exception.path, caught.exception.message))
                self.assertEqual(len(set(outcomes)), 1, set(outcomes))
                if name == "App":
                    self.assertEqual(repeated_run_problems(outcomes, IN_ORDER["App"]), [], "the record's five-defect declaration")

    def test_pycor_006_local_rejection_through_the_deploy_call_makes_no_network_call(self) -> None:
        client = self.cluster()
        for name in IN_ORDER:
            with self.subTest(name):
                with AuditRecorder("socket.") as audit:
                    with self.assertRaises(nca.ValidationError):
                        deploy_spec(client, CLASSES[name].from_dict(defective(name, 0)))
                self.assertEqual([e for e in audit.names if e in ("socket.connect", "socket.getaddrinfo")], [])
                self.assertEqual(audit.names, [])
        self.assertEqual(self.fake.requests, [])

    def test_pycor_006_negative_control_without_the_dns_label_check_a_bad_app_id_reaches_the_server(self) -> None:
        serve(self.fake)
        client = self.cluster()
        bad = {**BASE_APP.to_dict(), "id": "Bad_ID"}
        with self.assertRaises(nca.ValidationError):
            client.apps.deploy(App.from_dict(copy.deepcopy(bad)))
        self.assertEqual(self.fake.api_requests(), [])
        with mock.patch.object(specs_module, "_DNS_LABEL", re.compile(r".*")):
            client.apps.deploy(App.from_dict(copy.deepcopy(bad)))
        self.assertEqual(len(self.fake.api_requests()), 1, "the local verdict now disagrees with the server's `invalid`")

    def five_defects_in_child(self, seed: int, mutant: bool) -> tuple[str, str]:
        """One repeated run: a fresh process with ``PYTHONHASHSEED=seed`` reads the record's five-defect App, its keys shuffled by
        ``seed``, and returns the error's path and message."""
        job = {"declaration": defective("App", 0, random.Random(seed)), "valid": BASE_APP.to_dict(), "mutant": mutant}
        source = str(Path(nca.__file__).resolve().parent.parent)
        done = subprocess.run([sys.executable, "-c", SET_ORDER_CHILD, source], input=json.dumps(job), capture_output=True, text=True,
                              env=dict(os.environ, PYTHONHASHSEED=str(seed)), timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        answer = json.loads(done.stdout)
        self.assertIsNotNone(answer, "the five-defect declaration must be refused")
        return (answer[0], answer[1])

    def test_pycor_006_negative_control_a_build_that_reports_the_defects_in_set_order_fails_the_repeated_run_check(self) -> None:
        """The mutant replaces ``App._read`` (what ``App.from_dict`` calls) in a child process: it runs the real reader, records the
        error at its path, puts the valid declaration's value back at that path and repeats until the declaration reads, so it holds
        all five defects of the record keyed by path; it then puts the five paths in a ``set`` and raises the error of the path the
        set yields first. Nothing else changes. String hashes, and so the set's order, depend on ``PYTHONHASHSEED`` and are fixed
        within a process, so the 20 repeated runs are 20 child processes with ``PYTHONHASHSEED`` 0 to 19 (fixed: the test is
        deterministic), each with the keys given to ``from_dict`` shuffled by its seed. The same 20 children without the patch
        pass the same check (``repeated_run_problems``, also applied in-process by the positive test above); with it, the check fails."""
        defects = IN_ORDER["App"]
        self.assertEqual([path for *_, path in defects], ["id", "pod_spec.image", "pod_spec.port", "scale", "routes[0].domain"])
        real = [self.five_defects_in_child(seed, mutant=False) for seed in range(20)]
        self.assertEqual(repeated_run_problems(real, defects), [], "the real SDK passes the repeated-run check in the same 20 children")
        built = [self.five_defects_in_child(seed, mutant=True) for seed in range(20)]
        print("\nPYCOR-006 set-order build, path per PYTHONHASHSEED: " + ", ".join(f"{seed}={path}" for seed, (path, _) in enumerate(built)))
        self.assertLessEqual({path for path, _ in built}, {path for *_, path in defects}, "the build reports one of the five defects")
        self.assertNotEqual(repeated_run_problems(built, defects), [], "the set-order build must fail the repeated-run check")
        self.assertTrue(len({path for path, _ in built}) >= 2 or {path for path, _ in built} != {"id"},
                        "two different paths across the runs, or a path that is not id")


# The 60 declarations of the record: 40 with exactly one defect each of a different locally checkable kind, then 20 valid ones.
# Entry: (label, document class, keys into the document, bad value, path both the SDK and the daemon must name).
def _bad(name: str, keys: tuple[Any, ...], value: Any, path: str, label: str) -> tuple[str, str, tuple[Any, ...], Any, str]:
    return (label, name, keys, value, path)


INVALID_40 = [
    _bad("App", ("id",), "Web", "id", "app id with an upper-case letter"),
    _bad("App", ("id",), "a" * 64, "id", "app id of 64 characters"),
    _bad("App", ("scale",), True, "scale", "scale that is a bool"),
    _bad("App", ("scale",), -1, "scale", "negative scale"),
    _bad("App", ("scale",), 1.5, "scale", "float scale"),
    _bad("App", ("labels",), {"Team": "x"}, 'labels["Team"]', "label key with an upper-case letter"),
    _bad("App", ("routes", 0, "domain"), "localhost", "routes[0].domain", "route domain of one label"),
    _bad("App", ("routes", 0, "path"), "a", "routes[0].path", "route path without a leading slash"),
    _bad("App", ("routes", 0, "https"), "yes", "routes[0].https", "route https that is not true, false or internal"),
    _bad("App", ("volumes",), {"data": {"name": "data", "type": "persistent", "size": 1073741824, "retain": True}}, 'volumes["data"]', "relative volume key"),
    _bad("App", ("volumes", "/data", "size"), 0, 'volumes["/data"].size', "volume size 0"),
    _bad("App", ("volumes", "/data", "type"), "weird", 'volumes["/data"].type', "unknown volume type"),
    _bad("App", ("pod_spec", "image"), "ghcr.io/Acme/Web:1", "pod_spec.image", "image with an upper-case repository"),
    _bad("App", ("pod_spec", "port"), 0, "pod_spec.port", "port 0"),
    _bad("App", ("pod_spec", "cpu"), 0.0005, "pod_spec.cpu", "cpu below one millicore"),
    _bad("App", ("pod_spec", "memory"), 1048576, "pod_spec.memory", "memory below 6 MiB"),
    _bad("App", ("pod_spec", "max_memory"), 1048576, "pod_spec.max_memory", "max_memory below memory"),
    _bad("App", ("pod_spec", "env"), {"1X": "v"}, 'pod_spec.env["1X"]', "env name that starts with a digit"),
    _bad("App", ("pod_spec", "env"), {"PORT": "1"}, 'pod_spec.env["PORT"]', "reserved env name"),
    _bad("App", ("pod_spec", "command"), [], "pod_spec.command", "empty command"),
    _bad("App", ("pod_spec", "health"), "/h?x=1", "pod_spec.health", "health path with a query"),
    _bad("App", ("pod_spec", "metrics_port"), 8080, "pod_spec.metrics_port", "metrics_port equal to port"),
    _bad("App", ("handlers", 0, "event"), "nope.*", "handlers[0].event", "handler event with an unknown prefix"),
    _bad("App", ("handlers", 0, "timeout"), 0, "handlers[0].timeout", "handler timeout 0"),
    _bad("App", ("scale", "max"), 0, "scale.max", "autoscale max below min"),
    _bad("App", ("scale", "rules"), [], "scale.rules", "empty autoscale rules"),
    _bad("App", ("scale", "rules", 0, "target"), 0, "scale.rules[0].target", "metric target 0"),
    _bad("App", ("scale", "min"), 0, "scale.min", "min 0 without an external total metric"),
    _bad("Cron", ("cron_id",), "Bad_ID", "cron_id", "cron id that is not a DNS label"),
    _bad("Cron", ("schedule",), "30s", "schedule", "interval below one minute"),
    _bad("Cron", ("schedule",), "0 3 * *", "schedule", "four-field cron expression"),
    _bad("Cron", ("retries",), -1, "retries", "negative retries"),
    _bad("Cron", ("timeout",), 0, "timeout", "cron timeout 0"),
    _bad("Connection", ("target",), "api", "target", "connection to itself"),
    _bad("Connection", ("protocol",), "icmp", "protocol", "unknown protocol"),
    _bad("Webhook", ("url",), "http://h.example.com/x", "url", "http webhook url"),
    _bad("Webhook", ("events",), [], "events", "empty webhook events"),
    _bad("Webhook", ("secret",), "plain", "secret", "webhook secret typed in clear"),
    _bad("PriceSheet", ("currency",), "usd", "currency", "lower-case currency"),
    _bad("PriceSheet", ("rules", 0, "cpu_core_hour"), "1e3", "rules[0].cpu_core_hour", "price in exponent notation"),
]
BASE_DOCS = {"App": BASE_APP, "Cron": BASE_CRON, "Connection": BASE_CONN, "Webhook": BASE_HOOK, "PriceSheet": BASE_SHEET}


def corpus_60() -> list[tuple[str, str, dict[str, Any], str | None]]:
    """``(label, class name, raw JSON document, expected path or None when valid)``: the 40 invalid then the 20 valid ones."""
    out: list[tuple[str, str, dict[str, Any], str | None]] = []
    for label, name, keys, value, path in INVALID_40:
        doc = copy.deepcopy(BASE_DOCS[name].to_dict())
        put(doc, keys, value)
        out.append((label, name, doc, path))
    valid: list[tuple[str, str, Any]] = [
        ("base app", "App", BASE_APP), ("scale 0", "App", App("z", pod_spec=P_OK, scale=0)),
        ("63-character id", "App", App("a" * 63, pod_spec=P_OK)), ("one-character id", "App", App("a", pod_spec=P_OK)),
        ("id 9lives", "App", App("9lives", pod_spec=P_OK)), ("route path /", "App", App("r", pod_spec=P_OK, routes=[Route("a.example.com", path="/")])),
        ("https internal", "App", App("r", pod_spec=P_OK, routes=[Route("a.example.com", https="internal")])),
        ("ephemeral volume without size", "App", App("v", pod_spec=P_OK, volumes={"/tmp/x": Volume("x")})),
        ("min 0 with an external total metric", "App", App("m", pod_spec=P_OK, scale=Autoscale(min=0, max=3, rules=[
            Metric.custom("q", target=5, aggregation="total", source="external")]))),
        ("handler-only app", "App", App("h", handlers=[Handler("volume.*", pod_spec=PodSpec("ghcr.io/acme/h:1"))])),
        ("63-character label key", "App", App("l", pod_spec=P_OK, labels={"a" * 63: "v" * 255})),
        ("port 65535 and max_cpu == cpu", "App", App("p", pod_spec=PodSpec("nginx", port=65535, cpu=0.25, max_cpu=0.25, memory="6Mi"))),
        ("manual cron", "Cron", Cron("manual", pod_spec=P_OK, schedule=None)), ("interval cron", "Cron", Cron("interval", pod_spec=P_OK, schedule="1m")),
        ("expression cron", "Cron", BASE_CRON), ("udp connection", "Connection", Connection("api", "statsd", protocol="udp", name="statsd")),
        ("webhook", "Webhook", BASE_HOOK), ("webhook with several events", "Webhook", Webhook("w", url="https://h.example.com", events=["app.*", "run.*"], secret=Secret("k"))),
        ("one-rule sheet", "PriceSheet", PriceSheet(rules=[Price()])), ("sheet with 18 decimals", "PriceSheet", PriceSheet(rules=[Price(cpu_core_hour="0." + "1" * 18)])),
    ]
    assert len(valid) == 20, len(valid)
    for label, name, spec in valid:
        out.append((label, name, spec.to_dict(), None))
    return out


class CorpusOf60Tests(FakeCase):
    def test_pycor_006_the_local_verdicts_of_the_60_declarations(self) -> None:
        corpus = corpus_60()
        self.assertEqual(len(corpus), 60)
        self.assertEqual(sum(1 for *_, path in corpus if path), 40)
        self.assertEqual(len({label for label, *_ in corpus}), 60)
        serve(self.fake)
        client = self.cluster()
        for label, name, doc, path in corpus:
            with self.subTest(label):
                if path:
                    with AuditRecorder("socket.") as audit, self.assertRaises(nca.ValidationError) as caught:
                        deploy_spec(client, CLASSES[name].from_dict(copy.deepcopy(doc)))
                    self.assertEqual(audit.names, [])
                    self.assertEqual(caught.exception.path, path)
                    self.assertTrue(caught.exception.message.startswith(f"{path}: "))
                else:
                    deploy_spec(client, CLASSES[name].from_dict(copy.deepcopy(doc)))
        self.assertEqual(len(self.fake.api_requests()), 20, "only the 20 valid declarations reached the endpoint")


# ══ PYCOR-010, PYCOR-011: deploy, history and rollback through the public calls ══════════════════════════════════════════


class DaemonCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    def writes(self, method: str | None = None) -> list[Any]:
        return [r for r in self.fake.api_requests() if r.method != "GET" and (method is None or r.method == method)]


def stale_revision(returned: Callable[[Any], int]) -> Any:
    """A ``Deployment._from_wire`` that reports ``returned(wire)`` as the revision: the build of the negative controls."""
    original = nca.Deployment._from_wire.__func__  # type: ignore[attr-defined]

    def wrong(cls: Any, data: Any, transport: Any) -> Any:
        return original(cls, {**data, "revision": returned(data)}, transport)

    return mock.patch.object(nca.Deployment, "_from_wire", classmethod(wrong))


class DeployReturnsCommittedTests(DaemonCase):
    def test_pycor_010_the_four_combinations_send_the_flag_only_for_true_and_if_match_only_when_given(self) -> None:
        app = web("combo")
        for entry in ("apps.deploy", "cluster.deploy"):
            for refresh in (False, True):
                for pinned in (False, True):
                    with self.subTest(f"{entry} refresh_images={refresh} expected_revision={'set' if pinned else 'None'}"):
                        kw: dict[str, Any] = {"refresh_images": refresh}
                        if pinned:
                            kw["expected_revision"] = self.daemon.revision
                        before = len(self.writes())
                        if entry == "apps.deploy":
                            self.client.apps.deploy(app, **kw)
                        else:
                            self.client.deploy(app, **kw)
                        (request,) = self.writes()[before:]
                        self.assertEqual(request.query, {"refresh_images": ["true"]} if refresh else {})
                        self.assertNotIn("refresh_images=false", request.target)
                        self.assertEqual(request.headers.get("if-match", "").strip('"'), str(self.daemon.revision) if pinned else "")
                        self.assertEqual("if-match" in request.headers, pinned)
                        body = request.json()
                        self.assertEqual(body, app.to_dict() if entry == "apps.deploy" else {"apps": [app.to_dict()]})
                        self.assertNotIn("refresh_images", json.dumps(body))
                        self.assertNotIn("expected_revision", json.dumps(body))
                        self.assertEqual((request.method, request.path), ("PUT", "/v2/apps/combo") if entry == "apps.deploy" else ("POST", "/v2/apps:deploy"))

    def test_pycor_010_a_deploy_returns_when_the_answer_arrives_and_never_waits_for_pods(self) -> None:
        self.daemon.hold = "pending"  # no pod ever becomes ready
        started = time.monotonic()
        deployment = self.client.apps.deploy(web("slow"))
        batch = self.client.deploy(web("slow-a"), web("slow-b"))
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(self.daemon.polls, 0, "no deployment status was read")
        self.assertEqual([r for r in self.fake.api_requests() if r.path.startswith("/v2/deployments")], [])
        self.assertEqual((deployment.action, batch.action), ("created", "created"))

    def test_pycor_010_twenty_sequential_deploys_each_return_the_next_revision_which_status_reports(self) -> None:
        previous = self.client.status().revision
        for n in range(20):
            with self.subTest(n):
                deployment = self.client.apps.deploy(App("env", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"N": str(n)})))
                self.assertEqual(deployment.revision, previous + 1)
                self.assertEqual(self.client.status().revision, deployment.revision)
                previous = deployment.revision
        again = self.client.apps.deploy(App("env", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"N": "19"})))
        self.assertEqual((again.action, again.revision, again.changes), ("unchanged", previous, []), "unchanged on a no-op")
        self.assertEqual(self.client.status().revision, previous)

    def test_pycor_010_an_answer_naming_revision_17_gives_a_deployment_numbered_17_with_the_answers_values(self) -> None:
        fake = self.new_fake()
        fake.on("PUT", "/v2/apps/api", fx.DEPLOYMENT)
        fake.on("POST", "/v2/apps:deploy", dict(fx.DEPLOYMENT, kind="batch", app_id=None, resource_id="api,db", id="d-77"))
        client = self.cluster(fake)
        one = client.apps.deploy(web("api"))
        batch = client.deploy(web("api"), web("db"))
        self.assertEqual((one.id, one.kind, one.resource_id, one.app_id, one.revision, one.action),
                         ("d-1042", "app", "api", "api", 17, "updated"))
        self.assertEqual(one.changes, [nca.Change._from_wire(c) for c in fx.DEPLOYMENT["changes"]])
        self.assertEqual((batch.id, batch.kind, batch.resource_id, batch.app_id, batch.revision), ("d-77", "batch", "api,db", None, 17))
        self.assertEqual(len(batch.changes), 2)

    def test_pycor_010_negative_control_a_build_returning_the_revision_read_before_the_write_is_caught(self) -> None:
        before = self.client.status().revision
        with stale_revision(lambda wire: wire["revision"] - 1):
            deployment = self.client.apps.deploy(web("stale"))
        self.assertEqual(deployment.revision, before, "the stale build reports the revision it read before the write")
        self.assertNotEqual(deployment.revision, self.client.status().revision, "the equality the tests above check fails on it")


class HistoryAndRollbackTests(DaemonCase):
    def setUp(self) -> None:
        super().setUp()
        self.revisions: list[int] = []
        for n in range(1, 4):
            self.revisions.append(self.client.apps.deploy(App("h", pod_spec=PodSpec(f"nginx:{n}", memory="64Mi", env={"V": str(n)}))).revision)
        self.other = self.client.apps.deploy(App("other", pod_spec=PodSpec("busybox:1", memory="64Mi"))).revision

    def test_pycor_011_history_returns_one_revision_per_revision_of_the_app_in_the_servers_order_with_its_fields(self) -> None:
        r1, r2, r3 = self.revisions
        writes_before = len(self.writes())
        revisions = self.client.apps.history("h")
        self.assertEqual([r.id for r in revisions], [r3, r2, r1], "the daemon's order (newest first), not re-sorted")
        for revision in revisions:
            self.assertIsInstance(revision, nca.Revision)
            self.assertEqual((revision.kind, revision.resource_id), ("app", "h"))
            self.assertEqual(revision.created_at, datetime.fromtimestamp(1765275243, UTC))
            self.assertIs(revision.created_at.tzinfo, UTC)
            self.assertEqual(revision.resolved_images, {})
        self.assertEqual([r.spec["pod_spec"]["env"] for r in revisions], [{"V": "3"}, {"V": "2"}, {"V": "1"}])
        self.assertNotIn(self.other, [r.id for r in revisions], "another app's revision is not listed")
        self.assertEqual(len(self.writes()), writes_before, "history sends no write")
        self.assertEqual({r.method for r in self.fake.requests_to("/v2/apps/h/history")}, {"GET"})

    def test_pycor_011_history_sends_the_limit_as_given_and_honours_it(self) -> None:
        revisions = self.client.apps.history("h", limit=2)
        (request,) = self.fake.requests_to("/v2/apps/h/history")
        self.assertEqual(request.query["limit"], ["2"])
        self.assertEqual([r.id for r in revisions], self.revisions[:0:-1])
        self.assertEqual(len(revisions), 2)

    def test_pycor_011_rollback_with_and_without_expected_revision_sends_the_stated_request(self) -> None:
        r1, r2, r3 = self.revisions
        first = self.client.apps.rollback("h", r2)
        (request,) = [r for r in self.fake.requests_to("/v2/apps/h:rollback")]
        self.assertEqual((request.method, request.json(), "if-match" in request.headers), ("POST", {"revision": r2}, False))
        self.assertGreater(first.revision, max(self.revisions + [self.other]), "a new revision, never the requested one")
        self.assertNotEqual(first.revision, r2)
        pinned = self.daemon.revision
        second = self.client.apps.rollback("h", r1, expected_revision=pinned)
        request = self.fake.requests_to("/v2/apps/h:rollback")[1]
        self.assertEqual((request.json(), request.headers["if-match"].strip('"')), ({"revision": r1}, str(pinned)))
        self.assertEqual(second.revision, pinned + 1)
        self.assertEqual(self.client.apps.get("h").pod_spec.env, {"V": "1"}, "the declaration of the rolled-back revision")

    def test_pycor_011_an_answer_naming_revision_40_returns_a_deployment_numbered_40(self) -> None:
        fake = self.new_fake()
        fake.on("POST", "/v2/apps/h:rollback", dict(fx.DEPLOYMENT, revision=40, resource_id="h", app_id="h"))
        deployment = self.cluster(fake).apps.rollback("h", 3)
        self.assertEqual((deployment.revision, deployment.app_id), (40, "h"))
        self.assertEqual(fake.requests_to("/v2/apps/h:rollback")[0].json(), {"revision": 3})

    def test_pycor_011_a_revision_that_does_not_exist_or_belongs_to_another_app_raises_not_found_and_changes_nothing(self) -> None:
        snapshot = (self.daemon.revision, copy.deepcopy(self.daemon.apps), dict(self.daemon.effects), len(self.client.apps.history("h")))
        for label, wanted in (("missing", self.revisions[-1] + 100), ("another app's", self.other), ("zero", 0)):
            with self.subTest(label):
                with self.assertRaises(nca.NotFoundError) as caught:
                    self.client.apps.rollback("h", wanted)
                self.assertIs(type(caught.exception), nca.NotFoundError)
                self.assertEqual(caught.exception.status, 404)
        self.assertEqual((self.daemon.revision, self.daemon.apps, dict(self.daemon.effects), len(self.client.apps.history("h"))), snapshot)

    def test_pycor_011_negative_control_a_build_that_returns_the_requested_revision_is_caught(self) -> None:
        r2 = self.revisions[1]
        with stale_revision(lambda wire: r2):
            wrong = self.client.apps.rollback("h", r2)
        self.assertEqual(wrong.revision, r2)
        self.assertNotEqual(wrong.revision, self.daemon.revision, "the answer's revision is the new one: the checks above fail on this build")


# ══ PYCOR-013: list calls hide pagination and return real lists ═════════════════════════════════════════════════════════


def pager(items: list[dict[str, Any]], size: int, *, token_after_last: bool = False) -> Callable[[Any], dict[str, Any]]:
    """A server that serves ``items`` ``size`` at a time (never more than the ``limit`` asked for), oldest token first."""
    def handle(request: Any) -> dict[str, Any]:
        query = request.query
        page = min(size, int(query["limit"][0])) if "limit" in query else size
        start = int(query["page_token"][0]) if "page_token" in query else 0
        end = start + page
        more = end < len(items) or (token_after_last and start < len(items))
        return fx.page(*items[start:end], token=str(end) if more else None)

    return handle


class ListGapTests(FakeCase):
    N = 250

    def sent(self, path: str) -> list[Any]:
        return self.fake.requests_to(path)

    def full_read(self, path: str, items: list[dict[str, Any]], size: int, call: Callable[[Cluster], Any], attr: str,
                  *, token_after_last: bool = False) -> None:
        fake = self.new_fake()
        fake.on("GET", path, pager(items, size, token_after_last=token_after_last))
        client = self.cluster(fake)
        result = call(client)
        self.assertIs(type(result), list)
        self.assertEqual([getattr(x, attr) for x in result], [item[attr] for item in items], "the server's order")
        self.assertEqual(len({getattr(x, attr) for x in result}), len(items), "every item once")
        self.assertEqual(len(fake.requests_to(path)), -(-len(items) // size) + (1 if token_after_last else 0), f"ceil({len(items)}/{size}) requests")
        count = len(fake.requests)
        self.assertEqual(len(result), len(items))
        self.assertEqual(getattr(result[0], attr), items[0][attr])
        self.assertEqual(getattr(result[-1], attr), items[-1][attr])
        self.assertEqual(sum(1 for _ in result), len(items))
        self.assertEqual(len(fake.requests), count, "iterating, indexing and len() send nothing")

    def test_pycor_013_250_secrets_are_one_real_list_after_ceil_n_over_l_requests_whatever_the_page_size(self) -> None:
        items = [dict(fx.SECRET, name=f"secret-{i:03d}", version=i) for i in range(self.N)]
        for size, tail in ((100, False), (7, False), (250, False), (1000, False), (125, True), (1, False)):
            with self.subTest(f"page size {size}" + (" with a token on the last page" if tail else "")):
                self.full_read("/v2/secrets", items, size, lambda c: c.secrets.list(), "name", token_after_last=tail)

    def test_pycor_013_250_cron_runs_are_one_real_list_in_the_order_of_the_pages(self) -> None:
        items = [dict(fx.CRON_RUN, id=f"r-{i:04x}") for i in range(self.N)]
        for size in (100, 33):
            with self.subTest(f"page size {size}"):
                self.full_read("/v2/runs", items, size, lambda c: c.crons.runs.list(), "id")

    def test_pycor_013_a_limit_of_5_gives_5_items_and_no_page_beyond_what_that_needs(self) -> None:
        history = [dict(fx.REVISION, id=i) for i in range(self.N)]
        runs = [dict(fx.CRON_RUN, id=f"r-{i:04x}") for i in range(self.N)]
        deliveries = [dict(fx.DELIVERY, id=f"ops:{i}", event_id=i) for i in range(self.N)]
        calls: list[tuple[str, list[dict[str, Any]], Callable[[Cluster], Any]]] = [
            ("/v2/apps/web/history", history, lambda c: c.apps.history("web", limit=5)),
            ("/v2/runs", runs, lambda c: c.crons.runs.list(limit=5)),
            ("/v2/apps/web/deliveries", deliveries, lambda c: c.apps.deliveries("web", limit=5)),
            ("/v2/webhooks/ops/deliveries", deliveries, lambda c: c.webhooks.deliveries("ops", limit=5)),
        ]
        for path, items, call in calls:
            for size, requests in ((100, 1), (3, 2), (5, 1), (1, 5)):
                with self.subTest(f"{path}, server page of {size}"):
                    fake = self.new_fake()
                    fake.on("GET", path, pager(items, size))
                    result = call(self.cluster(fake))
                    self.assertIs(type(result), list)
                    self.assertEqual(len(result), 5)
                    self.assertEqual(len(fake.requests_to(path)), requests)
                    self.assertEqual(fake.requests_to(path)[0].query["limit"], ["5"])

    def test_pycor_013_negative_control_a_lazy_sequence_that_fetches_on_iteration_fails_the_zero_request_check(self) -> None:
        from collections.abc import Sequence

        from nabedra_container_apps import _secrets

        items = [dict(fx.SECRET, name=f"s-{i}", version=i) for i in range(30)]
        self.fake.on("GET", "/v2/secrets", pager(items, 10))
        client = self.cluster()
        real = _secrets.SecretCollection.list

        class Lazy(Sequence):  # type: ignore[type-arg]
            def __init__(self, source: Any) -> None:
                self.source, self.data = source, None

            def _load(self) -> list[Any]:
                if self.data is None:
                    self.data = real(self.source)
                return self.data

            def __len__(self) -> int:
                return len(self._load())

            def __getitem__(self, index: Any) -> Any:
                return self._load()[index]

        with mock.patch.object(_secrets.SecretCollection, "list", lambda self: Lazy(self)):
            result = client.secrets.list()
            self.assertIsNot(type(result), list)
            self.assertEqual(len(self.sent("/v2/secrets")), 0, "nothing fetched yet")
            self.assertEqual(len(result), 30)
        self.assertGreaterEqual(len(self.sent("/v2/secrets")), 3, "the lazy build fetches while the caller iterates: the check fails on it")
        real_result = client.secrets.list()
        count = len(self.fake.requests)
        self.assertEqual((type(real_result), len(real_result), len(list(real_result))), (list, 30, 30))
        self.assertEqual(len(self.fake.requests), count)


# ══ PYCOR-017: returned objects carry the answer's values, through the public calls ═════════════════════════════════════

import dataclasses  # noqa: E402

import test_results as results  # noqa: E402  (the sentinel table of the result classes)
from nabedra_container_apps import status as S  # noqa: E402

DAY = date(2026, 12, 9)
Route17 = tuple[str, str, Callable[[Any], Any], Callable[[Cluster], Any]]
ROUTES_017: dict[type, Route17] = {
    S.ClusterResources: ("GET", "/v2/cluster/resources", lambda w: w, lambda c: c.resources()),
    S.ClusterStatus: ("GET", "/v2/cluster/status", lambda w: w, lambda c: c.status()),
    S.Metrics: ("GET", "/v2/cluster/metrics", lambda w: w, lambda c: c.metrics()),
    S.Log: ("GET", "/v2/apps/web/logs", lambda w: Stream([w]), lambda c: list(c.apps.logs("web"))[0]),
    S.CheckResult: ("POST", "/v2/registries/ghcr.io:test", lambda w: w, lambda c: c.registries.test("ghcr.io")),
    S.AppStatus: ("GET", "/v2/apps/web/status", lambda w: w, lambda c: c.apps.status("web")),
    S.Pod: ("GET", "/v2/apps/web/pods", lambda w: fx.page(w), lambda c: c.apps.pods("web")[0]),
    S.Machine: ("GET", "/v2/machines/m-1", lambda w: w, lambda c: c.machines.get("m-1")),
    S.VolumeStatus: ("GET", "/v2/apps/web/volumes/data/status", lambda w: fx.page(w), lambda c: c.volumes.status("web", "data")[0]),
    S.CronRun: ("GET", "/v2/runs/r-1", lambda w: w, lambda c: c.crons.runs.get("r-1")),
    S.Delivery: ("GET", "/v2/apps/web/deliveries", lambda w: fx.page(w), lambda c: c.apps.deliveries("web")[0]),
    S.SecretInfo: ("GET", "/v2/secrets/db-pass", lambda w: w, lambda c: c.secrets.get("db-pass")),
    S.RegistryInfo: ("GET", "/v2/registries/ghcr.io", lambda w: w, lambda c: c.registries.get("ghcr.io")),
    S.Token: ("GET", "/v2/tokens", lambda w: fx.page(w), lambda c: c.tokens.list()[0]),
    S.UsageRow: ("GET", "/v2/usage", lambda w: fx.page(w), lambda c: c.usage.query(DAY, DAY)[0]),
    S.CostRow: ("POST", "/v2/usage:costs", lambda w: fx.page(w), lambda c: c.usage.costs(DAY, DAY)[0]),
    S.Revision: ("GET", "/v2/apps/web/history", lambda w: fx.page(w), lambda c: c.apps.history("web")[0]),
}
SPECIAL_017 = {S.Quantity, S.Change, S.DeploymentStatus}


class SentinelsThroughPublicCallsTests(FakeCase):
    def check(self, got: Any, cls: type, expected: dict[str, Any]) -> None:
        self.assertIs(type(got), cls)
        self.assertEqual({f.name for f in dataclasses.fields(got)}, set(expected), "no field is missing or invented")
        for name, want in expected.items():
            value = getattr(got, name)
            self.assertEqual(value, want, f"{cls.__name__}.{name}")
            self.assertIs(type(value), type(want), f"{cls.__name__}.{name}: {type(value)} vs {type(want)}")
            if isinstance(value, datetime):
                self.assertIs(value.tzinfo, UTC)

    def expected_for(self, cls: type) -> tuple[dict[str, Any], dict[str, Any]]:
        for known, wire, expected in results.TABLE:
            if known is cls:
                return copy.deepcopy(wire), expected
        raise AssertionError(cls)

    def test_pycor_017_every_attribute_of_every_class_shows_its_own_sentinel_through_the_calls_that_return_it(self) -> None:
        covered = set(ROUTES_017) | SPECIAL_017
        self.assertEqual(covered, {cls for cls, _, _ in results.TABLE}, "all 20 result classes")
        for cls, (method, path, body_of, call) in ROUTES_017.items():
            with self.subTest(cls.__name__):
                wire, expected = self.expected_for(cls)
                fake = self.new_fake()
                fake.on(method, path, body_of(wire))
                self.check(call(self.cluster(fake)), cls, expected)

    def test_pycor_017_quantity_and_the_machines_resources_through_resources_and_machines(self) -> None:
        wire, expected = self.expected_for(S.ClusterResources)
        fake = self.new_fake()
        fake.on("GET", "/v2/cluster/resources", wire)
        resources = self.cluster(fake).resources()
        quantity_wire, quantity_expected = self.expected_for(S.Quantity)
        self.assertEqual(wire["capacity"], quantity_wire)
        self.check(resources.capacity, S.Quantity, quantity_expected)
        self.assertEqual(resources, S.ClusterResources(**expected))
        for name in ("capacity", "allocatable", "allocated", "available"):
            self.assertEqual(getattr(resources, name), expected[name], name)
        machine_wire, machine_expected = self.expected_for(S.Machine)
        fake.on("GET", "/v2/machines", fx.page(machine_wire))
        fake.on("GET", "/v2/machines/m-1/resources", wire)
        client = self.cluster(fake)
        self.check(client.machines.list()[0], S.Machine, machine_expected)
        self.assertEqual(client.machines.resources("m-1"), resources)

    def test_pycor_017_changes_and_deployment_status_come_from_their_own_answers(self) -> None:
        change_wire, change_expected = self.expected_for(S.Change)
        status_wire, status_expected = self.expected_for(S.DeploymentStatus)
        fake = self.new_fake()
        fake.on("PUT", "/v2/apps/api", dict(fx.DEPLOYMENT, changes=[change_wire]))
        client = self.cluster(fake)
        deployment = client.apps.deploy(web("api"))
        self.check(deployment.changes[0], S.Change, change_expected)
        fake.on("GET", f"/v2/deployments/{deployment.id}", status_wire)
        self.check(deployment.status(), S.DeploymentStatus, status_expected)

    def test_pycor_017_an_event_carries_the_answers_values(self) -> None:
        fake = self.new_fake()
        fake.on("GET", "/v2/events", Stream([results.EVENT_WIRE], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        watch = self.cluster(fake).watch()
        try:
            event = next(iter(watch))
        finally:
            watch.close()
        self.assertEqual((event.id, event.cursor, event.type, event.timestamp, event.cluster_id, event.app_id, event.machine_id, event.data),
                         (results.BIG, results.BIG, "machine.hibernated", results.T1, "c-1", "web", None, {"reason": "idle", "n": [1]}))
        self.assertIs(event.timestamp.tzinfo, UTC)

    def test_pycor_017_negative_control_allocatable_filled_from_capacity_is_caught(self) -> None:
        wire, expected = self.expected_for(S.ClusterResources)
        original = S.ClusterResources._from_wire.__func__  # type: ignore[attr-defined]

        def wrong(cls: Any, data: Any, *args: Any, **kw: Any) -> Any:
            built = original(cls, data, *args, **kw)
            return dataclasses.replace(built, allocatable=built.capacity)

        fake = self.new_fake()
        fake.on("GET", "/v2/cluster/resources", wire)
        client = self.cluster(fake)
        self.assertEqual(client.resources().allocatable, expected["allocatable"])
        with mock.patch.object(S.ClusterResources, "_from_wire", classmethod(wrong)):
            mutated = client.resources()
        self.assertNotEqual(mutated.allocatable, expected["allocatable"])
        with self.assertRaises(AssertionError):
            self.check(mutated, S.ClusterResources, expected)


# ══ PYCOR-018: runtime operations never overwrite declarations ═════════════════════════════════════════════════════════

DECLARATION_FIELDS = {"pod_spec", "env", "image", "scale", "routes", "volumes", "handlers", "labels", "id"}


class RuntimeOperationsTests(DaemonCase):
    def setUp(self) -> None:
        super().setUp()
        self.app_a = App("web", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"MODE": "a"}), scale=2)
        self.client.apps.deploy(self.app_a)

    def env(self) -> dict[str, str]:
        return dict(self.daemon.apps["web"]["spec"]["pod_spec"]["env"])

    def test_pycor_018_stop_start_and_restart_send_only_the_operation(self) -> None:
        self.client.apps.stop("web")
        self.client.apps.start("web")
        restarted = self.client.apps.restart("web")
        by_path = {r.path: r for r in self.writes("POST")}
        self.assertEqual(set(by_path), {"/v2/apps/web:stop", "/v2/apps/web:start", "/v2/apps/web:restart"})
        for path, request in by_path.items():
            with self.subTest(path):
                self.assertEqual(request.json(), {})
                self.assertFalse(DECLARATION_FIELDS & set(request.json()))
                self.assertNotIn(b"nginx", request.body)
        self.assertEqual(restarted.action, "restarted")
        self.assertEqual([r.method for r in self.writes()], ["PUT", "POST", "POST", "POST"], "no declaration was written by the operations")

    def test_pycor_018_a_metrics_push_names_only_the_metric_and_its_sample(self) -> None:
        self.fake.on("POST", "/v2/apps/web/metrics", {})
        self.client.apps.metrics_push("web", "queue_depth", 7)
        when = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)
        self.client.apps.metrics_push("web", "queue_depth", 8, pod_id="web:0:1", timestamp=when)
        first, second = [r.json() for r in self.fake.requests_to("/v2/apps/web/metrics")]
        self.assertEqual(first, {"name": "queue_depth", "value": 7.0, "pod_id": None, "timestamp": None})
        self.assertEqual(second, {"name": "queue_depth", "value": 8.0, "pod_id": "web:0:1", "timestamp": int(when.timestamp() * 1000)})

    def test_pycor_018_a_stop_after_another_clients_deploy_keeps_that_clients_declaration_and_a_redeploy_never_resumes(self) -> None:
        for run in range(10):
            with self.subTest(f"run {run}"):
                a, b = self.cluster(), self.cluster()
                seen = a.apps.get("web")  # client A reads the app
                changed = App("web", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"MODE": f"b{run}"}), scale=2)
                b.apps.deploy(changed)  # client B commits an env change
                a.apps.stop("web")  # A stops: no spec of A's earlier read is written
                self.assertEqual(self.env(), {"MODE": f"b{run}"}, "B's env survived A's stop")
                self.assertEqual(a.apps.get("web"), changed)
                self.assertTrue(a.apps.status("web").stopped)
                self.assertNotEqual(seen, changed)
                again = b.apps.deploy(changed)  # an identical redeploy
                self.assertEqual(again.action, "unchanged")
                self.assertTrue(a.apps.status("web").stopped, "an identical deploy never resumes a stopped app")
                b.apps.deploy(App("web", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"MODE": f"c{run}"}), scale=2))
                self.assertTrue(a.apps.status("web").stopped, "nor does a changed one")
                a.apps.start("web")
                self.assertFalse(a.apps.status("web").stopped)
                self.assertEqual(self.env(), {"MODE": f"c{run}"})
                a.apps.deploy(App("web", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"MODE": "a"}), scale=2))

    def test_pycor_018_restart_makes_a_new_generation_of_the_same_revision(self) -> None:
        before = self.client.apps.status("web")
        deployment = self.client.apps.restart("web")
        after = self.client.apps.status("web")
        self.assertEqual((deployment.action, deployment.kind, deployment.app_id), ("restarted", "app", "web"))
        self.assertEqual(after.generation, before.generation + 1)
        self.assertEqual(after.revision, before.revision)
        self.assertEqual(self.client.status().revision, deployment.revision, "restart commits no new declaration revision")

    def test_pycor_018_a_restart_answer_with_action_restarted_returns_that_action(self) -> None:
        fake = self.new_fake()
        fake.on("POST", "/v2/apps/api:restart", dict(fx.DEPLOYMENT_NOOP, action="restarted"))
        self.assertEqual(self.cluster(fake).apps.restart("api").action, "restarted")

    def test_pycor_018_negative_control_a_stop_that_writes_the_whole_spec_reverts_the_other_clients_env(self) -> None:
        from nabedra_container_apps import _apps

        a, b = self.cluster(), self.cluster()
        stale = a.apps.get("web")
        b.apps.deploy(App("web", pod_spec=PodSpec("nginx:1", memory="64Mi", env={"MODE": "b"}), scale=2))

        def writes_the_spec(self: Any, app_id: str) -> None:
            self._transport.request("PUT", f"/v2/apps/{app_id}", stale.to_dict(), write="repeatable")
            self._transport.request("POST", f"/v2/apps/{app_id}:stop", {}, write="repeatable")

        with mock.patch.object(_apps.AppCollection, "stop", writes_the_spec):
            a.apps.stop("web")
        self.assertEqual(self.env(), {"MODE": "a"}, "the mutant reverted B's env: the checks above fail on it")
        self.assertIn("PUT", [r.method for r in self.writes()][-3:])


# ══ PYCOR-019: logs yield one record per line ══════════════════════════════════════════════════════════════════════════

LINE_KINDS = ["", "plain line", "non-ASCII ☃ café 日本語 \U0001f600", "repaired by the daemon: ��", "x" * 16384,
              "  padded  ", "tab\tinside", 'json "quotes" and \\ backslash']


def log_record(n: int) -> tuple[dict[str, Any], nca.Log]:
    message = LINE_KINDS[n % len(LINE_KINDS)]
    stream = ("stdout", "stderr", "weird")[n % 3]
    stamp = None if n % 7 == 0 else 1765275243000 + n
    pod = f"web:{n % 2}:4711"
    wire = {"timestamp": stamp, "app_id": "web", "pod_id": pod, "stream": stream, "message": message}
    expected = nca.Log(timestamp=None if stamp is None else datetime.fromtimestamp(stamp / 1000, UTC), app_id="web", pod_id=pod,
                       stream=stream if stream != "weird" else "unknown", message=message)  # type: ignore[arg-type]
    return wire, expected


def ndjson(records: list[dict[str, Any]], *, crlf_every: int = 2, chunk: int = 100) -> list[bytes]:
    lines = [json.dumps(r, ensure_ascii=bool(i % 2)).encode() + (b"\r\n" if i % crlf_every else b"\n") for i, r in enumerate(records)]
    return [b"".join(lines[i:i + chunk]) for i in range(0, len(lines), chunk)]


class LogGapTests(FakeCase):
    def test_pycor_019_ten_thousand_records_with_empty_crlf_non_ascii_and_16_kib_lines_yield_ten_thousand_equal_logs(self) -> None:
        pairs = [log_record(n) for n in range(10_000)]
        self.fake.on("GET", "/v2/apps/web/logs", Stream(ndjson([w for w, _ in pairs])))
        logs = list(self.cluster().apps.logs("web"))
        self.assertEqual(len(logs), 10_000)
        self.assertEqual(logs, [e for _, e in pairs])
        self.assertEqual(sum(1 for log in logs if log.message == ""), len([n for n in range(10_000) if n % 8 == 0]), "empty lines are kept")
        self.assertEqual(max(len(log.message) for log in logs), 16384, "a 16 KiB line is whole")
        self.assertFalse([log for log in logs if log.message.endswith(("\n", "\r"))], "no terminator")

    def test_pycor_019_the_run_logs_are_read_the_same_way(self) -> None:
        pairs = [log_record(n) for n in range(200)]
        self.fake.on("GET", "/v2/runs/r-1/logs", Stream(ndjson([w for w, _ in pairs], crlf_every=1)))
        self.assertEqual(list(self.cluster().crons.runs.logs("r-1")), [e for _, e in pairs])

    def test_pycor_019_the_requests_carry_follow_tail_pod_id_and_stream_as_given(self) -> None:
        self.fake.on("GET", "/v2/apps/web/logs", Stream([]))
        self.fake.on("GET", "/v2/runs/r-1/logs", Stream([]))
        client = self.cluster()
        list(client.apps.logs("web"))
        list(client.apps.logs("web", follow=True, tail=10, pod_id="web:0:4711", stream="stderr"))
        list(client.crons.runs.logs("r-1"))
        list(client.crons.runs.logs("r-1", follow=True, tail=3))
        queries = [r.query for r in self.fake.api_requests()]
        self.assertEqual(queries, [{}, {"follow": ["true"], "tail": ["10"], "pod_id": ["web:0:4711"], "stream": ["stderr"]},
                                   {}, {"follow": ["true"], "tail": ["3"]}])
        self.assertEqual(len(self.fake.api_requests()), 4, "one request per call")

    def test_pycor_019_in_follow_mode_each_record_is_yielded_within_200_ms_of_being_sent(self) -> None:
        sent: list[float] = []
        items: list[Any] = []
        for n in range(15):
            items += [lambda: sent.append(time.monotonic()), log_record(n)[0], 0.1]
        self.fake.on("GET", "/v2/apps/web/logs", Stream(items))
        got: list[float] = []
        logs = []
        with self.cluster().apps.logs("web", follow=True) as stream:
            for log in stream:
                got.append(time.monotonic())
                logs.append(log)
        self.assertEqual(len(logs), 15)
        late = [round(g - s, 3) for g, s in zip(got, sent) if g - s >= 0.2]
        self.assertEqual(late, [], "every record arrived within 200 ms")
        self.assertEqual(self.fake.api_requests()[0].query, {"follow": ["true"]})

    INVALID_BYTES = (b"a\xff\xfeb", b"lone \x80 continuation", b"truncated \xe2\x82", b"overlong \xc0\xaf end")

    @staticmethod
    def invalid_utf8_answer(count: int, bad: tuple[int, ...], raw: bytes, eol: bytes) -> tuple[bytes, list[nca.Log]]:
        """The body of ``count`` records whose messages at the indexes ``bad`` are the raw bytes ``raw`` (not UTF-8, put into the JSON
        string as they are), every line ended by ``eol``, and the ``Log`` objects the SDK must yield for it (PYCOR-019, decision 69:
        decoded as UTF-8 with invalid bytes replaced)."""
        body = b""
        expected: list[nca.Log] = []
        for n in range(count):
            record = {"timestamp": 1765275243000 + n, "app_id": "web", "pod_id": "web:0:4711", "stream": "stdout",
                      "message": "@@RAW@@" if n in bad else f"line {n}"}
            body += json.dumps(record, ensure_ascii=False).encode().replace(b"@@RAW@@", raw) + eol
            message = raw.decode("utf-8", errors="replace") if n in bad else f"line {n}"
            expected.append(nca.Log(timestamp=datetime.fromtimestamp((1765275243000 + n) / 1000, UTC), app_id="web", pod_id="web:0:4711",
                                    stream="stdout", message=message))
        return body, expected

    def test_pycor_019_invalid_utf8_bytes_are_replaced_and_every_record_is_yielded_never_raised(self) -> None:
        """Invalid UTF-8 in the first, a middle and the last record, or in all of them, in 4 shapes of invalid byte; ``apps.logs`` and
        ``crons.runs.logs``, with and without ``follow``; ``\\n`` and ``\\r\\n`` terminators; one chunk per line and 7-byte chunks (an
        invalid or valid multi-byte sequence cut by a chunk edge): the message is decoded with invalid bytes replaced, no record is
        lost, merged or split, and nothing is raised."""
        routes = {"apps": ("/v2/apps/web/logs", lambda client, follow: client.apps.logs("web", follow=follow)),
                  "runs": ("/v2/runs/r-1/logs", lambda client, follow: client.crons.runs.logs("r-1", follow=follow))}
        placements = {"first": (0,), "middle": (2,), "last": (4,), "first, middle and last": (0, 2, 4)}
        client = self.cluster()
        failures: list[str] = []
        combinations = 2 * 2 * 2 * len(placements) * len(self.INVALID_BYTES) * 2
        for call, (path, open_stream) in routes.items():
            for follow in (False, True):
                for eol_name, eol in (("LF", b"\n"), ("CRLF", b"\r\n")):
                    for where, bad in placements.items():
                        for raw in self.INVALID_BYTES:
                            body, expected = self.invalid_utf8_answer(5, bad, raw, eol)
                            for chunking, chunks in (("per line", body.splitlines(keepends=True)),
                                                     ("7 bytes", [body[i:i + 7] for i in range(0, len(body), 7)])):
                                label = f"{call} follow={follow} {eol_name} bad at {where} {raw!r} chunks {chunking}"
                                self.fake.on("GET", path, Stream(chunks))
                                try:
                                    got = list(open_stream(client, follow))
                                except nca.ContainerAppsError as error:
                                    failures.append(f"{label}: raised {type(error).__name__}")
                                    continue
                                if got != expected:
                                    failures.append(f"{label}: {[log.message for log in got]!r}")
                                if (self.fake.api_requests(path=path)[-1].query.get("follow") == ["true"]) != follow:
                                    failures.append(f"{label}: the follow flag is not on the request as given")
        self.assertEqual(failures, [], f"{len(failures)} of {combinations} combinations differ; first: {failures[:3]}")

    def test_pycor_019_a_valid_multibyte_character_cut_by_a_chunk_edge_is_not_replaced(self) -> None:
        """The control of the test above: the same answer with valid UTF-8 split at every byte gives the characters, so the
        decoding the record asks for replaces only what is invalid."""
        record = {"timestamp": None, "app_id": "web", "pod_id": "p", "stream": "stderr", "message": "café € \U0001f600 ü"}
        body = json.dumps(record, ensure_ascii=False).encode() + b"\r\n"
        for size in (1, 2, 3):
            with self.subTest(chunk=size):
                self.fake.on("GET", "/v2/apps/web/logs", Stream([body[i:i + size] for i in range(0, len(body), size)]))
                (log,) = list(self.cluster().apps.logs("web"))
                self.assertEqual(log.message, record["message"])
                self.assertNotIn("�", log.message)

    def test_pycor_019_negative_control_a_build_that_drops_empty_lines_is_caught(self) -> None:
        from nabedra_container_apps import _common

        pairs = [log_record(n) for n in range(64)]
        self.fake.on("GET", "/v2/apps/web/logs", Stream(ndjson([w for w, _ in pairs])))
        original = _common.LogStream.__next__

        def dropping(self: Any) -> Any:
            while True:
                log = original(self)
                if log.message:
                    return log

        with mock.patch.object(_common.LogStream, "__next__", dropping):
            kept = list(self.cluster().apps.logs("web"))
        self.assertLess(len(kept), 64)
        self.assertNotEqual(kept, [e for _, e in pairs], "the equality check of the 10,000-record test fails on it")


# ══ PYCOR-021: cron and run calls return run snapshots ═════════════════════════════════════════════════════════════════


class RunSnapshotTests(DaemonCase):
    def setUp(self) -> None:
        super().setUp()
        self.cron = Cron("manual", pod_spec=PodSpec("busybox:1", memory="64Mi"), schedule=None)
        self.client.crons.deploy(self.cron)

    def test_pycor_021_three_triggers_of_a_manual_cron_give_three_distinct_runs_each_listed_once_and_equal_to_get(self) -> None:
        runs = [self.client.crons.runs.trigger("manual") for _ in range(3)]
        self.assertEqual(len({r.id for r in runs}), 3)
        self.assertTrue(all(isinstance(r, nca.CronRun) and r.cron_id == "manual" for r in runs))
        listed = self.client.crons.runs.list("manual")
        self.assertEqual(sorted(r.id for r in listed), sorted(r.id for r in runs), "exactly the runs the server reports, each once")
        for entry in listed:
            self.assertEqual(self.client.crons.runs.get(entry.id), entry)
        self.assertEqual(self.daemon.effects["run"], 3)
        self.assertEqual(self.client.crons.runs.list("another"), [])

    def test_pycor_021_get_sends_a_new_request_on_every_call_and_list_sends_state_as_given(self) -> None:
        run = self.client.crons.runs.trigger("manual")
        before = len(self.fake.requests_to(f"/v2/runs/{run.id}"))
        self.client.crons.runs.get(run.id)
        self.client.crons.runs.get(run.id)
        self.assertEqual(len(self.fake.requests_to(f"/v2/runs/{run.id}")) - before, 2)
        self.client.crons.runs.list("manual", state="running")
        self.assertEqual(self.fake.requests_to("/v2/runs")[-1].query, {"cron_id": ["manual"], "state": ["running"]})

    def test_pycor_021_a_run_id_r_42_names_the_result_and_wait_polls_that_runs_route(self) -> None:
        fake = self.new_fake()
        fake.on("POST", "/v2/crons/nightly/runs", dict(fx.CRON_RUN, id="r-42", cron_id="nightly", state="pending"))
        fake.on("GET", "/v2/runs/r-42", *[dict(fx.CRON_RUN, id="r-42", cron_id="nightly", state=state) for state in
                                          ("pending", "running", "running", "succeeded")])
        client = self.cluster(fake)
        run = client.crons.runs.trigger("nightly")
        self.assertEqual((run.id, run.cron_id), ("r-42", "nightly"))
        with virtual_time_context():
            done = client.crons.runs.wait(run.id, timeout="5m")
        self.assertEqual((done.id, done.state), ("r-42", "succeeded"))
        self.assertEqual(len(fake.requests_to("/v2/runs/r-42")), 4)
        self.assertEqual(fake.requests_to("/v2/runs/nightly"), [])

    def test_pycor_021_a_failed_or_cancelled_run_is_returned_by_wait_and_never_raised(self) -> None:
        for state, code in (("failed", 3), ("cancelled", None), ("succeeded", 0)):
            with self.subTest(state):
                fake = self.new_fake()
                fake.on("GET", "/v2/runs/r-9", dict(fx.CRON_RUN, id="r-9", state=state, exit_code=code, message="exit"))
                with virtual_time_context():
                    run = self.cluster(fake).crons.runs.wait("r-9", timeout="1m")
                self.assertEqual((run.state, run.exit_code), (state, code))

    def test_pycor_021_cancel_pause_and_resume_return_none(self) -> None:
        run = self.client.crons.runs.trigger("manual")
        self.fake.on("POST", f"/v2/runs/{run.id}:cancel", {})
        self.fake.on("POST", "/v2/crons/manual:pause", {})
        self.fake.on("POST", "/v2/crons/manual:resume", {})
        self.assertEqual((self.client.crons.runs.cancel(run.id), self.client.crons.pause("manual"), self.client.crons.resume("manual")),
                         (None, None, None))

    def test_pycor_021_negative_control_a_build_naming_the_result_after_the_cron_is_caught(self) -> None:
        from nabedra_container_apps import _crons

        fake = self.new_fake()
        fake.on("POST", "/v2/crons/nightly/runs", dict(fx.CRON_RUN, id="r-42", cron_id="nightly"))
        client = self.cluster(fake)
        original = _crons.CronRunCollection.trigger

        def by_cron(self: Any, cron_id: str) -> Any:
            return dataclasses.replace(original(self, cron_id), id=cron_id)

        with mock.patch.object(_crons.CronRunCollection, "trigger", by_cron):
            wrong = client.crons.runs.trigger("nightly")
        self.assertEqual(wrong.id, "nightly")
        self.assertNotEqual(wrong.id, "r-42", "the r-42 check above fails on it")


def virtual_time_context() -> Any:
    return support.virtual_time()


# ══ PYCOR-012: the public surface equals the table extracted from the plan's signature blocks ══════════════════════════

import ast  # noqa: E402
import contextlib  # noqa: E402
import glob  # noqa: E402
import inspect  # noqa: E402

PLAN_DIR = REPO_ROOT / "plans" / "1.1.0"
# qualified name in the plan -> path from a Cluster ("" for the Cluster itself)
OWNERS = {"cluster": "", "apps": "apps", "machines": "machines", "secrets": "secrets", "registries": "registries", "certificates": "certificates", "images": "images",
          "connections": "connections", "volumes": "volumes", "crons": "crons", "runs": "crons.runs", "tokens": "tokens",
          "usage": "usage", "prices": "prices", "webhooks": "webhooks"}
# plan text that is not a public signature of this SDK: ``Event.from_env`` is shown inside a webhook handler example, as
# ``Event.from_env()``; the class is checked below by its own test (``Event.from_env`` is a classmethod of ``events.Event``).
SIGNATURE = re.compile(r"^(?:@classmethod\n|@staticmethod\n)?([A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+)\(", re.M)


def plan_signatures() -> dict[str, list[tuple[str, Any, Any]]]:
    """Every qualified signature of the python blocks of ``plans/1.1.0`` (a name, its parameters and ``->``), as
    ``name -> [(parameter, kind, default)]``, parsed with ``ast`` from the plan's own text."""
    found: dict[str, list[tuple[str, Any, Any]]] = {}
    for path in sorted(glob.glob(str(PLAN_DIR / "**" / "*.md"), recursive=True)):
        text = Path(path).read_text(encoding="utf-8")
        for block in re.findall(r"```python\n(.*?)```", text, re.S):
            position = 0
            while True:
                match = SIGNATURE.search(block, position)
                if match is None:
                    break
                depth, end = 0, match.end() - 1
                while end < len(block):
                    if block[end] in "([{":
                        depth += 1
                    elif block[end] in ")]}":
                        depth -= 1
                        if depth == 0:
                            break
                    end += 1
                position = end + 1
                if not block[end + 1:end + 8].lstrip().startswith("->"):
                    continue  # a call in an example, not a signature block
                function = ast.parse(f"def f({block[match.end():end]}): pass").body[0]
                assert isinstance(function, ast.FunctionDef)
                args = function.args
                params: list[tuple[str, Any, Any]] = []
                positional = args.posonlyargs + args.args
                defaults = [inspect.Parameter.empty] * (len(positional) - len(args.defaults)) + [ast.literal_eval(d) for d in args.defaults]
                for arg, default in zip(positional, defaults):
                    params.append((arg.arg, inspect.Parameter.POSITIONAL_OR_KEYWORD, default))
                if args.vararg:
                    params.append((args.vararg.arg, inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.empty))
                for arg, default_node in zip(args.kwonlyargs, args.kw_defaults):
                    params.append((arg.arg, inspect.Parameter.KEYWORD_ONLY, inspect.Parameter.empty if default_node is None else ast.literal_eval(default_node)))
                found[match.group(1)] = params
    return found


def resolve(client: Cluster, name: str) -> tuple[Any, bool] | None:
    """The object the plan's qualified ``name`` stands for, and whether its first parameter is a ``self`` to drop."""
    head, *rest = name.split(".")
    if name.startswith("nabedra_container_apps.webhook."):
        return getattr(nca.webhook, rest[-1]), False
    if head == "Cluster":
        return getattr(Cluster, rest[0]), False
    if head == "Metric":
        return getattr(nca.Metric, rest[0]), False
    if head == "Event":
        return None
    if head == "deployment":
        return getattr(nca.Deployment, rest[0]), True
    if head == "watch":
        return getattr(nca.Watch, rest[0], None), True
    if head not in OWNERS:
        raise AssertionError(f"the plan names {name}: unknown owner")
    owner: Any = client
    for part in [p for p in OWNERS[head].split(".") if p] + rest[:-1] * (head == "cluster"):
        owner = getattr(owner, part)
    return getattr(owner, rest[-1], None), False


def compare_with_plan(client: Cluster) -> list[str]:
    problems: list[str] = []
    signatures = plan_signatures()
    for name, wanted in signatures.items():
        found = resolve(client, name)
        if found is None:
            continue
        member, drop_self = found
        if member is None:
            problems.append(f"{name}: missing")
            continue
        parameters = list(inspect.signature(member).parameters.values())
        if drop_self:
            parameters = parameters[1:]
        actual = [(p.name, p.kind, p.default) for p in parameters]
        if actual != wanted:
            problems.append(f"{name}: plan {wanted} != actual {actual}")
    return problems


@unittest.skipUnless(PLAN_DIR.is_dir(), "plans/1.1.0 is not part of this checkout")
class SurfaceFromPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = Cluster("127.0.0.1:7400", api_key=make_key(pki().ca1.pem).text)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.client.close()

    def test_pycor_012_the_signatures_extracted_from_the_plan_equal_the_public_surface(self) -> None:
        signatures = plan_signatures()
        self.assertGreaterEqual(len(signatures), 90, "the extraction found the plan's signature blocks")
        for must in ("apps.deploy", "cluster.deploy", "runs.wait", "volumes.ready", "registries.test", "prices.remove", "usage.costs",
                     "webhooks.deliveries", "tokens.create", "machines.invite", "nabedra_container_apps.webhook.verify"):
            self.assertIn(must, signatures)
        self.assertEqual(compare_with_plan(self.client), [], "0 missing methods and 0 mismatched parameters")
        self.assertEqual(list(inspect.signature(nca.Event.from_env).parameters), [], "Event.from_env() of the plan's handler example")

    def test_pycor_012_no_collection_has_a_public_method_the_plan_does_not_show(self) -> None:
        shown = {name.split(".", 1)[1] if name.startswith(("cluster.", "Cluster.")) else name for name in plan_signatures()}
        extra = []
        for head, owner_path in OWNERS.items():
            owner: Any = self.client
            for part in [p for p in owner_path.split(".") if p]:
                owner = getattr(owner, part)
            for member in dir(owner):
                if member.startswith("_") or not callable(getattr(owner, member)):
                    continue
                qualified = member if head == "cluster" else f"{head}.{member}"
                if qualified not in shown:
                    extra.append(qualified)
        self.assertEqual(extra, [], "0 extra public methods")
        self.assertNotIn("create", dir(self.client.apps))

    def test_pycor_012_result_classes_have_no_public_method_that_could_send_a_request(self) -> None:
        names = [n for n in nca.__all__ if inspect.isclass(getattr(nca, n)) and getattr(nca, n).__module__ == "nabedra_container_apps.status"]
        self.assertGreaterEqual(len(names), 18)
        for name in names:
            cls = getattr(nca, name)
            public = [m for m, value in inspect.getmembers(cls) if not m.startswith("_") and callable(value)]
            with self.subTest(name):
                self.assertEqual(public, [], "a result class has no method at all, so none can touch the network")
        remote = {n for n in ("Deployment", "Watch")}
        self.assertEqual({m for m in dir(nca.Deployment) if not m.startswith("_") and callable(getattr(nca.Deployment, m))},
                         {"status", "wait_ready"})
        self.assertIn("close", dir(nca.Watch))
        self.assertEqual(remote, {"Deployment", "Watch"})

    def test_pycor_012_negative_control_removing_registries_test_makes_the_comparison_fail(self) -> None:
        self.assertEqual(compare_with_plan(self.client), [])
        original = vars(nca.RegistryCollection)["test"]
        delattr(nca.RegistryCollection, "test")
        try:
            problems = compare_with_plan(self.client)
        finally:
            setattr(nca.RegistryCollection, "test", original)
        self.assertEqual(problems, ["registries.test: missing"])
        self.assertEqual(compare_with_plan(self.client), [])


# ══ PYCOR-023: the package root exports exactly the new interface ═════════════════════════════════════════════════════

RECORD_NAMES = {
    "Cluster", "App", "PodSpec", "Autoscale", "Metric", "Route", "Handler", "Volume", "Connection", "Cron", "Webhook", "Secret",
    "PriceSheet", "Price", "Deployment", "DeploymentStatus", "Change", "Revision", "AppStatus", "Pod", "Machine", "Event", "Delivery",
    "Watch", "Token", "SecretInfo", "RegistryInfo", "Certificate", "VolumeStatus", "CronRun", "UsageRow", "CostRow", "ClusterStatus", "ClusterResources",
    "Quantity", "Metrics", "Log", "CheckResult", "AppCollection", "MachineCollection", "SecretCollection", "RegistryCollection", "CertificateCollection",
    "ImageCollection", "ConnectionCollection", "VolumeCollection", "CronCollection", "CronRunCollection", "TokenCollection",
    "UsageCollection", "PriceCollection", "WebhookCollection", "ContainerAppsError", "ValidationError", "AuthenticationError",
    "ForbiddenError", "NotFoundError", "ConflictError", "UnavailableError", "TransportError", "UnknownOutcomeError", "TimeoutError",
    "DeploymentFailedError", "SupersededError", "DeploymentStoppedError", "CursorExpiredError", "Duration", "Timeout", "Size", "JSON",
    "JSONValue", "TokenScope", "PodState", "MachineState", "RunState", "DeploymentState", "DeploymentAction",
}
REMOVED_1_0_0 = ["Blueprint", "Credentials", "Cell", "Placement", "MachineSelector", "Resources", "Capacity", "HealthCheck", "Lifecycle",
                 "Registry", "Image", "StorageDriver", "Mount", "Autoscaling", "MachineAutoscaling", "Job", "Role", "EventType", "Plan",
                 "ExecResult", "PodHandle", "AppHandle"]
DEFERRED = ["Snapshot", "Network", "Bootstrap", "Daemon", "Topology", "Gossip", "Consensus"]


def plan_type_names() -> set[str]:
    """Class and alias names of the plan's python blocks (``class X`` and ``X = Literal[...]``)."""
    names: set[str] = set()
    for path in glob.glob(str(PLAN_DIR / "**" / "*.md"), recursive=True):
        for block in re.findall(r"```python\n(.*?)```", Path(path).read_text(encoding="utf-8"), re.S):
            names |= set(re.findall(r"^class (\w+)", block, re.M))
            names |= set(re.findall(r"^(\w+)\s*=\s*(?:Literal|Union|Mapping|Sequence)\b", block, re.M))
    return names


def leftovers(modules: list[Any]) -> list[str]:
    return [f"{getattr(m, '__name__', m)}.{name}" for m in modules for name in REMOVED_1_0_0 + DEFERRED if name in dir(m)]


def package_modules() -> list[Any]:
    import importlib
    import pkgutil

    return [nca] + [importlib.import_module(info.name) for info in pkgutil.walk_packages(nca.__path__, "nabedra_container_apps.")]


class ExportsTests(FakeCase):
    def test_pycor_023_every_name_the_plan_and_the_record_show_imports_in_a_fresh_interpreter_and_all_matches_in_both_directions(self) -> None:
        wanted = set(RECORD_NAMES) | (plan_type_names() if PLAN_DIR.is_dir() else set())
        if PLAN_DIR.is_dir():
            self.assertGreaterEqual(len(plan_type_names()), 35)
            self.assertLessEqual(plan_type_names(), set(nca.__all__), "every name of the plan's blocks is exported")
        script = "import sys\nfailures = []\nfor name in sys.argv[1:]:\n    try:\n        exec('from nabedra_container_apps import ' + name)\n" \
                 "    except Exception as error:\n        failures.append(f'{name}: {error!r}')\nprint(failures)\n"
        source = str(Path(nca.__file__).resolve().parent.parent)
        done = subprocess.run([sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {source!r})\n" + script, *sorted(wanted)],
                              capture_output=True, text=True, timeout=120)
        self.assertEqual((done.returncode, done.stdout.strip()), (0, "[]"), done.stderr)
        self.assertEqual(set(nca.__all__) - wanted, {"webhook", "__version__"})
        self.assertEqual(wanted - set(nca.__all__), set())
        self.assertEqual(len(nca.__all__), len(set(nca.__all__)), "no name twice")
        for name in ("webhook", "__version__"):
            self.assertTrue(hasattr(nca, name))

    def test_pycor_023_the_29_removed_or_deferred_names_are_absent_from_the_root_and_every_module(self) -> None:
        self.assertEqual(len(REMOVED_1_0_0) + len(DEFERRED), 29)
        modules = package_modules()
        self.assertGreaterEqual(len(modules), 20)
        self.assertEqual(leftovers(modules), [])

    def test_pycor_023_negative_control_re_exporting_credentials_is_caught(self) -> None:
        with mock.patch.object(nca, "Credentials", nca.Cluster, create=True):
            self.assertEqual(leftovers([nca]), ["nabedra_container_apps.Credentials"])

    def test_pycor_023_the_objects_of_20_different_calls_are_instances_of_the_root_names(self) -> None:
        self.fake.fallback = fx.catalogue
        self.fake.on("GET", "/v2/events", Stream([], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        self.fake.on("GET", "/v2/apps/web/logs", Stream([fx.LOG_LINE]))
        self.fake.on("PUT", "/v2/apps/api", fx.DEPLOYMENT)
        c = self.cluster()
        today = date(2026, 12, 9)
        deployment = c.apps.deploy(web("api"))
        seen: dict[str, Any] = {
            "Cluster": c, "ClusterStatus": c.status(), "ClusterResources": c.resources(), "Quantity": c.resources().capacity,
            "Metrics": c.metrics(), "Deployment": deployment, "Change": c.apps.deploy(web("api")).changes, "App": c.apps.get("web"),
            "AppStatus": c.apps.status("web"), "Pod": c.apps.pods("web"), "Revision": c.apps.history("web"), "Delivery": c.apps.deliveries("web"),
            "Machine": c.machines.get("m-1"), "SecretInfo": c.secrets.get("db-password"), "RegistryInfo": c.registries.get("ghcr.io"),
            "CheckResult": c.registries.test("ghcr.io"), "CronRun": c.crons.runs.get("r-1"), "Cron": c.crons.get("nightly-report"),
            "Connection": c.connections.get("a"), "Webhook": c.webhooks.get("ops-slack"), "PriceSheet": c.prices.get(),
            "Token": c.tokens.list(), "UsageRow": c.usage.query(today, today), "CostRow": c.usage.costs(today, today),
            "VolumeStatus": c.volumes.status("postgres", "pgdata"), "Log": list(c.apps.logs("web")),
            "AppCollection": c.apps, "CronRunCollection": c.crons.runs, "WebhookCollection": c.webhooks,
        }
        watch = c.watch()
        seen["Watch"] = watch
        watch.close()
        checked = 0
        for name, value in seen.items():
            for item in (value if isinstance(value, list) else [value]):
                with self.subTest(name):
                    self.assertIs(type(item), getattr(nca, name))
                    self.assertEqual(type(item).__module__.split(".")[0], "nabedra_container_apps")
                    checked += 1
        self.assertGreaterEqual(len(seen), 15)
        self.assertGreaterEqual(checked, 20)
        for name in seen:
            self.assertIn(name, nca.__all__)


# ══ PYCOR-024: one URL and one nca_v1 key are enough ═══════════════════════════════════════════════════════════════════

CONNECT_SCRIPT = """
import json, sys
sys.path.insert(0, sys.argv[1])
import nabedra_container_apps as nca
endpoint, key = sys.stdin.read().split()
if len(sys.argv) > 2 and sys.argv[2] == "mutant":
    import os
    original = nca.Cluster.__init__
    def reads_the_environment(self, *a, **kw):
        os.environ["HOME"]  # a build that needs HOME, an NCA_* variable or a CA file
        return original(self, *a, **kw)
    nca.Cluster.__init__ = reads_the_environment
with nca.Cluster(endpoint, api_key=key) as cluster:
    print(json.dumps(cluster.status().id))
"""


class OneKeyIsEnoughTests(FakeCase):
    def run_empty(self, fake: FakeCluster, key: str, *extra: str) -> subprocess.CompletedProcess[str]:
        env: dict[str, str] = {"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {}
        source = str(Path(nca.__file__).resolve().parent.parent)
        return subprocess.run([sys.executable, "-c", CONNECT_SCRIPT, source, *extra], input=f"{fake.endpoint} {key}", env=env,
                              capture_output=True, text=True, timeout=60)

    def test_pycor_024_a_process_with_an_empty_environment_connects_with_an_admin_key_and_a_read_key(self) -> None:
        self.fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
        for label, key in (("admin key", self.fake.api_key.text), ("read key", self.fake.make_key().text)):
            with self.subTest(label):
                done = self.run_empty(self.fake, key)
                self.assertEqual((done.returncode, json.loads(done.stdout)), (0, fx.CLUSTER_STATUS["id"]), done.stderr)
                self.assertEqual(done.stderr, "")
        self.assertEqual(len(self.fake.requests_to("/v2/cluster/status")), 2)
        for request in self.fake.api_requests():
            self.assertEqual(request.headers["authorization"].split(".")[0], "Bearer nca_v1")

    def test_pycor_024_negative_control_a_build_that_reads_the_environment_fails_the_empty_environment_run(self) -> None:
        self.fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
        done = self.run_empty(self.fake, self.fake.api_key.text, "mutant")
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("KeyError", done.stderr)
        self.assertEqual(self.fake.api_requests(), [])


# ══ PYCOR-025, 026, 027: the case tables, played through the scripted endpoint ═════════════════════════════════════════

def nested(spec: Any, body: dict[str, Any]) -> Any:
    """The part of a deploy body that holds ``spec`` (a sub-spec travels inside the declaration ``deploy_spec`` wrapped it in)."""
    if isinstance(spec, (App, Cron, Connection, Webhook, PriceSheet)):
        return body
    if isinstance(spec, PodSpec):
        return body["pod_spec"]
    if isinstance(spec, Route):
        return body["routes"][0]
    if isinstance(spec, Volume):
        return body["volumes"]["/data"]
    if isinstance(spec, Autoscale):
        return body["scale"]
    if isinstance(spec, Metric):
        return body["scale"]["rules"][0]
    if isinstance(spec, Handler):
        return body["handlers"][0]
    if isinstance(spec, Price):
        return body["rules"][0]
    raise AssertionError(type(spec))


DEPLOYABLE = (App, Cron, Connection, Webhook, PriceSheet, PodSpec, Route, Volume, Autoscale, Metric, Handler, Price)
RULE_TABLES = {"PYCOR-025": rules_v2.PYCOR_025, "PYCOR-026": rules_v2.PYCOR_026, "PYCOR-027": rules_v2.PYCOR_027}
SPEC_TABLES = {
    "PYCOR-025": (ts.bad_app_cases, ts.good_app_cases),
    "PYCOR-026": (ts.bad_pod_cases, ts.good_pod_cases),
    "PYCOR-027": (ts.bad_scale_cases, ts.good_scale_cases),
}


def all_cases(record: str) -> tuple[list[tuple[str, Callable[[], Any], str | None]], list[tuple[str, Callable[[], Any]]]]:
    """``(refused cases with their path or None, accepted cases)`` of the record: the spec tables and the v2.md rule tables."""
    bad_fn, good_fn = SPEC_TABLES[record]
    bad: list[tuple[str, Callable[[], Any], str | None]] = [(label, build, path) for label, build, path in bad_fn()]
    good: list[tuple[str, Callable[[], Any]]] = list(good_fn())
    for rule, (refused, accepted) in RULE_TABLES[record].items():
        bad += [(f"{rule[:40]}: {label}", build, None) for label, build in refused]
        good += [(f"{rule[:40]}: {label}", build) for label, build in accepted]
    return bad, good


class CaseTablesThroughTheEndpointTests(FakeCase):
    MINIMUM = {"PYCOR-025": 130, "PYCOR-026": 150, "PYCOR-027": 150}

    def run_table(self, record: str) -> None:
        bad, good = all_cases(record)
        self.assertGreaterEqual(len(bad) + len(good), self.MINIMUM[record], "the table is as large as the record's")
        self.assertGreaterEqual(len(bad), 3 * len(RULE_TABLES[record]) // 2)
        serve(self.fake)
        client = self.cluster()
        for label, build, path in bad:
            with self.subTest(f"refused: {label}"):
                before = len(self.fake.requests)
                with AuditRecorder("socket.") as audit, self.assertRaises(nca.ValidationError) as caught:
                    deploy_spec(client, build())  # built, then (when it can be built) deployed
                self.assertEqual(audit.names, [], "no network I/O")
                self.assertEqual(len(self.fake.requests), before, "0 requests")
                self.assertTrue(caught.exception.path, "the error names the field")
                self.assertTrue(caught.exception.message.startswith(f"{caught.exception.path}: "), caught.exception.message)
                if path is not None:
                    self.assertEqual(caught.exception.path, path)
        sent = 0
        for label, build in good:
            spec = build()
            if not isinstance(spec, DEPLOYABLE):
                continue
            with self.subTest(f"accepted: {label}"):
                before = len(self.fake.api_requests())
                deploy_spec(client, spec)
                (request,) = self.fake.api_requests()[before:]
                self.assertEqual(nested(spec, request.json()), spec.to_dict())
                sent += 1
        self.assertGreaterEqual(sent, len(good) // 2, "most accepted cases are declarations that deploy")

    def test_pycor_025_the_app_route_volume_label_and_secret_cases_refuse_before_any_request_and_accept_with_the_exact_body(self) -> None:
        self.run_table("PYCOR-025")

    def test_pycor_026_the_podspec_handler_and_cron_cases_refuse_before_any_request_and_accept_with_the_exact_body(self) -> None:
        self.run_table("PYCOR-026")

    def test_pycor_027_the_autoscale_metric_connection_webhook_and_price_cases_refuse_before_any_request_and_accept_with_the_exact_body(self) -> None:
        self.run_table("PYCOR-027")

    def reaches_the_endpoint(self, build: Callable[[], Any]) -> int:
        fake = self.new_fake()
        serve(fake)
        deploy_spec(self.cluster(fake), build())
        return len(fake.api_requests())

    def refused_without_a_request(self, build: Callable[[], Any]) -> bool:
        fake = self.new_fake()
        serve(fake)
        try:
            deploy_spec(self.cluster(fake), build())
        except nca.ValidationError:
            return not fake.api_requests()
        return False

    def test_pycor_025_negative_control_without_the_trailing_hyphen_check_the_case_reaches_the_endpoint(self) -> None:
        def case() -> App:
            return web("web-")

        self.assertTrue(self.refused_without_a_request(case))
        with mock.patch.object(specs_module, "_DNS_LABEL", re.compile(r"[a-z0-9][a-z0-9-]*")):
            self.assertEqual(self.reaches_the_endpoint(case), 1)

    def test_pycor_026_negative_control_without_the_max_memory_check_the_case_reaches_the_endpoint(self) -> None:
        def case() -> App:
            return App("web", pod_spec=PodSpec("nginx:1", memory="512Mi", max_memory="256Mi"))

        self.assertTrue(self.refused_without_a_request(case))
        original = specs_module._check_size

        def unchecked(value: Any, path: str) -> int:
            return 1 << 40 if path == "max_memory" else original(value, path)

        with mock.patch.object(specs_module, "_check_size", unchecked):
            self.assertEqual(self.reaches_the_endpoint(case), 1)

    def test_pycor_027_negative_control_accepting_a_float_price_lets_it_reach_the_endpoint(self) -> None:
        def case() -> PriceSheet:
            return PriceSheet(rules=[Price(cpu_core_hour=0.012)])  # type: ignore[arg-type]

        self.assertTrue(self.refused_without_a_request(case))
        with mock.patch.object(specs_module, "_check_price", lambda value, path: str(value)):
            self.assertEqual(self.reaches_the_endpoint(case), 1)


# ══ PYCOR-028: webhook.verify returns the event watch() yields, aware UTC ═════════════════════════════════════════════

import hmac as _hmac  # noqa: E402

WEBHOOK_SECRET = "whsec-gap-a-0123456789abcdefghijklmnop"
WEBHOOK_EVENT = {"id": 4711, "cursor": 4711, "type": "capacity.needed", "timestamp": 1765275243123,
                 "cluster_id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10", "app_id": None, "machine_id": "00000000000000a1",
                 "data": {"shortage_id": "sh-9", "pending_since": "2026-12-09T10:14:03Z", "nested": {"a": [1, 2.5, None]}}}


def signed(body: bytes, *, secret: str = WEBHOOK_SECRET, stamp: int | None = None) -> dict[str, str]:
    t = stamp if stamp is not None else time.time_ns() // 1_000_000
    digest = _hmac.new(secret.encode(), str(t).encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
    return {"X-NCA-Signature": f"t={t},v1={digest}"}


class VerifyEqualsWatchTests(FakeCase):
    def watched(self, wire: dict[str, Any]) -> Any:
        self.fake.on("GET", "/v2/events", Stream([wire], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        watch = self.cluster().watch()
        try:
            return next(iter(watch))
        finally:
            watch.close()

    def test_pycor_028_the_verified_event_equals_the_event_watch_yields_for_the_same_json(self) -> None:
        body = json.dumps(WEBHOOK_EVENT, separators=(",", ":")).encode()
        verified = nca.webhook.verify(body, signed(body), secret=WEBHOOK_SECRET)
        self.assertEqual(verified, self.watched(WEBHOOK_EVENT))
        self.assertEqual((verified.id, verified.cursor, verified.type, verified.cluster_id, verified.app_id, verified.machine_id, verified.data),
                         (4711, 4711, "capacity.needed", WEBHOOK_EVENT["cluster_id"], None, "00000000000000a1", WEBHOOK_EVENT["data"]))
        self.assertEqual(verified.timestamp, datetime(2025, 12, 9, 10, 14, 3, 123000, tzinfo=UTC))
        self.assertIs(verified.timestamp.tzinfo, UTC)

    def test_pycor_028_a_delivery_recorded_in_another_encoding_and_header_spelling_gives_the_same_event(self) -> None:
        pretty = json.dumps(WEBHOOK_EVENT, indent=2, ensure_ascii=False).encode("utf-8")
        old = int(time.time() * 1000) - 3 * 24 * 3600 * 1000  # a recording made three days ago
        headers = {k.lower(): v for k, v in signed(pretty, stamp=old).items()}
        event = nca.webhook.verify(pretty, headers, secret=WEBHOOK_SECRET, max_skew="7d")
        self.assertEqual(event, self.watched(WEBHOOK_EVENT))
        with self.assertRaises(nca.AuthenticationError):
            nca.webhook.verify(pretty, headers, secret=WEBHOOK_SECRET)  # the default 5 m window refuses the recording

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset (POSIX)")
    def test_pycor_028_negative_control_a_timestamp_read_as_naive_local_time_fails_the_aware_utc_check(self) -> None:
        from nabedra_container_apps import events as events_module

        body = json.dumps(WEBHOOK_EVENT).encode()
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "Asia/Kolkata"
        time.tzset()
        try:
            good = nca.webhook.verify(body, signed(body), secret=WEBHOOK_SECRET)
            self.assertEqual(good.timestamp.utcoffset(), timedelta(0))
            with mock.patch.object(events_module, "datetime_from_ms", lambda ms, path="": datetime.fromtimestamp(ms / 1000)):
                naive = nca.webhook.verify(body, signed(body), secret=WEBHOOK_SECRET)
            self.assertIsNone(naive.timestamp.tzinfo)
            self.assertNotEqual(naive.timestamp.replace(tzinfo=UTC), good.timestamp, "it is five and a half hours off under this TZ")
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()


# ══ PYCMP-004, PYCMP-005, PYCMP-008: the wheel and the sdist, installed into fresh virtual environments ═══════════════════
#
# The build is the PEP 517 backend of ``pyproject.toml`` (setuptools) run offline on a copy of ``sdk/python`` (what ``python -m build``
# does after it has installed the backend; ``build`` itself is not needed). The artifacts are installed with ``pip install --no-index
# --no-deps`` into new venvs that hold nothing else, and a smoke program runs inside each against the fake cluster in this process.
# The criteria that need the live cluster (the end-to-end suite inside the venv), the other Python versions (3.12, 3.13) and Windows
# are in the coverage map as live-only; ``NCA_PYTHONS`` names more interpreters for the install checks below.

import atexit  # noqa: E402
import importlib.util  # noqa: E402
import venv as venv_module  # noqa: E402

SMOKE = r"""
import importlib.metadata as md, json, pathlib, ssl, sys
before = set(sys.modules)
endpoint, key = sys.argv[1], sys.argv[2]
flags = []
original = ssl.SSLContext.wrap_socket
def spy(self, *args, **kw):
    flags.append({"strict": bool(self.verify_flags & ssl.VERIFY_X509_STRICT), "verify_mode": int(self.verify_mode),
                  "check_hostname": bool(self.check_hostname)})
    return original(self, *args, **kw)
ssl.SSLContext.wrap_socket = spy
import datetime
import nabedra_container_apps as nca
day = datetime.date(2026, 12, 9)
app = nca.App("web", pod_spec=nca.PodSpec("nginx:1"))
done = []
with nca.Cluster(endpoint, api_key=key) as c:
    for name, call in [
        ("status", lambda: c.status()), ("resources", lambda: c.resources()), ("metrics", lambda: c.metrics()),
        ("deploy", lambda: c.deploy(app)), ("apps.list", lambda: c.apps.list()), ("apps.get", lambda: c.apps.get("web")),
        ("apps.deploy", lambda: c.apps.deploy(app)), ("apps.status", lambda: c.apps.status("web")), ("apps.pods", lambda: c.apps.pods("web")),
        ("apps.history", lambda: c.apps.history("web")), ("machines.list", lambda: c.machines.list()), ("secrets.list", lambda: c.secrets.list()),
        ("secrets.set", lambda: c.secrets.set("a", "b")), ("registries.list", lambda: c.registries.list()), ("crons.list", lambda: c.crons.list()),
        ("tokens.list", lambda: c.tokens.list()), ("usage.query", lambda: c.usage.query(day, day)), ("prices.get", lambda: c.prices.get()),
        ("webhooks.list", lambda: c.webhooks.list()), ("images.resolve", lambda: c.images.resolve("nginx:1")),
    ]:
        call()
        done.append(name)
package = pathlib.Path(nca.__file__).parent
standard = set(sys.stdlib_module_names)
new = sorted({m.split(".")[0] for m in set(sys.modules) - before})
print(json.dumps({
    "version": nca.__version__, "dist_version": md.version("nabedra-container-apps"), "requires": md.requires("nabedra-container-apps"),
    "files": sorted(str(p.relative_to(package)) for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts),
    "foreign": [m for m in new if m not in standard and m != "nabedra_container_apps"], "calls": done, "flags": flags,
    "python": list(sys.version_info[:2]),
}))
"""


def run_command(command: list[str], **kw: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, timeout=900, **kw)


def backend_path() -> str | None:
    """The directory holding setuptools in this interpreter: the build backend that is 'already installed'."""
    if importlib.util.find_spec("setuptools") is None:
        return None
    import setuptools

    return str(Path(setuptools.__file__).resolve().parent.parent)


_WORK: dict[str, Any] = {}


def workdir() -> Path:
    if "dir" not in _WORK:
        _WORK["dir"] = Path(tempfile.mkdtemp(prefix="nca-gap-a-"))
        atexit.register(shutil.rmtree, _WORK["dir"], True)
    return _WORK["dir"]


def build_copy(name: str, mutate: Callable[[Path], None] | None = None) -> tuple[Path, Path, Path]:
    """Copies ``sdk/python`` (without the tests) to a new directory, applies ``mutate`` to the copy and builds the wheel and the sdist
    with the PEP 517 backend, offline. Returns ``(copy, wheel, sdist)``."""
    copy_root = workdir() / name
    shutil.rmtree(copy_root, ignore_errors=True)
    shutil.copytree(SDK_ROOT, copy_root, ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", "*.egg-info", "build", "dist"))
    if mutate:
        mutate(copy_root)
    out = workdir() / f"{name}-dist"
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir()
    for step in ("build_wheel", "build_sdist"):  # one process each: setuptools keeps state between the two hooks
        code = f"import sys; from setuptools import build_meta as b; b.{step}(sys.argv[1])"
        done = run_command([sys.executable, "-c", code, str(out)], cwd=copy_root)
        if done.returncode:
            raise AssertionError(f"the offline {step} failed:\n{done.stdout}\n{done.stderr}")
    (wheel,), (sdist,) = list(out.glob("*.whl")), list(out.glob("*.tar.gz"))
    return copy_root, wheel, sdist


def built() -> tuple[Path, Path, Path]:
    if "built" not in _WORK:
        _WORK["built"] = build_copy("release")
    return _WORK["built"]


def source_files() -> list[str]:
    package = SDK_ROOT / "src" / "nabedra_container_apps"
    return sorted(str(p.relative_to(package)) for p in package.rglob("*") if p.is_file() and "__pycache__" not in p.parts)


def wheel_files(wheel: Path) -> list[str]:
    with zipfile.ZipFile(wheel) as archive:
        return sorted(n.split("/", 1)[1] for n in archive.namelist() if n.startswith("nabedra_container_apps/") and not n.endswith("/"))


def venv_python(root: Path) -> str:
    return str(root / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python"))


def pip_target(python: str, *arguments: str, backend: bool = False) -> subprocess.CompletedProcess[str]:
    """The host's pip acting on the environment of ``python`` (a venv without pip of its own); ``backend``: the already installed
    setuptools stays reachable for a build without isolation (an offline sdist build)."""
    env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1", PIP_NO_INDEX="1")
    env.pop("PYTHONPATH", None)
    if backend:
        env["PYTHONPATH"] = backend_path() or ""
    return run_command([sys.executable, "-m", "pip", "--python", python, *arguments], env=env)


def fresh_venv(name: str, *, with_pip: bool) -> str:
    root = workdir() / name
    venv_module.EnvBuilder(with_pip=with_pip, clear=True, symlinks=os.name != "nt").create(root)
    return venv_python(root)


def installed(kind: str) -> str:
    """The python of a fresh venv that holds only the wheel (with its own pip) or only the sdist's build (without pip)."""
    key = f"venv-{kind}"
    if key not in _WORK:
        _, wheel, sdist = built()
        if kind == "wheel":
            python = fresh_venv("venv-wheel", with_pip=True)
            done = run_command([python, "-m", "pip", "install", "--no-index", "--no-deps", "--disable-pip-version-check", str(wheel)])
        else:
            python = fresh_venv("venv-sdist", with_pip=False)
            done = pip_target(python, "install", "--no-index", "--no-deps", "--no-build-isolation", str(sdist), backend=True)
        if done.returncode:
            raise AssertionError(f"pip could not install the {kind}:\n{done.stdout}\n{done.stderr}")
        _WORK[key] = python
    return _WORK[key]


@unittest.skipIf(backend_path() is None, "the build backend (setuptools) is not installed in this interpreter")
class PackagingTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake.fallback = fx.catalogue

    def smoke(self, python: str) -> dict[str, Any]:
        done = run_command([python, "-I", "-c", SMOKE, self.fake.endpoint, self.fake.api_key.text])
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    # -- the artifacts (PYCMP-008) ---------------------------------------------------------------------------------------
    def test_pycmp_008_the_wheel_is_pure_python_py3_none_any_and_the_sdist_comes_from_the_same_source(self) -> None:
        _, wheel, sdist = built()
        self.assertEqual(wheel.name, "nabedra_container_apps-1.1.0-py3-none-any.whl")
        self.assertRegex(sdist.name, r"^nabedra[_-]container[_-]apps-1\.1\.0\.tar\.gz$")
        with zipfile.ZipFile(wheel) as archive:
            info = "nabedra_container_apps-1.1.0.dist-info/"
            tags = archive.read(info + "WHEEL").decode()
            metadata = archive.read(info + "METADATA").decode()
        self.assertIn("Tag: py3-none-any", tags)
        self.assertIn("Root-Is-Purelib: true", tags)
        self.assertIn("Name: nabedra-container-apps", metadata)
        self.assertIn("Version: 1.1.0", metadata)
        self.assertIn("Requires-Python: >=3.11", metadata)
        self.assertEqual([line for line in metadata.splitlines() if line.startswith("Requires-Dist")], [], "0 Requires-Dist lines")
        self.assertEqual(wheel_files(wheel), source_files(), "every module and py.typed, nothing else")
        self.assertIn("py.typed", wheel_files(wheel))
        with tarfile.open(sdist) as archive:
            names = {n.split("/", 1)[1] for n in archive.getnames() if "/" in n}
        self.assertTrue({"pyproject.toml", "src/nabedra_container_apps/py.typed", "src/nabedra_container_apps/__init__.py"} <= names)
        self.assertEqual(sorted(n[len("src/nabedra_container_apps/"):] for n in names if n.startswith("src/nabedra_container_apps/")
                                and not n.endswith("/") and "__pycache__" not in n), source_files())

    def test_pycmp_008_the_wheel_and_the_sdist_install_the_same_files_and_report_the_distribution_version(self) -> None:
        from_wheel, from_sdist = self.smoke(installed("wheel")), self.smoke(installed("sdist"))
        for label, result in (("wheel", from_wheel), ("sdist", from_sdist)):
            with self.subTest(label):
                self.assertEqual((result["version"], result["dist_version"]), ("1.1.0", "1.1.0"))
                self.assertEqual(result["files"], source_files())
                self.assertIn("py.typed", result["files"])
                self.assertEqual(len(result["calls"]), 20)
        self.assertEqual(from_wheel["files"], from_sdist["files"], "the installed file lists of the two venvs are equal")

    def test_pycmp_008_the_sdist_builds_into_a_wheel_offline_when_the_backend_is_installed(self) -> None:
        _, wheel, sdist = built()
        target = workdir() / "from-sdist"
        with tarfile.open(sdist) as archive:
            archive.extractall(target, filter="data") if sys.version_info >= (3, 12) else archive.extractall(target)  # noqa: S202
        (root,) = list(target.iterdir())
        out = workdir() / "from-sdist-dist"
        out.mkdir()
        done = run_command([sys.executable, "-c", "import sys; from setuptools import build_meta as b; print(b.build_wheel(sys.argv[1]))", str(out)],
                           cwd=root, env=dict(os.environ, PIP_NO_INDEX="1", HTTPS_PROXY="http://127.0.0.1:9", HTTP_PROXY="http://127.0.0.1:9"))
        self.assertEqual(done.returncode, 0, done.stderr)
        (rebuilt,) = out.glob("*.whl")
        self.assertEqual(rebuilt.name, wheel.name)
        self.assertEqual(wheel_files(rebuilt), wheel_files(wheel))

    def test_pycmp_008_negative_control_a_build_that_leaves_py_typed_out_fails_the_list_comparison(self) -> None:
        def strip(root: Path) -> None:  # the wrong build: the marker is left out of the package data
            with (root / "pyproject.toml").open("a") as handle:
                handle.write('\n[tool.setuptools.exclude-package-data]\nnabedra_container_apps = ["py.typed"]\n')

        _, wheel, _ = built()
        _, mutated, _ = build_copy("no-py-typed", strip)
        self.assertEqual(wheel_files(wheel), source_files())
        self.assertNotIn("py.typed", wheel_files(mutated))
        self.assertNotEqual(wheel_files(mutated), source_files())

    # -- the standard library only (PYCMP-004) -----------------------------------------------------------------------------
    def test_pycmp_004_a_venv_with_only_the_wheel_has_no_other_package_and_pip_check_passes(self) -> None:
        python = installed("wheel")
        listing = json.loads(run_command([python, "-m", "pip", "list", "--format=json", "--disable-pip-version-check"]).stdout)
        names = {item["name"].lower() for item in listing}
        self.assertIn("nabedra-container-apps", names)
        self.assertIn("pip", names)
        self.assertEqual(names - {"pip", "setuptools", "nabedra-container-apps"}, set(), "nothing but pip (and the setuptools ensurepip adds on 3.11) and the SDK")
        check = run_command([python, "-m", "pip", "check", "--disable-pip-version-check"])
        self.assertEqual((check.returncode, check.stdout.strip()), (0, "No broken requirements found."))

    def test_pycmp_004_every_public_call_works_in_the_venv_and_every_module_loaded_is_the_package_or_the_standard_library(self) -> None:
        result = self.smoke(installed("wheel"))
        self.assertEqual(result["foreign"], [], "a module outside the standard library was imported")
        self.assertEqual(result["requires"], None, "the distribution requires nothing")
        self.assertEqual(len(result["calls"]), 20)

    def test_pycmp_004_negative_control_an_import_of_requests_makes_the_smoke_fail_in_a_bare_venv(self) -> None:
        def add_import(root: Path) -> None:
            path = root / "src" / "nabedra_container_apps" / "_json.py"
            path.write_text(path.read_text() + "\nimport requests  # noqa: E402,F401\n")

        _, wheel, _ = build_copy("with-requests", add_import)
        python = fresh_venv("venv-requests", with_pip=False)
        done = pip_target(python, "install", "--no-index", "--no-deps", str(wheel))
        self.assertEqual(done.returncode, 0, done.stderr)
        failed = run_command([python, "-I", "-c", SMOKE, self.fake.endpoint, self.fake.api_key.text])
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("ModuleNotFoundError: No module named 'requests'", failed.stderr)
        self.assertEqual(self.fake.requests, [], "it failed at import, before any call")

    # -- the Python versions (PYCMP-005) -----------------------------------------------------------------------------------
    def test_pycmp_005_the_sdks_tls_context_verifies_the_chain_and_the_host_and_is_strict_on_3_13_and_later(self) -> None:
        result = self.smoke(installed("wheel"))
        self.assertGreaterEqual(len(result["flags"]), 1, "at least one TLS connection was made")
        for flags in result["flags"]:
            self.assertEqual((flags["verify_mode"], flags["check_hostname"]), (int(ssl.CERT_REQUIRED), True))
            if tuple(result["python"]) >= (3, 13):
                self.assertTrue(flags["strict"], "X.509 strict mode is left on")
        self.assertEqual(tuple(result["python"]), sys.version_info[:2])

    def test_pycmp_005_in_this_process_the_context_the_sdk_connects_with_is_strict_on_3_13_and_later(self) -> None:
        flags: list[int] = []
        original = ssl.SSLContext.wrap_socket

        def spy(self: ssl.SSLContext, *args: Any, **kw: Any) -> Any:
            if not kw.get("server_side"):  # the fake's own server sockets go through here too
                flags.append(int(self.verify_flags & ssl.VERIFY_X509_STRICT))
            return original(self, *args, **kw)

        with mock.patch.object(ssl.SSLContext, "wrap_socket", spy):
            self.fake.on("GET", "/v2/cluster/status", fx.CLUSTER_STATUS)
            self.cluster().status()
        self.assertTrue(flags)
        self.assertEqual(all(flags), sys.version_info >= (3, 13))

    def test_pycmp_005_pip_on_3_10_refuses_to_install_the_wheel(self) -> None:
        old = os.environ.get("NCA_OLD_PYTHON") or shutil.which("python3.10") or str(Path.home() / ".local" / "bin" / "python3.10")
        if not Path(old).exists():
            self.skipTest("no Python 3.10 on this machine (NCA_OLD_PYTHON)")
        _, wheel, _ = built()
        done = run_command([old, "-m", "pip", "install", "--dry-run", "--break-system-packages", "--no-index", "--no-deps", "--disable-pip-version-check", str(wheel)])
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("requires a different Python", done.stderr)
        self.assertIn(">=3.11", done.stderr)

    @unittest.skipUnless(os.environ.get("NCA_PYTHONS"), "NCA_PYTHONS names more interpreters (3.12, 3.13, ...) to install into")
    def test_pycmp_005_the_wheel_installs_and_works_in_a_fresh_venv_of_every_interpreter_of_nca_pythons(self) -> None:
        _, wheel, _ = built()
        for interpreter in [p for p in os.environ["NCA_PYTHONS"].split(os.pathsep) if p]:
            with self.subTest(interpreter):
                root = workdir() / ("venv-" + re.sub(r"\W", "_", interpreter))
                done = run_command([interpreter, "-m", "venv", str(root)])
                self.assertEqual(done.returncode, 0, done.stderr)
                python = venv_python(root)
                done = run_command([python, "-m", "pip", "install", "--no-index", "--no-deps", "--disable-pip-version-check", str(wheel)])
                self.assertEqual(done.returncode, 0, done.stderr)
                result = self.smoke(python)
                self.assertEqual((result["version"], result["foreign"], len(result["calls"])), ("1.1.0", [], 20))
                if tuple(result["python"]) >= (3, 13):
                    self.assertTrue(all(f["strict"] for f in result["flags"]))
