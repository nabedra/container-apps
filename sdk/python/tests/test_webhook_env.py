"""``webhook.verify``, ``Event.from_env`` and ``Cluster.from_env`` (no cluster needed).

Records covered: PYSEC-011*, PYCOR-028, PYCOR-029, PYEDGE-012 (the verify half), PYSEC-004
(no secret in messages).

The signer below is an independent reimplementation of the scheme of docs/api/v2.md section 14, so
the tests do not share a mistake with the SDK.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import hashlib
import hmac
import http.client
import io
import json
import os
import time
import unittest
from collections.abc import Mapping
from email.message import Message
from typing import Any
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import Cluster, webhook
from nabedra_container_apps.events import Event
from support import AuditRecorder, exception_text, leaks, make_key, pki

SECRET = "whsec-0123456789abcdefghijklmnopqrstuv"
EVENT = {"id": 1042, "cursor": 1042, "type": "app.ready", "timestamp": 1765275243000, "cluster_id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10",
         "app_id": "web", "machine_id": None, "data": {"generation": 3, "café": "☃"}}
BODY = json.dumps(EVENT, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def sign(secret: str, body: bytes, t: int | str) -> str:
    return hmac.new(secret.encode("utf-8"), str(t).encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


def headers_for(body: bytes = BODY, *, secret: str = SECRET, t: int | None = None, name: str = "X-NCA-Signature") -> dict[str, str]:
    stamp = now_ms() if t is None else t
    return {name: f"t={stamp},v1={sign(secret, body, stamp)}", "Content-Type": "application/json"}


class VerifyTests(unittest.TestCase):
    def test_pycor_028_a_genuine_delivery_returns_the_event(self) -> None:
        event = webhook.verify(BODY, headers_for(), secret=SECRET)
        self.assertEqual(event, Event._from_wire(EVENT))
        self.assertEqual((event.id, event.cursor, event.type, event.cluster_id, event.app_id, event.machine_id, event.data),
                         (1042, 1042, "app.ready", EVENT["cluster_id"], "web", None, EVENT["data"]))
        self.assertEqual(event.timestamp.utcoffset().total_seconds(), 0)  # type: ignore[union-attr]
        self.assertEqual(int(event.timestamp.timestamp() * 1000), 1765275243000)

    def test_pycor_028_header_names_match_case_insensitively_and_any_mapping_works(self) -> None:
        good = headers_for()
        value = good["X-NCA-Signature"]
        message = Message()
        message["X-NCA-Signature"] = value
        http_message = http.client.parse_headers(io.BytesIO(f"X-Nca-Signature: {value}\r\n\r\n".encode()))
        for label, headers in {
            "dict upper": {"X-NCA-Signature": value}, "dict lower": {"x-nca-signature": value},
            "dict mixed": {"X-Nca-Signature": value, "Other": "1"}, "email Message": message, "HTTPMessage": http_message,
            "custom Mapping": type("M", (Mapping,), {"__getitem__": lambda s, k: {"X-NCA-SIGNATURE": value}[k.upper()],
                                                     "__iter__": lambda s: iter(["X-NCA-SIGNATURE"]), "__len__": lambda s: 1})(),
        }.items():
            with self.subTest(label):
                self.assertEqual(webhook.verify(BODY, headers, secret=SECRET).id, 1042)  # type: ignore[arg-type]

    def test_pycor_028_body_may_be_bytes_bytearray_memoryview_or_str(self) -> None:
        h = headers_for()
        for body in (BODY, bytearray(BODY), memoryview(BODY), BODY.decode("utf-8")):
            with self.subTest(type(body).__name__):
                self.assertEqual(webhook.verify(body, h, secret=SECRET).id, 1042)  # type: ignore[arg-type]

    def test_pycor_028_unknown_body_fields_are_ignored_and_unknown_types_delivered(self) -> None:
        for type_ in ("machine.hibernated", "x.y", "t" * 200, "tipo.über", ""):
            with self.subTest(type_[:20]):
                body = json.dumps({**EVENT, "type": type_, "future_field": {"a": 1}, "data": {}}).encode()
                event = webhook.verify(body, headers_for(body), secret=SECRET)
                self.assertEqual((event.type, event.data), (type_, {}))

    def test_pycor_028_no_io_no_thread(self) -> None:
        with AuditRecorder("socket.", "open", "subprocess.", "_thread.", "threading.", all_threads=True) as recorder:
            for _ in range(200):
                webhook.verify(BODY, headers_for(), secret=SECRET)
            with self.assertRaises(nca.AuthenticationError):
                webhook.verify(BODY, headers_for(secret="other"), secret=SECRET)
        self.assertEqual(recorder.events, [])

    # PYSEC-011: 24 cases against one genuine delivery (the control is accepted)
    def forged(self) -> dict[str, tuple[bytes | str, dict[str, str]]]:
        t = now_ms()
        good = headers_for(t=t)
        sig = sign(SECRET, BODY, t)
        other_body = BODY.replace(b"1042", b"1043")
        arabic = "١" * 13  # Arabic-indic digits: str.isdigit() is true, they are not a timestamp
        cases: dict[str, tuple[bytes | str, dict[str, str]]] = {
            "wrong secret": (BODY, headers_for(secret="not-the-secret", t=t)),
            "body changed by one byte": (BODY[:-1] + b" ", good),
            "trailing newline": (BODY + b"\n", good),
            "truncated body": (BODY[:-5], good),
            "timestamp header changed": (BODY, {"X-NCA-Signature": f"t={t + 1},v1={sig}"}),
            "no signature header": (BODY, {"Content-Type": "application/json"}),
            "empty signature header": (BODY, {"X-NCA-Signature": ""}),
            "only a timestamp": (BODY, {"X-NCA-Signature": f"t={t}"}),
            "only a v1": (BODY, {"X-NCA-Signature": f"v1={sig}"}),
            "no equals sign": (BODY, {"X-NCA-Signature": f"t{t},v1{sig}"}),
            "signature 63 hex": (BODY, {"X-NCA-Signature": f"t={t},v1={sig[:-1]}"}),
            "signature 65 hex": (BODY, {"X-NCA-Signature": f"t={t},v1={sig}0"}),
            "signature not hex": (BODY, {"X-NCA-Signature": f"t={t},v1={'g' * 64}"}),
            "signature of another delivery": (BODY, {"X-NCA-Signature": f"t={t},v1={sign(SECRET, other_body, t)}"}),
            "signature of another timestamp": (BODY, {"X-NCA-Signature": f"t={t},v1={sign(SECRET, BODY, t - 1)}"}),
            "non-numeric timestamp": (BODY, {"X-NCA-Signature": f"t=abc,v1={sig}"}),
            "float timestamp": (BODY, {"X-NCA-Signature": f"t={t}.5,v1={sig}"}),
            "negative timestamp": (BODY, {"X-NCA-Signature": f"t=-{t},v1={sig}"}),
            "empty timestamp": (BODY, {"X-NCA-Signature": f"t=,v1={sig}"}),
            "two timestamps": (BODY, {"X-NCA-Signature": f"t={t},t={t},v1={sig}"}),
            "timestamp 20 digits": (BODY, {"X-NCA-Signature": f"t={'9' * 20},v1={sig}"}),
            "wrong scheme name": (BODY, {"X-NCA-Signature": f"t={t},v2={sig}"}),
            "unicode digits": (BODY, {"X-NCA-Signature": f"t={arabic},v1={sig}"}),
        }
        return cases

    def test_pysec_011_the_genuine_control_is_accepted_and_all_forgeries_raise_authentication_error(self) -> None:
        genuine = webhook.verify(BODY, headers_for(), secret=SECRET)
        self.assertEqual(genuine.id, 1042)
        cases = self.forged()
        self.assertGreaterEqual(len(cases), 23)
        for label, (body, headers) in cases.items():
            with self.subTest(label):
                with self.assertRaises(nca.AuthenticationError) as raised:
                    webhook.verify(body, headers, secret=SECRET)
                self.assertIs(type(raised.exception), nca.AuthenticationError)
                text = exception_text(raised.exception)
                self.assertEqual(leaks(text, [SECRET, sign(SECRET, BODY, now_ms())[:16]]), [])

    def test_pysec_011_the_expected_signature_never_appears_in_a_message(self) -> None:
        t = now_ms()
        expected = sign(SECRET, BODY, t)
        with self.assertRaises(nca.AuthenticationError) as raised:
            webhook.verify(BODY + b" ", {"X-NCA-Signature": f"t={t},v1={expected}"}, secret=SECRET)
        self.assertEqual(leaks(exception_text(raised.exception), [expected, SECRET]), [])

    def test_pysec_011_the_timestamp_window_in_both_directions(self) -> None:
        for max_skew, seconds in (("5m", 300), ("30s", 30), ("1h", 3600), (45, 45), (0.5 * 3600, 1800)):
            for sign_ in (-1, 1):
                inside = now_ms() + sign_ * (seconds - 2) * 1000
                outside = now_ms() + sign_ * (seconds + 2) * 1000
                with self.subTest(max_skew=max_skew, direction=sign_):
                    self.assertEqual(webhook.verify(BODY, headers_for(t=inside), secret=SECRET, max_skew=max_skew).id, 1042)
                    with self.assertRaises(nca.AuthenticationError) as raised:
                        webhook.verify(BODY, headers_for(t=outside), secret=SECRET, max_skew=max_skew)
                    self.assertIn("skew", raised.exception.message)
        # default is 5 minutes
        webhook.verify(BODY, headers_for(t=now_ms() - 290_000), secret=SECRET)
        with self.assertRaises(nca.AuthenticationError):
            webhook.verify(BODY, headers_for(t=now_ms() - 310_000), secret=SECRET)

    def test_pysec_011_a_stale_delivery_with_a_valid_signature_is_refused(self) -> None:
        """Negative control: a build that skips the timestamp check would accept this 1-hour-old delivery."""
        with self.assertRaises(nca.AuthenticationError):
            webhook.verify(BODY, headers_for(t=now_ms() - 3_600_000), secret=SECRET)
        webhook.verify(BODY, headers_for(t=now_ms() - 3_600_000), secret=SECRET, max_skew="2h")

    def test_pysec_011_the_signature_is_checked_before_the_body_is_parsed(self) -> None:
        junk = b"\xff not json at all"
        with self.assertRaises(nca.AuthenticationError):
            webhook.verify(junk, headers_for(junk, secret="wrong"), secret=SECRET)
        with self.assertRaises(nca.AuthenticationError):
            webhook.verify(junk, {}, secret=SECRET)

    def test_pysec_011_several_v1_entries_any_may_match(self) -> None:
        t = now_ms()
        good = sign(SECRET, BODY, t)
        bad = sign("rotated-away", BODY, t)
        for header in (f"t={t},v1={bad},v1={good}", f"t={t},v1={good},v1={bad}", f"v1={bad}, t={t} , v1={good}",
                       f"t={t},v1={good.upper()}"):
            with self.subTest(header[:30]):
                self.assertEqual(webhook.verify(BODY, {"X-NCA-Signature": header}, secret=SECRET).id, 1042)
        with self.assertRaises(nca.AuthenticationError):
            webhook.verify(BODY, {"X-NCA-Signature": f"t={t},v1={bad},v1={bad[::-1]}"}, secret=SECRET)

    def test_pysec_011_empty_secret_and_bad_arguments_raise_validation_error(self) -> None:
        for secret in ("", None, b"bytes", 5):
            with self.subTest(repr(secret)), self.assertRaises(nca.ValidationError) as raised:
                webhook.verify(BODY, headers_for(), secret=secret)  # type: ignore[arg-type]
            self.assertIs(type(raised.exception), nca.ValidationError)
        for body in (None, 5, [BODY], {"a": 1}):
            with self.subTest(repr(body)), self.assertRaises(nca.ValidationError):
                webhook.verify(body, headers_for(), secret=SECRET)  # type: ignore[arg-type]
        for headers in (None, "X-NCA-Signature: x", [("a", "b")], 5):
            with self.subTest(repr(headers)), self.assertRaises(nca.ValidationError):
                webhook.verify(BODY, headers, secret=SECRET)  # type: ignore[arg-type]
        for skew in (0, -1, "0s", "5", True, float("nan"), [], "abc"):
            with self.subTest(max_skew=skew), self.assertRaises(nca.ValidationError):
                webhook.verify(BODY, headers_for(), secret=SECRET, max_skew=skew)  # type: ignore[arg-type]

    def test_pycor_028_a_signed_body_that_is_not_an_event_raises_validation_error(self) -> None:
        for label, body in {"array": b"[]", "string": b'"x"', "number": b"5", "null": b"null", "invalid json": b"{nope",
                            "empty": b"", "invalid utf-8": b"\xff\xfe", "object without id": b'{"a": 1}',
                            "id a string": b'{"id": "5", "type": "t", "timestamp": 0, "cluster_id": "c"}',
                            "data a list": b'{"id": 5, "type": "t", "timestamp": 0, "cluster_id": "c", "data": [1]}'}.items():
            with self.subTest(label):
                try:
                    webhook.verify(body, headers_for(body), secret=SECRET)
                except nca.ValidationError:
                    pass
                except Exception as escaped:  # noqa: BLE001
                    self.fail(f"{type(escaped).__name__} escaped for {label}: {escaped}")
                else:
                    self.fail("not an event, yet accepted")


DEEP = 1_000_000


class DeepNestingTests(unittest.TestCase):
    # Depth: 5000 levels is parsed by json on 3.14 (its recursion limit moved to the C stack); 10**6 overflows on 3.11 and 3.14.
    # PRODUCT: PYCOR-028 says a validly signed body that is not an event raises ValidationError "never a
    # bare JSONDecodeError"; PYCMP-003 says no standard exception escapes. A body (or NCA_EVENT) nested
    # a million levels deep makes json.loads raise RecursionError, and webhook.verify (`except
    # (UnicodeDecodeError, ValueError)`) and Event.from_env (`except ValueError`) do not catch it.
    @unittest.expectedFailure
    def test_pycor_028_a_deeply_nested_signed_body_raises_validation_error(self) -> None:
        body = b"[" * DEEP + b"]" * DEEP
        with self.assertRaises(nca.ValidationError):
            webhook.verify(body, headers_for(body), secret=SECRET)

    @unittest.expectedFailure
    def test_pycor_029_a_deeply_nested_nca_event_raises_validation_error(self) -> None:
        with mock.patch.dict(os.environ, {"NCA_EVENT": "[" * DEEP + "]" * DEEP}), self.assertRaises(nca.ValidationError):
            Event.from_env()


class FromEnvTests(unittest.TestCase):
    KEY = make_key(pki().ca1.pem)

    class Spy(dict):  # type: ignore[type-arg]
        def __init__(self, data: dict[str, str]) -> None:
            super().__init__(data)
            self.asked: set[str] = set()

        def get(self, key: str, default: Any = None) -> Any:
            self.asked.add(key)
            return super().get(key, default)

        def __getitem__(self, key: str) -> Any:
            self.asked.add(key)
            return super().__getitem__(key)

        def __contains__(self, key: object) -> bool:
            self.asked.add(str(key))
            return super().__contains__(key)

    def env(self, **kw: str) -> "FromEnvTests.Spy":
        values = {"NCA_EVENT": json.dumps(EVENT), "NCA_ENDPOINT": "https://10.0.0.5:7400", "NCA_API_KEY": self.KEY.text}
        values.update(kw)
        return self.Spy({k: v for k, v in values.items() if v is not None})

    def test_pycor_029_event_from_env_equals_the_watch_event(self) -> None:
        spy = self.env()
        with mock.patch.object(os, "environ", spy), AuditRecorder("socket.", "open", all_threads=True) as recorder:
            event = Event.from_env()
        self.assertEqual(event, Event._from_wire(EVENT))
        self.assertEqual(spy.asked, {"NCA_EVENT"}, "nothing else is read")
        self.assertEqual(recorder.events, [])
        self.assertEqual(spy["NCA_EVENT"], json.dumps(EVENT), "the environment is not changed")

    def test_pycor_029_cluster_from_env_behaves_like_the_constructor(self) -> None:
        spy = self.env()
        before = dict(spy)
        with mock.patch.object(os, "environ", spy), AuditRecorder("socket.", all_threads=True) as recorder:
            cluster = Cluster.from_env()
        self.addCleanup(cluster.close)
        self.assertEqual(cluster.endpoint, Cluster("10.0.0.5:7400", api_key=self.KEY.text).endpoint)
        self.assertEqual(spy.asked, {"NCA_ENDPOINT", "NCA_API_KEY"})
        self.assertEqual(recorder.events, [])
        self.assertEqual(dict(spy), before)

    def test_pycor_029_the_eight_environments(self) -> None:
        key = self.KEY.text
        cases = {
            "NCA_EVENT missing": (lambda: Event.from_env(), self.env(NCA_EVENT=None), "NCA_EVENT"),
            "NCA_EVENT empty": (lambda: Event.from_env(), self.env(NCA_EVENT=""), "NCA_EVENT"),
            "NCA_EVENT blank": (lambda: Event.from_env(), self.env(NCA_EVENT="  \n"), "NCA_EVENT"),
            "NCA_EVENT array": (lambda: Event.from_env(), self.env(NCA_EVENT="[]"), "NCA_EVENT"),
            "NCA_EVENT invalid json": (lambda: Event.from_env(), self.env(NCA_EVENT="{nope"), "NCA_EVENT"),
            "NCA_EVENT not an event": (lambda: Event.from_env(), self.env(NCA_EVENT='{"a": 1}'), "NCA_EVENT"),
            "NCA_ENDPOINT missing": (lambda: Cluster.from_env(), self.env(NCA_ENDPOINT=None), "NCA_ENDPOINT"),
            "NCA_ENDPOINT empty": (lambda: Cluster.from_env(), self.env(NCA_ENDPOINT=""), "NCA_ENDPOINT"),
            "NCA_API_KEY missing": (lambda: Cluster.from_env(), self.env(NCA_API_KEY=None), "NCA_API_KEY"),
            "NCA_API_KEY empty": (lambda: Cluster.from_env(), self.env(NCA_API_KEY=""), "NCA_API_KEY"),
            "NCA_API_KEY malformed": (lambda: Cluster.from_env(), self.env(NCA_API_KEY=key[:-8] + "!!!!!!!!"), None),
            "NCA_API_KEY wrong prefix": (lambda: Cluster.from_env(), self.env(NCA_API_KEY=key.replace("nca_v1", "nca_v0")), None),
        }
        for label, (build, spy, variable) in cases.items():
            with self.subTest(label), mock.patch.object(os, "environ", spy):
                with self.assertRaises(nca.ValidationError) as raised:
                    build()
                text = exception_text(raised.exception)
                if variable:
                    self.assertIn(variable, text)
                self.assertEqual(leaks(text, [*self.KEY.leak_markers, "10.0.0.5"]), [])

    def test_pycor_029_a_missing_endpoint_does_not_fall_back_to_a_default(self) -> None:
        """Negative control: a build that defaulted to 127.0.0.1:7400 would return a Cluster here."""
        with mock.patch.object(os, "environ", self.env(NCA_ENDPOINT=None)), self.assertRaises(nca.ValidationError):
            Cluster.from_env()

    def test_pycor_029_values_are_not_echoed_when_the_variable_is_wrong(self) -> None:
        secret_text = "super-secret-text-in-the-event"
        with mock.patch.object(os, "environ", self.env(NCA_EVENT="{" + secret_text)), self.assertRaises(nca.ValidationError) as raised:
            Event.from_env()
        # str, repr and message (the suppressed JSONDecodeError context keeps the document, as Python does)
        self.assertEqual(leaks(str(raised.exception) + repr(raised.exception) + raised.exception.message, [secret_text]), [])
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)


if __name__ == "__main__":
    unittest.main()
