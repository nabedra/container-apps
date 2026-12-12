"""Masking through the one path: everything an error quotes from the wire is masked, whichever way it got there.

Records covered (launch blockers marked *): PYCMP-003* and PYSEC-001* (a secret value, a registry password, an issued
token value and bootstrap script, and the API key stay out of every error), PYSEC-004* (keys and token values never leak
into text); plan acceptance SDK-16.

``test_error_masking.py`` plays a careless daemon that quotes the secret in the four fields of the error envelope. This
module covers the other doors a wire value can come through into an exception: the ``X-Request-Id`` header of an answer
without an envelope or with an envelope that has no id, the ``Location`` header of a redirect, a body that is not JSON
(2xx or not, whole or truncated), a line of a stream, the verdict of a wait (a failed drain, a failed deployment) and the
error a watch ends with. Each exception is read through ``str()``, ``repr()``, ``args``, its attributes, a pickle, a
copy, a rendered traceback and its whole ``__cause__`` / ``__context__`` chain (``channels`` of the module above).

What the SDK can mask is what it holds: the API key everywhere, and a secret, a password, a token value or a bootstrap
script in the very call that carries it (``redact``). A wait or a stream that does not carry a secret has only the key
to hide, so those tests use the key. An ordinary request id is kept (the control of each test).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import unittest
from typing import Any, Callable
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import events as events_module
from support import FakeCase, FakeDaemon, Reply, Stream, fast_backoff, fixtures as fx, leaks, virtual_time
from test_error_masking import PASSWORD, SECRET, channels

ORDINARY_ID = "req_abc123"
CALLS: dict[str, tuple[Callable[[Any], Any], str, str, str, type[nca.ContainerAppsError]]] = {
    # name: (call, method, path, the secret it sends, the class a non-JSON 2xx answer ends as)
    "secrets.set": (lambda c: c.secrets.set("db-password", SECRET), "PUT", "/v2/secrets/db-password", SECRET, nca.TransportError),
    "secrets.rotate": (lambda c: c.secrets.rotate("db-password", SECRET), "POST", "/v2/secrets/db-password:rotate", SECRET,
                       nca.UnknownOutcomeError),
    "registries.set": (lambda c: c.registries.set("ghcr.io", username="bot", password=PASSWORD), "PUT", "/v2/registries/ghcr.io",
                       PASSWORD, nca.TransportError),
}


def carriers(payload: str, request_id: str) -> dict[str, tuple[Reply, bool]]:
    """Answers that quote ``payload`` through one door each (and ``request_id`` through the header where it is not the door).

    The flag says whether the error is expected to carry ``request_id`` (the ordinary header value) in ``.request_id``.
    """
    bare = {"error": {"code": "invalid", "message": "rejected"}}
    return {
        "X-Request-Id of a non-JSON 200": (Reply(200, raw_body=b"<html>proxy</html>", daemon_headers=False,
                                                 headers={"X-Request-Id": payload}), True),
        "X-Request-Id of a redirect": (Reply(302, daemon_headers=False,
                                             headers={"Location": "https://elsewhere.invalid/", "X-Request-Id": payload}), True),
        "Location of a redirect": (Reply(302, daemon_headers=False,
                                         headers={"Location": f"https://elsewhere.invalid/?s={payload}", "X-Request-Id": request_id}), False),
        "non-JSON 200 body": (Reply(200, raw_body=f"<html>{payload}</html>".encode(), daemon_headers=False,
                                    headers={"X-Request-Id": request_id}), False),
        "truncated JSON 200 body": (Reply(200, raw_body=('{"value": "%s' % payload).encode(), daemon_headers=False,
                                          headers={"X-Request-Id": request_id}), False),
        "non-JSON 502 body": (Reply(502, raw_body=f"bad gateway {payload}".encode(), daemon_headers=False,
                                    headers={"X-Request-Id": request_id}), False),
        "non-JSON 400 body": (Reply(400, raw_body=f"<p>{payload}</p>".encode(), daemon_headers=False,
                                    headers={"X-Request-Id": request_id}), False),
        "X-Request-Id of an error whose envelope has no id": (Reply(400, bare, daemon_headers=False,
                                                                    headers={"X-Request-Id": payload}), True),
        "X-Request-Id of a 503 retried to the end": (Reply(503, {"error": {"code": "unavailable", "message": "no leader"}},
                                                           daemon_headers=False, headers={"X-Request-Id": payload}), True),
        "every door at once": (Reply(400, {"error": {"code": f"x_{payload}", "message": f"rejected {payload}", "path": f"v[{payload}]",
                                                     "request_id": f"req_{payload}"}},
                                     daemon_headers=False, headers={"X-Request-Id": payload, "Location": f"https://x.invalid/{payload}"}), True),
    }


class SecretCarryingCallTests(FakeCase):
    """PYCMP-003*, PYSEC-001*, PYSEC-004*: the secret, the password and the key through every door of the calls that send one."""

    def run_call(self, call: Callable[[Any], Any], method: str, path: str, reply: Reply) -> BaseException:
        self.fake.on(method, path, reply)  # the client signs with this fake's key: it is the key the doors quote
        client = self.cluster()
        with fast_backoff(), self.assertRaises(nca.ContainerAppsError) as raised:
            call(client)
        return raised.exception

    def test_pycmp_003_no_door_lets_a_secret_a_password_or_the_key_into_an_error(self) -> None:
        """3 calls x 3 values (the call's own secret, the API key, the secret part of the key) x 10 doors: 0 occurrences in
        90 exceptions and their chains."""
        cases = 0
        key = self.fake.api_key
        for name, (call, method, path, secret, _) in CALLS.items():
            for value_name, value in (("its secret", secret), ("the key", key.text), ("the secret part of the key", key.secret_part)):
                for door, (reply, _) in carriers(value, ORDINARY_ID).items():
                    with self.subTest(call=name, value=value_name, door=door):
                        caught = self.run_call(call, method, path, reply)
                        self.assertEqual(leaks(channels(caught), [secret, key.text, key.secret_part, key.meta_part]), [])
                        cases += 1
        self.assertEqual(cases, 90)

    def test_pycmp_003_the_header_that_carried_the_secret_is_masked_not_dropped(self) -> None:
        """Control: for every door that is a request id, the error still has one, with ``***`` where the secret was; so the
        scan above read a text that held the secret before it was masked."""
        for name, (call, method, path, secret, _) in CALLS.items():
            for door, (reply, shows_id) in carriers(secret, ORDINARY_ID).items():
                if not shows_id:
                    continue
                with self.subTest(call=name, door=door):
                    caught = self.run_call(call, method, path, reply)
                    self.assertIn("***", str(caught.request_id), f"{door}: request_id={caught.request_id!r}")
                    self.assertNotIn(secret, str(caught.request_id))

    def test_pycmp_003_an_ordinary_request_id_is_kept_through_every_door(self) -> None:
        """Control: with an ordinary value in the doors, the id of the answer reaches the error unchanged."""
        for name, (call, method, path, secret, _) in CALLS.items():
            for door, (reply, shows_id) in carriers(ORDINARY_ID, ORDINARY_ID).items():
                if door == "every door at once":
                    continue
                with self.subTest(call=name, door=door):
                    caught = self.run_call(call, method, path, reply)
                    self.assertEqual(caught.request_id, ORDINARY_ID, door)
                    self.assertNotIn("***", str(caught))

    def test_pycmp_003_the_class_is_the_one_the_rules_give_whatever_the_doors_quote(self) -> None:
        """Masking changes text, not classes: a non-JSON 2xx is ``TransportError`` (``UnknownOutcomeError`` for the
        non-repeatable rotate), a redirect ``TransportError``, a 503 after the retries ``UnavailableError``."""
        for name, (call, method, path, secret, non_json) in CALLS.items():
            for door, cls in (("non-JSON 200 body", non_json), ("X-Request-Id of a non-JSON 200", non_json),
                              ("Location of a redirect", nca.TransportError), ("X-Request-Id of a redirect", nca.TransportError),
                              ("X-Request-Id of a 503 retried to the end", nca.UnavailableError)):
                with self.subTest(call=name, door=door):
                    reply, _ = carriers(secret, ORDINARY_ID)[door]
                    self.assertIs(type(self.run_call(call, method, path, reply)), cls)


class IssuedTokenDoorsTests(FakeCase):
    """PYCMP-003*, PYSEC-004*: the value and the script of a token whose confirm step failed through the doors of the answer."""

    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()
        self.original = self.fake.fallback

    def failing_confirm(self, make: Callable[[dict[str, Any]], Reply]) -> None:
        def handle(request: Any) -> Any:
            if request.path.endswith(":confirm"):
                return make(next(iter(self.daemon.tokens.values())))
            return self.original(request)

        self.fake.fallback = handle

    def doors(self) -> dict[str, Callable[[dict[str, Any]], Reply]]:
        def line(token: dict[str, Any]) -> str:
            return next(l for l in token["bootstrap"].splitlines() if token["value"] in l)

        def hdr(text: Callable[[dict[str, Any]], str], status: int = 200, **extra: Any) -> Callable[[dict[str, Any]], Reply]:
            return lambda token: Reply(status, raw_body=b"<html>proxy</html>", daemon_headers=False,
                                       headers={"X-Request-Id": text(token), **extra})

        return {
            "X-Request-Id: the value": hdr(lambda t: t["value"]),
            "X-Request-Id: the script line with the value": hdr(lambda t: line(t)),
            "X-Request-Id of a redirect: the value": lambda t: Reply(302, daemon_headers=False,
                                                                     headers={"Location": "https://x.invalid/", "X-Request-Id": t["value"]}),
            "Location of a redirect: the script line": lambda t: Reply(302, daemon_headers=False,
                                                                       headers={"Location": "https://x.invalid/?" + line(t).replace(" ", "%20"),
                                                                                "X-Request-Id": "req_ok"}),
            "non-JSON 200 body: the whole script": lambda t: Reply(200, raw_body=t["bootstrap"].encode(), daemon_headers=False),
            "non-JSON 502 body: the whole script": lambda t: Reply(502, raw_body=t["bootstrap"].encode(), daemon_headers=False),
            "truncated JSON 200 body: the value": lambda t: Reply(200, raw_body=('{"v": "%s' % t["value"]).encode(), daemon_headers=False),
            "503 retried to the end: X-Request-Id the value": lambda t: Reply(
                503, {"error": {"code": "unavailable", "message": "no leader"}}, daemon_headers=False, headers={"X-Request-Id": t["value"]}),
        }

    def test_pycmp_003_no_door_lets_the_value_or_the_script_of_a_token_into_an_error(self) -> None:
        """8 doors x 2 ways to issue (machines.invite, tokens.create): 0 occurrences in 16 exceptions and their chains."""
        issues: dict[str, Callable[[], Any]] = {
            "machines.invite": lambda: self.client.machines.invite(),
            "tokens.create": lambda: self.client.tokens.create(scope="join-as-worker"),
        }
        cases = 0
        for door, make in self.doors().items():
            for issue_name, issue in issues.items():
                with self.subTest(door=door, issue=issue_name), fast_backoff():
                    self.daemon.tokens.clear()
                    self.failing_confirm(make)
                    with self.assertRaises(nca.ContainerAppsError) as raised:
                        issue()
                    token = next(iter(self.daemon.tokens.values()))
                    text = channels(raised.exception)
                    self.assertEqual(leaks(text, [token["value"], token["bootstrap"], token["value"][5:]]), [])
                    self.assertEqual(leaks(text, [self.fake.api_key.text, self.fake.api_key.secret_part]), [])
                    cases += 1
        self.assertEqual(cases, 16)

    def test_negative_control_pycmp_003_the_doors_do_carry_the_value_to_the_wire_before_the_masking(self) -> None:
        """The scan is not blind: the replies above really contain the value (it is the SDK that removes it)."""
        self.daemon.tokens.clear()
        self.failing_confirm(lambda token: Reply(200, raw_body=b"x", daemon_headers=False))
        with self.assertRaises(nca.ContainerAppsError):
            self.client.machines.invite()
        token = next(iter(self.daemon.tokens.values()))
        for door, make in self.doors().items():
            reply = make(token)
            wire = (reply.payload() + repr(reply.headers).encode()).decode("utf-8", "replace")
            self.assertTrue(token["value"] in wire, door)


class StreamDoorsTests(FakeCase):
    """PYCMP-003*, PYSEC-001*: the API key through the doors of a stream and of a watch that gave up."""

    def read_watch(self, fake: Any, *, cursor: int = 0) -> BaseException:
        client = self.cluster(fake)
        with self.assertRaises(nca.ContainerAppsError) as raised:
            for _ in client.watch(cursor=cursor):
                pass
        return raised.exception

    def test_pycmp_003_a_line_that_is_not_json_does_not_quote_the_key(self) -> None:
        key = self.fake.api_key
        for line in (f"not json {key.text}", '{"id": 1, "x": "' + key.text, key.secret_part, f"[{key.text}"):
            with self.subTest(line[:20]):
                self.fake.on("GET", "/v2/events", Stream([line], end="close", headers={"X-NCA-Event-Cursor": "0"}))
                self.fake.on("GET", "/v2/apps/web/logs", Stream([line], end="close"))
                with self.assertRaises(nca.ContainerAppsError) as from_logs:
                    list(self.cluster().apps.logs("web"))
                caught = self.read_watch(self.fake)
                for found in (caught, from_logs.exception):
                    self.assertEqual(leaks(channels(found), key.leak_markers), [])

    def test_pycmp_003_the_request_id_header_of_a_stream_that_quotes_the_key_is_masked_in_its_error_lines(self) -> None:
        """The stream's ``X-Request-Id`` is what its ``{"error": ...}`` lines carry when they bring no id of their own."""
        key = self.fake.api_key
        for text in (key.text, key.secret_part):
            with self.subTest(text[:12]):
                line = {"error": {"code": "internal", "message": "boom"}}
                self.fake.on("GET", "/v2/events", Stream([line], end="close", headers={"X-NCA-Event-Cursor": "0", "X-Request-Id": text}))
                self.fake.on("GET", "/v2/apps/web/logs", Stream([line], end="close", headers={"X-Request-Id": text}))
                with self.assertRaises(nca.ContainerAppsError) as from_logs:
                    list(self.cluster().apps.logs("web"))
                from_watch = self.read_watch(self.fake)
                for found in (from_watch, from_logs.exception):
                    self.assertEqual(leaks(channels(found), key.leak_markers), [])
                    self.assertIn("***", str(found.request_id), repr(found.request_id))

    def test_pycmp_003_an_ordinary_stream_request_id_is_kept_on_its_error_lines(self) -> None:
        """Control of the test above (the stream adds its own id to the header: the ordinary one is still there, unmasked)."""
        self.fake.on("GET", "/v2/apps/web/logs", Stream([{"error": {"code": "internal", "message": "boom"}}], end="close",
                                                        headers={"X-Request-Id": ORDINARY_ID}))
        with self.assertRaises(nca.ContainerAppsError) as raised:
            list(self.cluster().apps.logs("web"))
        self.assertIn(ORDINARY_ID, raised.exception.request_id)
        self.assertNotIn("***", raised.exception.request_id)

    def test_pycmp_003_a_watch_that_gives_up_after_503s_that_quote_the_key_does_not_repeat_it(self) -> None:
        """The error of the last attempt is carried into the error that ends the watch (its message, code and request id)."""
        key = self.fake.api_key
        body = {"error": {"code": "unavailable", "message": f"no leader for {key.text}", "request_id": f"req_{key.secret_part}"}}
        self.fake.on("GET", "/v2/events",
                     Stream([{"id": 1, "cursor": 1, "type": "x.y", "timestamp": 1, "cluster_id": "c", "app_id": None,
                              "machine_id": None, "data": {}}], end="cut", headers={"X-NCA-Event-Cursor": "0"}),
                     Reply(503, body, daemon_headers=False, headers={"X-Request-Id": key.text}))
        with mock.patch.object(events_module, "_RECONNECT_FIRST", 0.001), mock.patch.object(events_module, "_RECONNECT_MAX", 0.003):
            caught = self.read_watch(self.fake)
        self.assertIs(type(caught), nca.UnavailableError)
        self.assertEqual(leaks(channels(caught), key.leak_markers), [])
        self.assertIn("***", caught.message)

    def test_pycmp_003_a_redirect_on_a_reconnect_does_not_quote_the_key(self) -> None:
        key = self.fake.api_key
        event = {"id": 1, "cursor": 1, "type": "x.y", "timestamp": 1, "cluster_id": "c", "app_id": None, "machine_id": None, "data": {}}
        self.fake.on("GET", "/v2/events", Stream([event], end="cut", headers={"X-NCA-Event-Cursor": "0"}),
                     Reply(307, daemon_headers=False, headers={"Location": f"https://x.invalid/{key.text}", "X-Request-Id": key.text}))
        caught = self.read_watch(self.fake)
        self.assertIs(type(caught), nca.TransportError)
        self.assertEqual(leaks(channels(caught), key.leak_markers), [])
        self.assertIn("***", str(caught.request_id))


class VerdictDoorsTests(FakeCase):
    """PYCMP-003*, PYSEC-001*: a drain's or a deployment's verdict quotes a wire message; the key in it is masked."""

    MID = "00000000000000a1"

    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()
        self.key = self.fake.api_key

    def quoted(self) -> str:
        return f"pod pg-0: bad bearer {self.key.text} (secret part {self.key.secret_part}, meta {self.key.meta_part})"

    def drain_doc(self, state: str, message: str | None = None, reason: str | None = None) -> dict[str, Any]:
        return {"machine_id": self.MID, "state": state, "deadline": 1765275843000, "message": message, "reason": reason}

    def drain(self, *polls: Any, start: Any = None, timeout: Any = "20s") -> BaseException:
        self.fake.on("POST", f"/v2/machines/{self.MID}:drain", start or Reply(202, self.drain_doc("running")))
        self.fake.on("GET", f"/v2/machines/{self.MID}/drain", *polls)
        with fast_backoff(), virtual_time(), self.assertRaises(nca.ContainerAppsError) as raised:
            self.client.machines.drain(self.MID, timeout=timeout)
        return raised.exception

    def test_pycmp_003_a_failed_drain_reported_by_a_poll_masks_the_key_in_its_message_whatever_the_reason(self) -> None:
        for reason, cls in (("timeout", nca.TimeoutError), ("unsafe", nca.ConflictError), ("cancelled", nca.ConflictError), (None, nca.ConflictError)):
            with self.subTest(reason=reason):
                caught = self.drain(self.drain_doc("running"), self.drain_doc("failed", self.quoted(), reason))
                self.assertIs(type(caught), cls)
                self.assertEqual(leaks(channels(caught), self.key.leak_markers), [])
                self.assertIn("***", caught.message)
                self.assertIn(self.MID, caught.message, "the message is kept around the mask")

    def test_pycmp_003_a_drain_that_never_ends_masks_the_state_it_quotes_in_the_timeout_message(self) -> None:
        """The ``TimeoutError`` of the SDK's own deadline names the last state the daemon sent, which is a wire value."""
        caught = self.drain(self.drain_doc(f"running-{self.key.text}"))
        self.assertIs(type(caught), nca.TimeoutError)
        self.assertEqual(leaks(channels(caught), self.key.leak_markers), [])
        self.assertIn("***", caught.message)

    def test_pycmp_003_an_ordinary_drain_message_is_kept(self) -> None:
        """Control: no ``***`` appears where nothing was masked."""
        caught = self.drain(self.drain_doc("failed", "pod pg-0 holds a local persistent volume", "unsafe"))
        self.assertIs(type(caught), nca.ConflictError)
        self.assertIn("pod pg-0 holds a local persistent volume", caught.message)
        self.assertNotIn("***", caught.message)

    def deployment(self, state: str, message: str | None, app_message: str | None = None) -> BaseException:
        status = dict(fx.DEPLOYMENT_STATUS, deployment_id="d-1042", state=state, message=message,
                      apps=[dict(fx.APP_STATUS, message=app_message)])
        self.fake.on("PUT", "/v2/apps/web", Reply(200, dict(fx.DEPLOYMENT, id="d-1042")))
        self.fake.on("GET", "/v2/deployments/d-1042", Reply(200, status))
        deployment = self.client.apps.deploy(nca.App("web", pod_spec=nca.PodSpec(image="nginx:1")))
        with fast_backoff(), virtual_time(), self.assertRaises(nca.ContainerAppsError) as raised:
            deployment.wait_ready(timeout="10s")
        return raised.exception

    def test_pycmp_003_a_deployment_verdict_masks_the_key_in_the_message_of_the_deployment_and_of_its_apps(self) -> None:
        for state, cls in (("failed", nca.DeploymentFailedError), ("superseded", nca.SupersededError),
                           ("stopped", nca.DeploymentStoppedError)):
            for where, message, app_message in (("deployment message", self.quoted(), None), ("app message", None, self.quoted()),
                                                ("both", self.quoted(), self.quoted())):
                with self.subTest(state=state, where=where):
                    caught = self.deployment(state, message, app_message)
                    self.assertIs(type(caught), cls)
                    self.assertEqual(leaks(channels(caught), self.key.leak_markers), [])

    def test_pycmp_003_a_deployment_that_never_gets_ready_masks_the_key_in_its_timeout_error(self) -> None:
        caught = self.deployment("rolling_out", self.quoted(), self.quoted())
        self.assertIs(type(caught), nca.TimeoutError)
        self.assertEqual(leaks(channels(caught), self.key.leak_markers), [])

    def test_pycmp_003_an_ordinary_deployment_message_is_kept(self) -> None:
        """Control: the message of a failed deployment reaches the error where it holds nothing secret."""
        caught = self.deployment("failed", "crash loop", None)
        self.assertIs(type(caught), nca.DeploymentFailedError)
        self.assertIn("crash loop", caught.message)
        self.assertNotIn("***", caught.message)


if __name__ == "__main__":
    unittest.main()
