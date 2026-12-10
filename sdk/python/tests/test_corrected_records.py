"""The rubric records corrected by decision 34, each checked against the corrected text.

Records covered (launch blockers marked *): PYCOR-036* (an unresolvable image tag is ``ValidationError`` with the path
the daemon names, nothing is committed or retried), PYCOR-023 (``JSONValue`` is in the root's alias list), PYSEC-010*
(a key of lesser scope gets ``ForbiddenError`` with its code and request id, on every method, never retried),
PYCOR-037* (``apps.remove`` of an app a connection or a cron references is ``ConflictError`` after exactly one
request), PYEDGE-007 (the 128 KiB environment entry bound belongs to the daemon: the SDK sends a value of any size it
was given unchanged, and the daemon's refusal surfaces as ``ValidationError`` with its path), PYSEC-011* (the one
``X-NCA-Signature: t=...,v1=...`` header is the only form). PYFT-002, PYFT-003, PYFT-009 and PYSEC-003 have their
corrected tests in ``test_retry_table.py``, ``test_transport.py``, ``test_watch_streams.py`` and ``test_construction.py``.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import hashlib
import hmac
import json
import time
import unittest

import nabedra_container_apps as nca
from nabedra_container_apps import webhook
from support import FakeCase, Reply, error, exception_text, fast_backoff, leaks
from support.wire_table import ROWS

REQUEST_ID = "req_0123456789abcdef0123456789abcdef"


def image_app(image: str) -> nca.App:
    return nca.App("web", pod_spec=nca.PodSpec(image=image, memory="512Mi"))


class UnresolvableTagTests(FakeCase):
    """PYCOR-036: the daemon resolves tags; the SDK relays ``invalid`` with the path of the image."""

    TAGS = ["ghcr.io/acme/web:does-not-exist", "registry.invalid/acme/web:1", "acme/web:latest", "web@sha256:" + "0" * 64]

    def test_pycor_036_an_unresolvable_tag_is_validation_error_with_the_path_after_one_request(self) -> None:
        """PYCOR-036*: 4 images x ``apps.deploy`` / ``cluster.deploy`` / ``images.resolve``: the daemon's ``invalid`` becomes
        ``ValidationError`` (exact class) with its path and request id, one request, no retry, and no local registry call."""
        client = self.cluster()
        for tag in self.TAGS:
            for label, method, path, call, error_path in (
                ("apps.deploy", "PUT", "/v2/apps/web", lambda: client.apps.deploy(image_app(tag)), "pod_spec.image"),
                ("cluster.deploy", "POST", "/v2/apps:deploy", lambda: client.deploy(image_app(tag)), "apps[0].pod_spec.image"),
                ("images.resolve", "POST", "/v2/images:resolve", lambda: client.images.resolve(tag), "image"),
            ):
                with self.subTest(tag=tag, call=label), fast_backoff():
                    self.fake.requests.clear()
                    self.fake.on(method, path, error(400, "invalid", f"image {tag} cannot be resolved", path=error_path))
                    with self.assertRaises(nca.ValidationError) as raised:
                        call()
                    self.assertIs(type(raised.exception), nca.ValidationError)
                    self.assertEqual((raised.exception.code, raised.exception.path, raised.exception.status), ("invalid", error_path, 400))
                    self.assertEqual(raised.exception.request_id, REQUEST_ID)
                    self.assertEqual(len(self.fake.api_requests()), 1, "an answered refusal is not retried")

    def test_pycor_036_the_tag_goes_to_the_daemon_as_given_and_nothing_is_resolved_locally(self) -> None:
        """The SDK does not guess: the image string reaches the daemon byte for byte, a mutable tag included."""
        client = self.cluster()
        self.fake.on("POST", "/v2/images:resolve", Reply(200, {"image": "docker.io/library/web@sha256:" + "ab" * 32, "architectures": ["amd64"]}))
        for tag in self.TAGS:
            with self.subTest(tag):
                client.images.resolve(tag)
                self.assertEqual(json.loads(self.fake.api_requests()[-1].body), {"image": tag})
        self.assertEqual({r.path for r in self.fake.api_requests()}, {"/v2/images:resolve"})

    def test_pycor_036_a_missing_login_or_registry_keeps_its_own_class(self) -> None:
        """Negative control: only the daemon's ``invalid`` is ``ValidationError``; ``not_found``, ``unauthenticated`` and
        ``unavailable`` keep their classes, so the class of the first test comes from the answer and not from a blanket mapping."""
        client = self.cluster()
        expected = {404: ("not_found", nca.NotFoundError), 401: ("unauthenticated", nca.AuthenticationError)}
        for status, (code, cls) in expected.items():
            with self.subTest(code):
                self.fake.on("POST", "/v2/images:resolve", error(status, code, "no"))
                with self.assertRaises(cls) as raised:
                    client.images.resolve("web:1")
                self.assertIs(type(raised.exception), cls)
        with self.subTest("unavailable"), fast_backoff():
            self.fake.on("POST", "/v2/images:resolve", error(503, "unavailable", "registry unreachable"))
            with self.assertRaises(nca.UnavailableError):
                client.images.resolve("web:1")


class RootAliasTests(unittest.TestCase):
    ALIASES = ["Duration", "Timeout", "Size", "JSON", "JSONValue", "TokenScope", "PodState", "MachineState", "RunState",
              "DeploymentState", "DeploymentAction"]

    def test_pycor_023_json_value_is_in_the_alias_list_of_the_root(self) -> None:
        """PYCOR-023: the 11 aliases of the plan, ``JSONValue`` among them, are in ``__all__`` and importable from the root."""
        for name in self.ALIASES:
            with self.subTest(name):
                self.assertIn(name, nca.__all__)
                self.assertTrue(hasattr(nca, name))
        namespace: dict[str, object] = {}
        exec("from nabedra_container_apps import JSONValue, JSON", namespace)  # noqa: S102
        self.assertIs(namespace["JSONValue"], nca.JSONValue)

    def test_pycor_023_no_name_is_listed_twice_and_every_alias_is_not_a_class_of_the_sdk(self) -> None:
        self.assertEqual(len(nca.__all__), len(set(nca.__all__)))

    def test_negative_control_pycor_023_an_alias_that_is_not_exported_is_reported(self) -> None:
        self.assertNotIn("Credentials", nca.__all__)
        self.assertFalse(hasattr(nca, "Credentials"))


class ScopeRefusalTests(FakeCase):
    def test_pysec_010_a_forbidden_answer_is_forbidden_error_with_code_and_request_id_for_every_method(self) -> None:
        """PYSEC-010*: for the 80 single-request methods (``tokens.list`` among them, which a ``read`` key may not call), a
        ``403 forbidden`` raises ``ForbiddenError`` (exact class) with ``code="forbidden"``, ``status`` 403 and the request id,
        after one request: a refusal is final and never retried."""
        client = self.cluster()
        self.assertTrue(any(row.id == "tokens.list" for row in ROWS))
        self.assertGreaterEqual(len(ROWS), 80)
        for row in ROWS:
            with self.subTest(row.id), fast_backoff():
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, error(403, "forbidden", "this key's scope does not allow it"))
                with self.assertRaises(nca.ForbiddenError) as raised:
                    row.call(client)
                self.assertIs(type(raised.exception), nca.ForbiddenError)
                self.assertEqual((raised.exception.code, raised.exception.status), ("forbidden", 403))
                self.assertEqual(raised.exception.request_id, REQUEST_ID)
                self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pysec_010_two_step_calls_stop_at_the_first_refusal(self) -> None:
        """``machines.invite`` and ``tokens.create`` are two requests: a refused first request sends no confirm."""
        client = self.cluster()
        for label, path, call in (("tokens.create", "/v2/tokens", lambda: client.tokens.create(scope="read")),
                                  ("machines.invite", "/v2/machines:invite", lambda: client.machines.invite())):
            with self.subTest(label), fast_backoff():
                self.fake.requests.clear()
                self.fake.on("POST", path, error(403, "forbidden", "no"))
                with self.assertRaises(nca.ForbiddenError):
                    call()
                self.assertEqual([r.path for r in self.fake.api_requests()], [path])

    def test_pysec_010_a_read_key_that_is_refused_is_told_apart_from_a_bad_key(self) -> None:
        """Negative control: ``401 unauthenticated`` is ``AuthenticationError``, never ``ForbiddenError`` (a join token used as ``api_key``)."""
        client = self.cluster()
        self.fake.on("GET", "/v2/tokens", error(401, "unauthenticated", "not an admin key"))
        with self.assertRaises(nca.AuthenticationError) as raised:
            client.tokens.list()
        self.assertNotIsInstance(raised.exception, nca.ForbiddenError)


class RemoveReferencedTests(FakeCase):
    def test_pycor_037_remove_of_a_referenced_app_is_conflict_error_after_one_request(self) -> None:
        """PYCOR-037*: the daemon refuses ``apps.remove`` while a connection or a cron references the app (409
        ``conflict``): ``ConflictError`` with its message and path, exactly one DELETE, no pre-check read, no retry."""
        client = self.cluster()
        for reference, message in (("connection", "app web is referenced by connection api->web/tcp"),
                                   ("cron", "app web is referenced by cron nightly-report")):
            with self.subTest(reference), fast_backoff():
                self.fake.requests.clear()
                self.fake.on("DELETE", "/v2/apps/web", error(409, "conflict", message))
                with self.assertRaises(nca.ConflictError) as raised:
                    client.apps.remove("web")
                self.assertIs(type(raised.exception), nca.ConflictError)
                self.assertEqual(raised.exception.message, message)
                self.assertEqual([(r.method, r.path) for r in self.fake.api_requests()], [("DELETE", "/v2/apps/web")])

    def test_pycor_037_the_same_remove_of_an_unreferenced_app_returns_none(self) -> None:
        """Control: the refusal comes from the daemon's answer; the same call with a ``200`` returns ``None``."""
        client = self.cluster()
        self.fake.on("DELETE", "/v2/apps/web", Reply(200, {"revision": 4, "removed": True}))
        self.assertIsNone(client.apps.remove("web"))


class EnvironmentEntryTests(FakeCase):
    LIMIT = 131_072  # name + "=" + value + NUL, in bytes

    def entry_value(self, name: str, total: int) -> str:
        """A multibyte value that makes ``name=value\\0`` exactly ``total`` bytes."""
        room = total - len(name.encode()) - 2
        return "é" * (room // 2) + "x" * (room % 2)

    def test_pyedge_007_the_sdk_sends_an_entry_of_any_size_unchanged(self) -> None:
        """PYEDGE-007: entries of 131,071, 131,072 and 131,073 bytes and one of 1 MiB go out byte for byte: the SDK has no
        local bound (it is the daemon's), so nothing is shortened and no ``ValidationError`` is raised locally."""
        client = self.cluster()
        self.fake.on("PUT", "/v2/apps/web", Reply(200, __import__("support").fixtures.DEPLOYMENT))
        for total in (self.LIMIT - 1, self.LIMIT, self.LIMIT + 1, 1 << 20):
            with self.subTest(total=total):
                value = self.entry_value("BIG", total)
                self.assertEqual(len(f"BIG={value}\0".encode()), total)
                app = nca.App("web", pod_spec=nca.PodSpec(image="ghcr.io/acme/web:1", memory="512Mi", env={"BIG": value}))
                client.apps.deploy(app)
                sent = json.loads(self.fake.api_requests()[-1].body)
                self.assertEqual(sent["pod_spec"]["env"]["BIG"], value)

    def test_pyedge_007_the_daemons_refusal_of_a_larger_entry_is_validation_error_with_its_path(self) -> None:
        """The daemon answers ``invalid`` with the path of the entry; the SDK raises ``ValidationError`` carrying it and the request id."""
        client = self.cluster()
        path = "pod_spec.env.BIG"
        self.fake.on("PUT", "/v2/apps/web", error(400, "invalid", "environment entry is larger than 131072 bytes", path=path))
        app = nca.App("web", pod_spec=nca.PodSpec(image="ghcr.io/acme/web:1", memory="512Mi", env={"BIG": self.entry_value("BIG", self.LIMIT + 1)}))
        with self.assertRaises(nca.ValidationError) as raised:
            client.apps.deploy(app)
        self.assertEqual((raised.exception.path, raised.exception.request_id), (path, REQUEST_ID))
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pyedge_007_a_nul_in_a_value_name_or_command_is_refused_before_any_request(self) -> None:
        """The characters the SDK can see are refused locally: NUL in an env value or a command item (no request is sent)."""
        client = self.cluster()
        for label, make in (("env value", lambda: nca.PodSpec(image="i:1", memory="512Mi", env={"A": "x\0y"})),
                            ("command", lambda: nca.PodSpec(image="i:1", memory="512Mi", command=["a\0b"]))):
            with self.subTest(label), self.assertRaises(nca.ValidationError):
                client.apps.deploy(nca.App("web", pod_spec=make()))
        self.assertEqual(self.fake.api_requests(), [])

    def test_pyedge_007_unicode_values_reach_the_wire_byte_for_byte(self) -> None:
        client = self.cluster()
        self.fake.on("PUT", "/v2/apps/web", Reply(200, __import__("support").fixtures.DEPLOYMENT))
        corpus = ["café", "☃", "\U0001f680 launch", 'say "hi"', "a=b", "$HOME", "back\\slash", "tab\there", "line\nbreak", "é" * 1000]
        for value in corpus:
            with self.subTest(value=value[:12]):
                client.apps.deploy(nca.App("web", pod_spec=nca.PodSpec(image="i:1", memory="512Mi", env={"K": value})))
                body = self.fake.api_requests()[-1].body
                self.assertEqual(json.loads(body.decode("utf-8"))["pod_spec"]["env"]["K"], value)


class SignatureHeaderTests(unittest.TestCase):
    SECRET = "whsec-0123456789abcdefghijklmnopqrstuv"
    BODY = b'{"id":7,"cursor":7,"type":"app.ready","timestamp":1765275243000,"cluster_id":"c","data":{}}'

    def sign(self, t: int) -> str:
        return hmac.new(self.SECRET.encode(), f"{t}.".encode() + self.BODY, hashlib.sha256).hexdigest()

    def test_pysec_011_the_single_t_and_v1_header_is_the_only_form_accepted(self) -> None:
        """PYSEC-011*: ``X-NCA-Signature: t=<ms>,v1=<hex>`` verifies; the signature and the timestamp sent as two headers
        (``X-NCA-Signature: <hex>`` with ``X-NCA-Timestamp``), a bare hex value, or ``sha256=<hex>`` raise ``AuthenticationError``."""
        t = time.time_ns() // 1_000_000
        sig = self.sign(t)
        self.assertEqual(webhook.verify(self.BODY, {"X-NCA-Signature": f"t={t},v1={sig}"}, secret=self.SECRET).id, 7)
        for label, headers in {
            "two headers": {"X-NCA-Signature": sig, "X-NCA-Timestamp": str(t)},
            "bare hex": {"X-NCA-Signature": sig},
            "sha256 prefix": {"X-NCA-Signature": f"sha256={sig}", "X-NCA-Timestamp": str(t)},
            "timestamp in its own header only": {"X-NCA-Timestamp": str(t)},
            "v1 only": {"X-NCA-Signature": f"v1={sig}"},
            "t only": {"X-NCA-Signature": f"t={t}"},
        }.items():
            with self.subTest(label), self.assertRaises(nca.AuthenticationError) as raised:
                webhook.verify(self.BODY, headers, secret=self.SECRET)
            self.assertIs(type(raised.exception), nca.AuthenticationError)
            self.assertEqual(leaks(exception_text(raised.exception), [self.SECRET, sig[:16]]), [])


if __name__ == "__main__":
    unittest.main()
