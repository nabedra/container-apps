"""Secrets never appear in exceptions, reprs or ``logging`` records, whatever the daemon answers.

Records covered (launch blockers marked *): PYCMP-003* / PYSEC-001* (a secret value, a registry password,
an issued token value and bootstrap script, and the client's API key stay out of every error text, repr and
log record), PYFT-003 (keys are not visible), PYCOR-032; plan acceptance SDK-16.

A fault matrix: for each call that carries a secret, the daemon answers with each documented error class and
quotes the secret in the message, the code and the path (a careless server), the connection is dropped or cut,
and a "successful" answer quotes it in a malformed field. ``exception_text`` collects ``str``, ``repr``,
the formatted traceback, the attributes and the whole ``__cause__`` / ``__context__`` chain.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import base64
import json
import logging
import unittest
from typing import Any, Callable

import nabedra_container_apps as nca
from support import Cut, Drop, FakeCase, FakeDaemon, Reply, error, exception_text, fast_backoff, leaks, unavailable, unknown_outcome
from support import fixtures as fx

SECRET = "S3CRET-VALUE-9f2c1a7e-do-not-print"
PASSWORD = "P4SSWORD-7d1e5b3a-do-not-print"

# name -> (callable, method, path)
CALLS: dict[str, tuple[Callable[[Any], Any], str, str, str]] = {
    "secrets.set": (lambda c: c.secrets.set("db-password", SECRET), "PUT", "/v2/secrets/db-password", SECRET),
    "secrets.rotate": (lambda c: c.secrets.rotate("db-password", SECRET), "POST", "/v2/secrets/db-password:rotate", SECRET),
    "registries.set": (lambda c: c.registries.set("ghcr.io", username="bot", password=PASSWORD), "PUT", "/v2/registries/ghcr.io", PASSWORD),
}


class LogCapture:
    def __enter__(self) -> "LogCapture":
        self.records: list[logging.LogRecord] = []
        outer = self

        class Handler(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                outer.records.append(record)

        self.handler = Handler(level=1)
        self.root = logging.getLogger()
        self.previous = self.root.level
        self.root.addHandler(self.handler)
        self.root.setLevel(1)
        return self

    def __exit__(self, *exc: object) -> None:
        self.root.removeHandler(self.handler)
        self.root.setLevel(self.previous)

    def text(self) -> str:
        return "\n".join(f"{r.name} {r.getMessage()} {r.args!r} {vars(r)!r}" for r in self.records)


class LeakMatrixTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def run_call(self, name: str, *script: Any) -> tuple[Any, str, list[str]]:
        call, method, path, secret = CALLS[name]
        self.fake.requests.clear()
        self.fake.on(method, path, *script)
        with LogCapture() as logs, fast_backoff():
            try:
                result: Any = call(self.client)
                text = repr(result) + str(result)
            except BaseException as caught:  # noqa: BLE001
                result = caught
                text = exception_text(caught)
        text += logs.text()
        return result, text, leaks(text, [secret, self.fake.api_key.text])

    def test_pycmp_003_a_server_that_quotes_the_secret_in_any_field_of_any_error_is_masked(self) -> None:
        """PYCMP-003*: message, code and path of each class, with the secret quoted by the daemon."""
        statuses = [(400, "invalid", nca.ValidationError), (403, "forbidden", nca.ForbiddenError), (404, "not_found", nca.NotFoundError),
                    (409, "conflict", nca.ConflictError)]
        for name, (_, _, _, secret) in CALLS.items():
            for status, code, cls in statuses:
                with self.subTest(f"{name} {code} message"):
                    result, text, found = self.run_call(name, error(status, code, f"rejected value {secret} here", path="value"))
                    self.assertIs(type(result), cls)
                    self.assertEqual(found, [])
                    self.assertIn("rejected value", text, "control: the message is kept, only the secret is masked")
                with self.subTest(f"{name} {code} code"):
                    result, text, found = self.run_call(name, error(status, "conflict" if code == "conflict" else code, "m"))
                    self.assertEqual(found, [])
            with self.subTest(f"{name} unavailable"):
                result, text, found = self.run_call(name, unavailable(f"leader says {secret}"))
                self.assertIs(type(result), nca.UnavailableError)
                self.assertEqual(found, [])
            with self.subTest(f"{name} unknown_outcome"):
                result, text, found = self.run_call(name, unknown_outcome(f"maybe {secret}"))
                self.assertIsInstance(result, (nca.TransportError, nca.UnknownOutcomeError))
                self.assertEqual(found, [])

    def test_pycmp_003_the_path_of_an_error_is_masked_too(self) -> None:
        """PYCMP-003*: a daemon that reports the offending field's *value* as the error path must not make the SDK print it."""
        for name, (_, _, _, secret) in CALLS.items():
            with self.subTest(name):
                result, text, found = self.run_call(name, error(400, "invalid", "bad field", path=f"value[{secret}]"))
                self.assertIsInstance(result, nca.ValidationError)
                self.assertEqual(found, [])

    def test_pycmp_003_connection_faults_leave_no_secret_in_the_exception_or_its_chain(self) -> None:
        for name in CALLS:
            for label, script in [("drop", [Drop()]), ("cut", [Cut(Reply(200, {"name": "db-password", "version": 1, "updated_at": 1765275243000, "echo": SECRET}))]),
                                  ("garbage", [Reply(200, "not an object")])]:
                with self.subTest(f"{name} {label}"):
                    result, text, found = self.run_call(name, *script)
                    self.assertIsInstance(result, nca.ContainerAppsError)
                    self.assertEqual(found, [])

    def test_pycmp_003_a_malformed_success_answer_that_quotes_the_secret_is_not_echoed(self) -> None:
        for name, (_, _, _, secret) in CALLS.items():
            with self.subTest(name):
                result, text, found = self.run_call(name, Reply(200, {"name": secret, "version": secret, "updated_at": secret, "host": secret, "username": secret}))
                self.assertIsInstance(result, nca.ContainerAppsError)
                self.assertEqual(found, [])

    def test_pycmp_003_a_normal_success_leaves_nothing_in_the_logs_or_the_result_repr(self) -> None:
        answers = {"secrets.set": fx.SECRET, "secrets.rotate": fx.SECRET, "registries.set": fx.REGISTRY}
        for name, answer in answers.items():
            with self.subTest(name):
                result, text, found = self.run_call(name, Reply(200, answer))
                self.assertNotIsInstance(result, BaseException)
                self.assertEqual(found, [])

    def test_pycmp_003_the_request_of_a_failed_write_is_not_kept_on_the_exception(self) -> None:
        """No attribute of the exception holds the request body (it would carry the value)."""
        result, text, found = self.run_call("secrets.set", unavailable())
        self.assertEqual(found, [])
        for attribute, value in vars(result).items():
            self.assertNotIn(SECRET, repr(value), attribute)

    def test_negative_control_the_scan_does_see_a_secret_that_is_there(self) -> None:
        """The scan is not vacuous: text that does hold the secret is reported."""
        self.assertEqual(leaks(f"oops {SECRET}", [SECRET, PASSWORD]), [SECRET])
        try:
            raise RuntimeError(f"bad {SECRET}")
        except RuntimeError as caught:
            self.assertEqual(leaks(exception_text(caught), [SECRET]), [SECRET])


class IssuedTokenLeakTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    def test_pycmp_003_every_failure_after_the_value_arrived_hides_it(self) -> None:
        """The token value and the bootstrap script arrive in the first answer; whatever the confirm step does, they stay out."""
        daemon_handle = self.fake.fallback
        for label, reply in [
            ("409", lambda value: error(409, "conflict", f"cannot confirm {value}")),
            ("403", lambda value: error(403, "forbidden", f"no {value}")),
            ("503", lambda value: unavailable(f"leader {value}")),
            ("504", lambda value: unknown_outcome(f"maybe {value}")),
        ]:
            with self.subTest(label):
                self.daemon.tokens.clear()

                def handle(request: Any, reply: Any = reply) -> Any:
                    if request.path.endswith(":confirm"):
                        token = next(iter(self.daemon.tokens.values()))
                        return reply(token["value"])
                    return daemon_handle(request)

                self.fake.fallback = handle
                with LogCapture() as logs, fast_backoff():
                    with self.assertRaises(nca.ContainerAppsError) as caught:
                        self.client.machines.invite()
                token = next(iter(self.daemon.tokens.values()))
                text = exception_text(caught.exception) + logs.text()
                self.assertEqual(leaks(text, [token["value"], token["bootstrap"]]), [])
        self.fake.fallback = daemon_handle

    def test_pycmp_003_the_path_of_a_confirm_error_is_masked_too(self) -> None:
        daemon_handle = self.fake.fallback

        def handle(request: Any) -> Any:
            if request.path.endswith(":confirm"):
                token = next(iter(self.daemon.tokens.values()))
                return error(403, "forbidden", "no", path=f"id[{token['value']}]")
            return daemon_handle(request)

        self.fake.fallback = handle
        with self.assertRaises(nca.ForbiddenError) as caught:
            self.client.machines.invite()
        token = next(iter(self.daemon.tokens.values()))
        self.assertEqual(leaks(exception_text(caught.exception), [token["value"]]), [])

    def test_pycmp_003_a_cut_create_answer_does_not_carry_the_value_it_half_received(self) -> None:
        self.fake.on("POST", "/v2/tokens", Cut(Reply(201, dict(fx.TOKEN_ADMIN))))
        with fast_backoff():
            with self.assertRaises(nca.TransportError) as caught:
                self.client.tokens.create(scope="admin")
        self.assertNotIn(fx.TOKEN_ADMIN["value"], exception_text(caught.exception))

    def test_pycmp_003_the_client_and_collections_have_no_key_in_their_repr(self) -> None:
        key = self.fake.api_key.text
        for obj in (self.client, self.client.apps, self.client.secrets, self.client.tokens, self.client.crons.runs, self.client.usage):
            with self.subTest(type(obj).__name__):
                self.assertEqual(leaks(repr(obj) + str(obj), [key, key.split(".")[-1]]), [])


class Base64MaskTests(unittest.TestCase):
    def test_a_base64_echo_is_masked_from_6_bytes_on_and_a_shorter_value_masks_no_word(self) -> None:
        """Standard and URL-safe base64, padded or not, alone or inside an encoded body at each of the 3
        alignments, is masked from 6 bytes of UTF-8 on; the base64 of a shorter value is a few letters and stays."""
        from nabedra_container_apps._key import mask

        value = 'made-up?value>"é~'
        raw = value.encode("utf-8")
        std, url = base64.b64encode(raw).decode(), base64.urlsafe_b64encode(raw).decode()
        self.assertNotEqual(std, url, "the value has + or / in standard base64")
        for form in (std, url, std.rstrip("="), url.rstrip("=")):
            self.assertEqual(mask(f"bad value {form}.", [value]), "bad value ***.", form)
        escaped = json.dumps(value, ensure_ascii=False)[1:-1].encode("utf-8")
        for prefix in (b'{"value":"', b'{"value": "', b'{"value":  "'):
            body = base64.b64encode(prefix + escaped + b'"}').decode()
            self.assertIn("***", mask(f"body {body}", [value]), prefix)
        self.assertEqual(mask("x " + base64.b64encode(b"6bytes").decode(), ["6bytes"]), "x ***")
        self.assertEqual(mask("x " + base64.b64encode(b"5byte").decode(), ["5byte"]), "x NWJ5dGU=")
        self.assertEqual(mask("see the segment", ["z"]), "see the segment", "the base64 of z is eg")


class HexAndArgumentMaskTests(FakeCase):
    def test_pysec_004_a_hex_echo_of_the_request_head_and_a_label_key_leave_no_key(self) -> None:
        """PYSEC-004: the hex of a request head (lower and upper case) is masked where it holds the key, the
        rest of it is kept; and the key's text given as a label key leaves the error of the call without it."""
        from nabedra_container_apps._key import mask

        key = self.fake.api_key.text
        forms = [key, key.encode().hex(), key.encode().hex().upper()]
        head = f"GET /v3/apps/web HTTP/1.1\r\nAuthorization: Bearer {key}\r\n".encode()
        before = head[: head.index(key.encode())].hex()
        for case in (str.lower, str.upper):
            with self.subTest(case.__name__):
                masked = mask(f"the request was {case(head.hex())}", [key])
                self.assertEqual(masked, f"the request was {case(before)}***{case('0d0a')}")
        with self.assertRaises(nca.ValidationError) as caught:
            self.cluster().machines.invite(labels={key: "x"})
        self.assertEqual(leaks(exception_text(caught.exception), forms), [])
        self.assertEqual(caught.exception.path, 'labels["***"]')


if __name__ == "__main__":
    unittest.main()
