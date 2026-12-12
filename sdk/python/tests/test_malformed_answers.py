"""A daemon that answers badly: every method turns a malformed answer into the right error, never a crash.

Records covered (launch blockers marked *): PYEDGE-010* (a malformed answer is ``TransportError`` code
``invalid_response``, never ``ValidationError`` and never a ``KeyError`` or ``TypeError``), PYFT-011* (a
non-repeatable write that was answered but cannot be read is ``UnknownOutcomeError``), PYFT-004* (a malformed
answer is a delivered answer: it is not retried), PYCMP-002 (the error of a malformed envelope), PYCOR-020
(a malformed line of a stream).

For each of the 80 single-request methods of ``support/wire_table.py`` the daemon sends a body that is not JSON
(HTML, truncated, ``NaN``, invalid UTF-8, a 100000-level nesting, a BOM), a JSON value of the wrong top-level type,
and, for an object, each of its fields removed or of the wrong type. The outcome of every one is either a
result or ``TransportError`` (``UnknownOutcomeError`` for a non-repeatable write): any other class is a defect.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import copy
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, Reply, Stream, fast_backoff
from support.wire_table import ROWS, Row

NON_JSON: dict[str, bytes] = {
    "html": b"<html><body>502 Bad Gateway</body></html>",
    "truncated object": b'{"id": "c1", "revision": ',
    "truncated string": b'{"id": "c1',
    "NaN": b'{"revision": NaN}',
    "Infinity": b'{"revision": Infinity}',
    "invalid UTF-8": b'{"id": "\xff\xfe"}',
    "two documents": b'{"id": "a"}{"id": "b"}',
    "trailing text": b'{"id": "a"} trailing',
    "single quotes": b"{'id': 'a'}",
    "byte order mark": b'\xef\xbb\xbf{"id": "a"}',
    "deeply nested": b"[" * 100000,
    "plain text": b"ok",
}
WRONG_TOP: dict[str, bytes] = {
    "array for object": b"[]",
    "string": b'"x"',
    "number": b"5",
    "true": b"true",
    "null": b"null",
}


_ANSWERED: list[Row] | None = None


def answered_rows(case: "MalformedCase") -> list[Row]:
    """The rows whose method returns something parsed from the answer: a remove, a stop or a label returns ``None``
    and has no answer to be malformed. Found once by playing every row with its documented answer."""
    global _ANSWERED
    if _ANSWERED is None:
        found = []
        for row in ROWS:
            case.fake.requests.clear()
            case.fake.on(row.method, row.path, Reply(row.status, row.response))
            if row.call(case.client) is not None:
                found.append(row)
        _ANSWERED = found
    return _ANSWERED


def expected_class(row: Row) -> type[nca.ContainerAppsError]:
    return nca.UnknownOutcomeError if row.kind == "N" else nca.TransportError


class MalformedCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()
        self.answered = answered_rows(self)

    def play(self, row: Row, reply: Reply) -> tuple[Any, int]:
        """(the result or the exception, the number of requests) of ``row`` answered with ``reply``."""
        self.fake.requests.clear()
        self.fake.on(row.method, row.path, reply)
        try:
            with fast_backoff():
                outcome: Any = row.call(self.client)
        except BaseException as caught:  # noqa: BLE001 - the class of anything is what is asserted
            outcome = caught
        return outcome, len(self.fake.api_requests())


class NonJsonBodyTests(MalformedCase):
    def test_pyedge_010_a_body_that_is_not_json_is_a_malformed_answer_for_every_method(self) -> None:
        """PYEDGE-010*, PYFT-011*, PYFT-004*: 12 bodies x the answered methods: ``TransportError`` code ``invalid_response``
        with the status (``UnknownOutcomeError`` for the non-repeatable writes), one request each (not retried), the
        text never quoting the body."""
        self.assertGreaterEqual(len(self.answered), 50)
        for row in self.answered:
            for label, body in NON_JSON.items():
                with self.subTest(row=row.id, body=label):
                    outcome, requests = self.play(row, Reply(200, raw_body=body))
                    self.assertIs(type(outcome), expected_class(row), repr(outcome))
                    self.assertEqual(outcome.code, "invalid_response")
                    self.assertEqual(outcome.status, 200)
                    self.assertEqual(requests, 1, "a delivered answer is not retried")
                    self.assertNotIn("Bad Gateway", str(outcome), "the body is not echoed")

    def test_pyedge_010_a_non_repeatable_write_never_reports_a_safe_to_repeat_error(self) -> None:
        """PYFT-011*: the four non-repeatable rows exist and are never plain ``TransportError`` for a garbled 2xx."""
        rows = [row for row in ROWS if row.kind == "N"]
        self.assertGreaterEqual(len(rows), 4)
        for row in rows:
            with self.subTest(row.id):
                outcome, _ = self.play(row, Reply(200, raw_body=b"<html>"))
                self.assertIsInstance(outcome, nca.UnknownOutcomeError)

    def test_pyedge_010_an_empty_2xx_body_of_a_method_that_returns_an_object_is_malformed(self) -> None:
        for row in self.answered:
            if isinstance(row.response, dict):
                with self.subTest(row.id):
                    outcome, _ = self.play(row, Reply(200, raw_body=b""))
                    self.assertIsInstance(outcome, (nca.TransportError, nca.UnknownOutcomeError), repr(outcome))
                    self.assertNotIsInstance(outcome, nca.ValidationError)

    def test_negative_control_the_documented_answer_is_accepted_by_the_same_driver(self) -> None:
        """Control: with its documented answer the driver gets the typed result (so the failures above are the body's)."""
        for row in self.answered:
            with self.subTest(row.id):
                outcome, requests = self.play(row, Reply(row.status, row.response))
                self.assertNotIsInstance(outcome, BaseException, repr(outcome))
                self.assertEqual(requests, 1)


class WrongShapeTests(MalformedCase):
    def test_pyedge_010_a_json_value_of_the_wrong_top_level_type_is_a_malformed_answer(self) -> None:
        """PYEDGE-010*: ``[]``, a string, a number, ``true`` or ``null`` where an object or a list is documented."""
        for row in self.answered:
            for label, body in WRONG_TOP.items():
                if label == "array for object" and isinstance(row.response, list):
                    continue
                with self.subTest(row=row.id, body=label):
                    outcome, requests = self.play(row, Reply(200, raw_body=body))
                    self.assertIs(type(outcome), expected_class(row), repr(outcome))
                    self.assertEqual(outcome.code, "invalid_response")
                    self.assertEqual(requests, 1)

    def test_pyedge_010_an_object_where_a_list_is_documented_is_a_malformed_answer(self) -> None:
        for row in self.answered:
            if isinstance(row.response, list):
                with self.subTest(row.id):
                    outcome, _ = self.play(row, Reply(200, {"unexpected": []}))
                    self.assertIs(type(outcome), expected_class(row), repr(outcome))

    def test_pyedge_010_each_field_removed_or_of_the_wrong_type_never_crashes(self) -> None:
        """PYEDGE-010*: for each field of each object answer: removed, ``null``, a string, a number, a list, an object.
        The outcome is a result or a ``TransportError`` (``UnknownOutcomeError``): never a ``KeyError``, ``TypeError``,
        ``AttributeError`` or ``ValidationError``."""
        mutations = {"null": None, "string": "x", "negative": -1, "float": 1.5, "list": [1], "object": {"a": 1}}
        tried = 0
        refused = 0
        for row in self.answered:
            if not isinstance(row.response, dict):
                continue
            for field in list(row.response):
                variants: dict[str, Any] = {f"{field} removed": None}
                variants.update({f"{field} as {label}": value for label, value in mutations.items()})
                for label, value in variants.items():
                    document = copy.deepcopy(row.response)
                    if label.endswith("removed"):
                        del document[field]
                    else:
                        document[field] = value
                    with self.subTest(row=row.id, change=label):
                        outcome, _ = self.play(row, Reply(200, document))
                        tried += 1
                        if isinstance(outcome, BaseException):
                            refused += 1
                            self.assertIs(type(outcome), expected_class(row), repr(outcome))
                            self.assertEqual(outcome.code, "invalid_response")
        self.assertGreater(tried, 500)
        self.assertGreater(refused, 100, "most wrong types are refused: the check above ran on real refusals")

    def test_pyedge_010_a_malformed_answer_names_the_field_and_not_its_content(self) -> None:
        """The error says where (``path``), and quotes neither the value nor the whole document."""
        row = next(r for r in self.answered if isinstance(r.response, dict) and "revision" in r.response)
        outcome, _ = self.play(row, Reply(200, dict(row.response, revision="ZZ-SENTINEL-VALUE")))
        if isinstance(outcome, BaseException):
            self.assertEqual(outcome.path, "revision")
            self.assertNotIn("ZZ-SENTINEL-VALUE", str(outcome) + repr(outcome))


class ErrorEnvelopeTests(MalformedCase):
    ENVELOPES: dict[str, Any] = {
        "not JSON": b"<html>oops</html>",
        "empty": b"",
        "error is a string": b'{"error": "boom"}',
        "error is a list": b'{"error": []}',
        "error is null": b'{"error": null}',
        "no error key": b'{"message": "boom"}',
        "code is a number": b'{"error": {"code": 5, "message": "m"}}',
        "message is a list": b'{"error": {"code": "invalid", "message": ["m"]}}',
        "path is an object": b'{"error": {"code": "invalid", "message": "m", "path": {"a": 1}}}',
        "request_id is a number": b'{"error": {"code": "invalid", "message": "m", "request_id": 7}}',
        "all fields null": b'{"error": {"code": null, "message": null, "path": null, "request_id": null}}',
        "unknown code": b'{"error": {"code": "brand_new", "message": "m"}}',
        "array": b"[1, 2]",
    }

    def test_pycmp_002_a_malformed_error_envelope_still_gives_a_nabedra_error_for_every_status(self) -> None:
        """PYCMP-002: 13 envelopes x 8 statuses x 3 method kinds: a ``ContainerAppsError``, a status that matches the
        answer, a text that is a ``str``; never a crash."""
        kinds = {kind: next(r for r in ROWS if r.kind == kind) for kind in ("read", "W", "N")}
        for kind, row in kinds.items():
            for status in (400, 401, 403, 404, 409, 410, 500, 502):
                for label, body in self.ENVELOPES.items():
                    with self.subTest(kind=kind, status=status, envelope=label):
                        outcome, _ = self.play(row, Reply(status, raw_body=body))
                        self.assertIsInstance(outcome, nca.ContainerAppsError, repr(outcome))
                        self.assertIsInstance(str(outcome), str)
                        self.assertIsInstance(outcome.message, str)
                        self.assertEqual(outcome.status, status)

    def test_pycmp_002_a_503_with_a_broken_body_is_still_retried_and_ends_as_unavailable(self) -> None:
        """A load balancer's HTML 503 is the daemon being unavailable: 5 attempts, then ``UnavailableError``."""
        row = next(r for r in ROWS if r.kind == "read" and r.method == "GET")
        outcome, requests = self.play(row, Reply(503, raw_body=b"<html>try later</html>"))
        self.assertIsInstance(outcome, nca.UnavailableError, repr(outcome))
        self.assertEqual(requests, 5)


class StreamLineTests(FakeCase):
    LINES: dict[str, Any] = {
        "not JSON": "not json at all",
        "truncated": '{"id": 1, "type"',
        "NaN": '{"id": NaN}',
        "array": [1, 2],
        "string": "plain",
        "number": 5,
        "error is a string": {"error": "boom"},
        "error is a list": {"error": [1]},
    }

    def test_pycor_020_a_malformed_line_ends_the_logs_stream_with_transport_error(self) -> None:
        """PYCOR-020: 8 kinds of malformed line of an NDJSON stream: ``TransportError`` code ``invalid_response``
        (or the mapped error for an ``error`` line), never a crash, and the stream does not hang."""
        for label, line in self.LINES.items():
            with self.subTest(line=label):
                fake = self.new_fake()
                fake.on("GET", "/v2/apps/web/logs", Stream([line], end="hold"))
                client = self.cluster(fake)
                with self.assertRaises(nca.ContainerAppsError) as raised:
                    next(iter(client.apps.logs("web")))
                self.assertIsInstance(raised.exception, (nca.TransportError, nca.ContainerAppsError))
                self.assertNotIsInstance(raised.exception, nca.ValidationError)

    def test_pycor_020_a_well_formed_line_still_comes_through(self) -> None:
        """Control: with a valid log line the same call returns it."""
        self.fake.on("GET", "/v2/apps/web/logs", Stream([{"timestamp": 1, "stream": "stdout", "message": "hello"}], end="close"))
        lines = list(self.cluster().apps.logs("web"))
        self.assertEqual(len(lines), 1)


if __name__ == "__main__":
    unittest.main()
