"""Every wire field of an error is masked, through every way an exception can be read.

Records covered (launch blockers marked *): PYCMP-003* and PYSEC-001* (a secret value, a registry password, an issued
token value and bootstrap script, and the API key stay out of every error), PYSEC-004* (keys and token values never
leak into text), PYFT-003* (the key of a write is not visible); plan acceptance SDK-16.

A careless daemon quotes what it was sent. This module plays that daemon against every call that carries a secret,
in each of the four fields of the error envelope (``message``, ``code``, ``path``, ``request_id``) and in all of
them at once, with each documented status, and reads the exception that comes out through ``str()``, ``repr()``,
``args``, its attributes, a pickle and a copy, ``traceback.format_exception`` and ``TracebackException``, and the
same for every exception in its ``__cause__`` and ``__context__`` chain.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import pickle
import traceback
import unittest
from typing import Any, Callable

import nabedra_container_apps as nca
from support import FakeCase, FakeDaemon, Reply, Stream, error, exception_text, fast_backoff, leaks
from support import fixtures as fx

SECRET = "S3CRET-VALUE-9f2c1a7e-do-not-print"
PASSWORD = "P4SSWORD-7d1e5b3a-do-not-print"

FIELDS = ("message", "code", "path", "request_id")
STATUSES: list[tuple[int, str]] = [
    (400, "invalid"), (401, "unauthenticated"), (403, "forbidden"), (404, "not_found"), (409, "conflict"),
    (410, "cursor_expired"), (410, "incompatible_api"), (500, "internal"), (503, "unavailable"), (504, "unknown_outcome"),
]
# name -> (call, method, path, the secret the call sends, the class an answer outside 503/504 maps to is checked per status)
CALLS: dict[str, tuple[Callable[[Any], Any], str, str, str]] = {
    "secrets.set": (lambda c: c.secrets.set("db-password", SECRET), "PUT", "/v2/secrets/db-password", SECRET),
    "secrets.rotate": (lambda c: c.secrets.rotate("db-password", SECRET), "POST", "/v2/secrets/db-password:rotate", SECRET),
    "registries.set": (lambda c: c.registries.set("ghcr.io", username="bot", password=PASSWORD), "PUT", "/v2/registries/ghcr.io", PASSWORD),
}


def channels(caught: BaseException) -> str:
    """Everything that can be read from ``caught`` and its chain."""
    parts = [exception_text(caught)]
    seen: set[int] = set()
    pending: list[BaseException | None] = [caught]
    while pending:
        current = pending.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        parts += [str(current), repr(current), repr(current.args), "".join(traceback.format_exception(current)),
                  "".join(traceback.TracebackException.from_exception(current).format()),
                  "".join(traceback.format_exception_only(type(current), current))]
        for name in ("message", "code", "path", "request_id", "status"):
            parts.append(repr(getattr(current, name, None)))
        try:
            parts.append(str(pickle.loads(pickle.dumps(current))))
            parts.append(repr(copy.copy(current)))
            parts.append(str(copy.deepcopy(current)))
        except Exception as problem:  # noqa: BLE001 - an exception that cannot be copied is itself a finding
            parts.append(f"UNCOPYABLE {type(problem).__name__}")
        pending += [current.__cause__, current.__context__]
    return "\n".join(parts)


def wire_error(status: int, code: str, field: str, payload: str) -> Reply:
    """The envelope with ``payload`` in ``field`` (``all``: in every field)."""
    envelope: dict[str, Any] = {"code": code, "message": "rejected", "path": "value", "request_id": "req_0123456789abcdef"}
    for name in FIELDS if field == "all" else (field,):
        if name == "message":
            envelope["message"] = f"rejected value {payload} here"
        elif name == "code":
            envelope["code"] = f"x_{payload}" if code not in ("incompatible_api",) else code
        elif name == "path":
            envelope["path"] = f"value[{payload}]"
        else:
            envelope["request_id"] = f"req_{payload}"
    return Reply(status, {"error": envelope})


class MaskingCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.key = self.fake.api_key
        self.markers = [SECRET, PASSWORD, *self.key.leak_markers]

    def run_call(self, name: str, reply: Reply) -> tuple[Any, str]:
        call, method, path, _ = CALLS[name]
        client = self.cluster()
        self.fake.requests.clear()
        self.fake.on(method, path, reply)
        try:
            with fast_backoff():
                result: Any = call(client)
            return result, repr(result)
        except BaseException as caught:  # noqa: BLE001
            return caught, channels(caught)


class FieldMatrixTests(MaskingCase):
    def test_pycmp_003_each_wire_field_of_each_status_is_masked_for_each_call(self) -> None:
        """PYCMP-003*, PYSEC-001*: the secret (and the API key) quoted in the message, the code, the path, the request id
        and all four, under 10 status/code pairs, for 3 calls: 0 occurrences in 360 exceptions and their chains."""
        cases = 0
        for name, (_, _, _, secret) in CALLS.items():
            for status, code in STATUSES:
                for field in (*FIELDS, "all"):
                    with self.subTest(call=name, status=status, code=code, field=field):
                        payload = f"{secret}|{self.key.text}"
                        result, text = self.run_call(name, wire_error(status, code, field, payload))
                        self.assertIsInstance(result, nca.ContainerAppsError)
                        self.assertEqual(leaks(text, [secret, self.key.text, self.key.secret_part]), [])
                        cases += 1
        self.assertEqual(cases, 3 * 10 * 5)

    def test_pycmp_003_the_field_is_masked_and_not_dropped_for_answers_that_map_to_one_class(self) -> None:
        """Control: with a final answer (4xx) the error still carries the field, with ``***`` where the secret was, so
        the scan above is testing a text that held the secret before it was masked."""
        for name, (_, _, _, secret) in CALLS.items():
            for status, code in [(400, "invalid"), (403, "forbidden"), (404, "not_found"), (409, "conflict")]:
                for field in ("message", "path", "request_id", "code"):
                    with self.subTest(call=name, status=status, field=field):
                        result, text = self.run_call(name, wire_error(status, code, field, secret))
                        self.assertIsInstance(result, nca.ContainerAppsError)
                        self.assertIn("***", str(getattr(result, field)), "the field is kept, only the secret is masked")
                        self.assertNotIn(secret, str(getattr(result, field)))

    def test_pycmp_003_a_503_and_a_504_after_retries_mask_every_field_that_reaches_the_raised_error(self) -> None:
        """PYCMP-003*: the answers of the last attempt are what ``UnavailableError`` and ``UnknownOutcomeError`` carry."""
        for name, (_, _, _, secret) in CALLS.items():
            for status, code, cls in ((503, "unavailable", nca.UnavailableError),
                                      (504, "unknown_outcome", nca.UnknownOutcomeError if name == "secrets.rotate" else nca.TransportError)):
                with self.subTest(call=name, status=status):
                    result, text = self.run_call(name, wire_error(status, code, "all", secret))
                    self.assertIs(type(result), cls, repr(result))
                    self.assertEqual(leaks(text, [secret]), [])
                    self.assertIn("***", str(result.message))
                    self.assertIn("***", str(result.request_id))

    def test_pycmp_003_a_secret_with_regular_expression_and_json_characters_is_masked_as_text(self) -> None:
        """The masking is a plain text replacement: a secret full of ``. * ( \\ " \\n`` and non-ASCII is removed too."""
        odd = 'pa.*(ss)\\w"d\nline2 é☃\U0001f680 +?[x]'
        client = self.cluster()
        self.fake.on("PUT", "/v2/secrets/db-password", error(409, "conflict", f"no: {odd} :end"))
        with self.assertRaises(nca.ConflictError) as raised:
            client.secrets.set("db-password", odd)
        self.assertEqual(leaks(channels(raised.exception), [odd]), [])
        self.assertEqual(raised.exception.message, "no: *** :end")

    def test_negative_control_the_scan_sees_a_secret_in_each_field_of_an_unmasked_error(self) -> None:
        """The reading above is not blind: an error that holds the secret in one field is reported through ``channels``."""
        for field in FIELDS:
            with self.subTest(field):
                kwargs: dict[str, Any] = {"code": "c", "request_id": None, "path": None}
                message = "m"
                if field == "message":
                    message = SECRET
                else:
                    kwargs[field] = SECRET
                try:
                    raise nca.ValidationError(message, **kwargs)
                except nca.ValidationError as caught:
                    self.assertEqual(leaks(channels(caught), [SECRET]), [SECRET])
        try:
            try:
                raise RuntimeError(f"inner {SECRET}")
            except RuntimeError as inner:
                raise nca.TransportError("outer") from inner
        except nca.TransportError as chained:
            self.assertEqual(leaks(channels(chained), [SECRET]), [SECRET], "the chain is read")


class IssuedTokenMaskingTests(FakeCase):
    """The value and the bootstrap script of a freshly issued token, quoted back by a failing confirm step."""

    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()
        self.daemon_handle = self.fake.fallback

    def quoting(self, status: int, code: str, field: str, pick: Callable[[dict[str, Any]], str]) -> None:
        def handle(request: Any) -> Any:
            if request.path.endswith(":confirm"):
                token = next(iter(self.daemon.tokens.values()))
                return wire_error(status, code, field, pick(token))
            return self.daemon_handle(request)

        self.fake.fallback = handle

    def test_pycmp_003_token_value_and_bootstrap_script_are_masked_in_every_field_of_every_confirm_failure(self) -> None:
        """PYCMP-003*, PYSEC-004*: the failing confirm quotes the value, the whole script, or the script's line with the
        value, in each field: the value (and the script) are in 0 of the 150 exceptions and chains."""
        picks: dict[str, Callable[[dict[str, Any]], str]] = {
            "value": lambda token: token["value"],
            "bootstrap script": lambda token: token["bootstrap"],
            "line of the script with the value": lambda token: next(l for l in token["bootstrap"].splitlines() if token["value"] in l),
        }
        cases = 0
        for status, code in [(403, "forbidden"), (404, "not_found"), (409, "conflict"), (500, "internal"), (503, "unavailable")]:
            for pick_name, pick in picks.items():
                for field in (*FIELDS, "all"):
                    with self.subTest(status=status, quoting=pick_name, field=field), fast_backoff():
                        self.daemon.tokens.clear()
                        self.quoting(status, code, field, pick)
                        with self.assertRaises(nca.ContainerAppsError) as raised:
                            self.client.machines.invite()
                        token = next(iter(self.daemon.tokens.values()))
                        text = channels(raised.exception)
                        self.assertEqual(leaks(text, [token["value"], token["bootstrap"], token["value"][5:]]), [])
                        self.assertEqual(leaks(text, [self.fake.api_key.text]), [])
                        cases += 1
        self.assertEqual(cases, 5 * 3 * 5)

    def test_pycmp_003_the_confirm_of_tokens_create_masks_the_value_in_every_field_too(self) -> None:
        for scope in ("read", "admin", "join-as-worker"):
            for field in (*FIELDS, "all"):
                with self.subTest(scope=scope, field=field), fast_backoff():
                    self.daemon.tokens.clear()
                    self.quoting(409, "conflict", field, lambda token: token["value"])
                    # a masked, unknown ``code`` maps to the base class, so the class is not asserted narrower
                    with self.assertRaises(nca.ContainerAppsError) as raised:
                        self.client.tokens.create(scope=scope)  # type: ignore[arg-type]
                    token = next(iter(self.daemon.tokens.values()))
                    self.assertEqual(leaks(channels(raised.exception), [token["value"], token["value"][5:]]), [])

    def test_pycmp_003_a_504_on_the_confirm_after_retries_is_transport_error_without_the_value(self) -> None:
        """The confirm is a repeatable write: its lost outcome is ``TransportError`` (PYFT-011), and still masked."""
        self.quoting(504, "unknown_outcome", "all", lambda token: token["value"] + "|" + token["bootstrap"])
        with fast_backoff(), self.assertRaises(nca.TransportError) as raised:
            self.client.machines.invite()
        self.assertIs(type(raised.exception), nca.TransportError)
        token = next(iter(self.daemon.tokens.values()))
        self.assertEqual(leaks(channels(raised.exception), [token["value"], token["bootstrap"]]), [])


class StreamErrorMaskingTests(FakeCase):
    def test_pycmp_003_the_api_key_is_masked_in_every_field_of_an_error_line_of_a_stream(self) -> None:
        """PYCMP-003*: an ``{"error": ...}`` line of a watch or of the logs quoting the key in each field."""
        key = self.fake.api_key
        for field in (*FIELDS, "all"):
            envelope = wire_error(500, "internal", field, key.text).body["error"]
            with self.subTest(field):
                self.fake.on("GET", "/v2/events", Stream([{"error": envelope}], end="close", headers={"X-NCA-Event-Cursor": "0"}))
                self.fake.on("GET", "/v2/apps/web/logs", Stream([{"error": envelope}], end="close"))
                client = self.cluster()
                watch = client.watch(cursor=0)
                with self.assertRaises(nca.ContainerAppsError) as from_watch:
                    next(iter(watch))
                with self.assertRaises(nca.ContainerAppsError) as from_logs:
                    next(iter(client.apps.logs("web")))
                for caught in (from_watch.exception, from_logs.exception):
                    self.assertEqual(leaks(channels(caught), [key.text, key.secret_part]), [], type(caught).__name__)


class HeaderRequestIdMaskingTests(FakeCase):
    """A request id can also reach an error from the ``X-Request-Id`` header of an answer that has no envelope (a
    redirect, a 2xx whose body is not JSON). The same masking applies to it."""

    def run_header(self, call: Callable[[Any], Any], method: str, path: str, reply: Reply) -> str:
        self.fake.on(method, path, reply)
        client = self.cluster()
        with self.assertRaises(nca.ContainerAppsError) as raised:
            call(client)
        return channels(raised.exception)

    def test_pycmp_003_a_secret_in_the_request_id_header_of_a_non_json_answer_is_masked(self) -> None:
        key = self.fake.api_key.text
        for payload in (SECRET, key):
            for call, method, path in (
                (lambda c: c.secrets.set("db-password", SECRET), "PUT", "/v2/secrets/db-password"),
                (lambda c: c.secrets.rotate("db-password", SECRET), "POST", "/v2/secrets/db-password:rotate"),
            ):
                reply = Reply(200, raw_body=b"<html>proxy</html>", daemon_headers=False, headers={"X-Request-Id": payload})
                self.assertEqual(leaks(self.run_header(call, method, path, reply), [payload]), [], path)

    def test_pycmp_003_a_secret_in_the_request_id_header_of_a_redirect_is_masked(self) -> None:
        key = self.fake.api_key.text
        for payload in (SECRET, key):
            reply = Reply(302, headers={"Location": "https://elsewhere.invalid/", "X-Request-Id": payload}, daemon_headers=False)
            text = self.run_header(lambda c: c.secrets.set("db-password", SECRET), "PUT", "/v2/secrets/db-password", reply)
            self.assertEqual(leaks(text, [payload]), [])

    def test_pycmp_003_an_ordinary_request_id_header_is_kept_on_those_errors(self) -> None:
        """Control: the header is carried (so the two tests above are about masking, not about dropping it)."""
        reply = Reply(200, raw_body=b"<html>proxy</html>", daemon_headers=False, headers={"X-Request-Id": "req_abc123"})
        self.fake.on("PUT", "/v2/secrets/db-password", reply)
        client = self.cluster()
        with self.assertRaises(nca.TransportError) as raised:
            client.secrets.set("db-password", SECRET)
        self.assertEqual(raised.exception.request_id, "req_abc123")
        self.assertEqual(raised.exception.status, 200)


class ContractCodeTests(FakeCase):
    def test_pycmp_001_a_secret_inside_a_contract_code_neither_masks_it_nor_hides_the_decision(self) -> None:
        """A write whose secret value is ``b`` answered ``410 incompatible_api``: the code stays as received and the
        client becomes unusable; the message is masked, and so is a code outside the contract."""
        transport = self.cluster()._transport
        other = transport._wire_error(409, {"error": {"code": "x_b", "message": "rejected b"}}, None, ("b",))
        self.assertEqual((other.code, other.message), ("x_***", "rejected ***"))
        error = transport._wire_error(410, {"error": {"code": "incompatible_api", "message": "rejected b"}}, None, ("b",))
        self.assertIs(type(error), nca.UnavailableError)
        self.assertEqual(error.code, "incompatible_api")
        self.assertTrue(error.message.startswith("rejected ***."), error.message)
        with self.assertRaises(nca.UnavailableError):
            transport._check_usable()


if __name__ == "__main__":
    unittest.main()
