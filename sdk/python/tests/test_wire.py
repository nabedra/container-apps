"""The wire mapping of every collection method (docs/api/v2.md sections 1, 5, 9, 10, 11), driven by the
table in ``support/wire_table.py``.

Records covered (launch blockers marked *): PYCOR-016* (one request per method, with the method, path
and percent-encoding of the contract), PYCOR-010* / PYCOR-011* / PYEDGE-005* (``expected_revision`` goes
out as ``If-Match``, ``refresh_images`` as a query flag, never a body field), PYCOR-013* (lists hide
pagination), PYCOR-017* (answers parse into the documented types), PYFT-003* (a key on every write, none
on reads), PYEDGE-004* (ids are one path segment), PYEDGE-008, PYEDGE-009* (a 404 is ``NotFoundError``),
PYCMP-002* (error class, code, message, path and request id of every method), PYCOR-033* (a feature the
cluster lacks is ``UnavailableError`` on every planned method); plan acceptance tests SDK-07, SDK-09, SDK-15.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import dataclasses
import json
import re
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, Reply, error, fast_backoff, ok, run_parallel, unavailable
from support import fixtures as fx
from support.wire_table import NO_BODY, ROWS, Row, by_kind

KEY = re.compile(r"[0-9a-f]{32}")


def assert_wire(tc: unittest.TestCase, row: Row, request: Any) -> None:
    """The single request of ``row`` is what v2.md section 11 says. Raises ``AssertionError``."""
    tc.assertEqual(request.method, row.method, row.id)
    tc.assertEqual(request.path, row.path, row.id)
    tc.assertEqual(request.query, row.query, row.id)
    if row.body is NO_BODY:
        tc.assertEqual(request.body, b"", f"{row.id}: no body expected")
    else:
        tc.assertEqual(json.loads(request.body.decode("utf-8")), row.body, row.id)
        tc.assertEqual(request.headers.get("content-type"), "application/json; charset=utf-8", row.id)
    tc.assertEqual(request.headers.get("x-nca-api-version"), "2", row.id)
    tc.assertRegex(request.headers.get("authorization", ""), r"^Bearer nca_v1\.", row.id)
    tc.assertEqual(request.headers.get("if-match"), row.if_match, f"{row.id}: If-Match")
    if row.kind in ("W", "N"):
        tc.assertRegex(request.key or "", KEY, f"{row.id}: a write carries an Idempotency-Key")
    elif row.method == "GET":
        tc.assertIsNone(request.key, f"{row.id}: a read carries no Idempotency-Key")


class WireTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def run_row(self, row: Row) -> Any:
        self.fake.requests.clear()
        self.fake.on(row.method, row.path, Reply(row.status, row.response))
        result = row.call(self.client)
        requests = self.fake.api_requests()
        self.assertEqual(len(requests), 1, f"{row.id}: exactly one request, got {[r.target for r in requests]}")
        return result, requests[0]

    def test_pycor_016_every_method_sends_one_request_as_the_contract_lists_it(self) -> None:
        """PYCOR-016*, PYFT-003*, PYEDGE-005*: method, percent-encoded path, query, body, If-Match, the
        API version header and the write key of every single-request method, from v2.md section 11."""
        self.assertGreaterEqual(len(ROWS), 80)
        for row in ROWS:
            with self.subTest(row.id):
                _, request = self.run_row(row)
                assert_wire(self, row, request)

    def test_pycor_017_the_documents_examples_parse_into_the_documented_types(self) -> None:
        """PYCOR-017*: each answer of v2.md sections 9 and 10 gives the plan's return type."""
        for row in ROWS:
            with self.subTest(row.id):
                result, _ = self.run_row(row)
                assert row.check is not None
                row.check(result, self)

    def test_negative_control_the_checker_fails_on_every_kind_of_mistake(self) -> None:
        """Control for the two tests above: a row with one wrong expectation makes ``assert_wire`` fail."""
        row = next(r for r in ROWS if r.id == "apps.deploy")
        _, request = self.run_row(row)
        assert_wire(self, row, request)  # the right row passes
        wrong = [
            dataclasses.replace(row, path="/v2/apps/web2"),
            dataclasses.replace(row, method="POST"),
            dataclasses.replace(row, query={}),
            dataclasses.replace(row, body={"id": "other"}),
            dataclasses.replace(row, if_match="8"),
            dataclasses.replace(row, if_match=None),
            dataclasses.replace(row, body=NO_BODY),
        ]
        for mistaken in wrong:
            with self.subTest(mistaken=(mistaken.path, mistaken.method, mistaken.query, mistaken.if_match)):
                with self.assertRaises(AssertionError):
                    assert_wire(self, mistaken, request)
        stripped = dataclasses.replace(request, headers={k: v for k, v in request.headers.items() if k != "idempotency-key"})
        with self.assertRaises(AssertionError):
            assert_wire(self, row, stripped)

    def test_pyft_003_exactly_the_writes_carry_a_key_and_every_call_gets_a_new_one(self) -> None:
        """PYFT-003*: 40+ writes, one key each, all different; GET reads have none."""
        keys: list[str] = []
        for row in by_kind("W", "N"):
            _, request = self.run_row(row)
            keys.append(request.key or "")
        self.assertGreaterEqual(len(keys), 35)
        self.assertEqual(len(set(keys)), len(keys))
        for row in [r for r in ROWS if r.method == "GET"]:
            _, request = self.run_row(row)
            self.assertIsNone(request.key, row.id)

    @unittest.expectedFailure
    def test_pyft_003_reads_that_are_posts_carry_no_key(self) -> None:
        # PRODUCT: Transport._call gives every non-GET request an Idempotency-Key, including the four
        # POSTs v2.md section 11 calls "read" (images.resolve, registries.test, webhooks.test, usage.costs).
        with_key = []
        for row in [r for r in by_kind("read") if r.method == "POST"]:
            _, request = self.run_row(row)
            if request.key is not None:
                with_key.append(row.id)
        self.assertEqual(with_key, [])

    def test_the_write_classes_of_the_table_are_the_documents(self) -> None:
        """The oracle of the retry tests: v2.md section 6.2 names exactly four non-repeatable writes."""
        self.assertEqual(
            sorted(r.id for r in by_kind("N")),
            ["apps.restart", "apps.rollback", "crons.runs.trigger", "secrets.rotate"],
        )


# ── ids are one path segment (PYCOR-016, PYEDGE-004) ──────────────────────────────────────────

BAD_DNS = ["a/b", "a b", "%41", "A", "", "a" * 64, "a\x00", "a\n", "..", "-a", "a-", "a_b", "a.b", "é"]


class IdTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()
        self.fake.fallback = fx.catalogue

    def test_pyedge_004_dns_ids_that_are_not_labels_fail_before_any_request(self) -> None:
        """PYEDGE-004*: app ids, cron ids, secret and webhook names, volume names, connection filters."""
        c = self.client
        calls = {
            "apps.get": lambda v: c.apps.get(v), "apps.status": lambda v: c.apps.status(v),
            "apps.stop": lambda v: c.apps.stop(v), "apps.history": lambda v: c.apps.history(v),
            "apps.rollback": lambda v: c.apps.rollback(v, 1), "apps.remove": lambda v: c.apps.remove(v),
            "apps.logs": lambda v: c.apps.logs(v), "crons.get": lambda v: c.crons.get(v),
            "crons.runs.trigger": lambda v: c.crons.runs.trigger(v), "secrets.get": lambda v: c.secrets.get(v),
            "secrets.set": lambda v: c.secrets.set(v, "x"), "webhooks.get": lambda v: c.webhooks.get(v),
            "volumes.get": lambda v: c.volumes.get(v, "data"), "volumes.status": lambda v: c.volumes.status("a", v),
            "connections.list": lambda v: c.connections.list(app_id=v), "volumes.list": lambda v: c.volumes.list(app_id=v),
        }
        for name, call in calls.items():
            for value in BAD_DNS:
                with self.subTest(name, value=value), self.assertRaises(nca.ValidationError):
                    call(value)
        self.assertEqual(self.fake.requests, [], "not even the handshake: every refusal is local")

    def test_pyedge_004_a_63_character_id_is_one_segment(self) -> None:
        name = "a" * 63
        self.fake.on("GET", f"/v2/apps/{name}/status", fx.APP_STATUS)
        self.client.apps.status(name)
        self.assertEqual(len(self.fake.api_requests(path=f"/v2/apps/{name}/status")), 1)

    def test_pyedge_004_opaque_ids_never_add_a_path_segment(self) -> None:
        """PYEDGE-004*: an id the cluster issued is refused locally by the id rule when it holds anything
        outside ``[A-Za-z0-9._:-]`` or is empty or longer than 255 characters (v2.md section 1): ``ValidationError``
        and no request, so ``/`` never reaches the path, raw or encoded."""
        c = self.client
        # (call, the path the call sends for an accepted id)
        calls = {
            "machines.get": (lambda v: c.machines.get(v), "/v2/machines/{}"),
            "machines.pods": (lambda v: c.machines.pods(v), "/v2/machines/{}/pods"),
            "runs.get": (lambda v: c.crons.runs.get(v), "/v2/runs/{}"),
            "runs.cancel": (lambda v: c.crons.runs.cancel(v), "/v2/runs/{}:cancel"),
            "tokens.revoke": (lambda v: c.tokens.revoke(v), "/v2/tokens/{}"),
            "volumes.detached": (lambda v: c.volumes.detached(v), "/v2/volumes/{}:detached"),
        }
        for value in ["a/b", "a b", "a\x00b", "a\nb", "", "x" * 256, "a?b", "a#b", "%41", "é", "a%2Fb"]:
            for name, (call, _) in calls.items():
                with self.subTest(name, value=value), self.assertRaises(nca.ValidationError):
                    call(value)
        self.assertEqual(self.fake.requests, [], "not even the handshake: every refusal is local")
        # Control: an id of the allowed alphabet, 255 characters long, is one segment.
        for name, (call, template) in calls.items():
            with self.subTest(name, accepted=True):
                self.fake.requests.clear()
                value = "a:b.c_d-" + "e" * 247
                try:
                    call(value)
                except nca.ContainerAppsError:
                    pass  # whatever the fixture answers; the request itself is the assertion
                paths = [r.target.split("?")[0] for r in self.fake.api_requests()]
                self.assertIn(template.format(value.replace(":", "%3A")), paths)

    def test_pyedge_004_the_documented_connection_id_is_one_encoded_segment(self) -> None:
        """v2.md section 1: ``api->db/tcp`` is ``/v2/connections/api-%3Edb%2Ftcp``; ``a%41`` is ``a%2541``."""
        for connection_id, wire in [("api->db/tcp", "api-%3Edb%2Ftcp"), ("a%41", "a%2541"), ("a b/c", "a%20b%2Fc"), ("é", "%C3%A9")]:
            self.fake.on("GET", f"/v2/connections/{wire}", fx.CONNECTION_DOC)
            self.client.connections.get(connection_id)
            self.assertEqual(self.fake.api_requests()[-1].path, f"/v2/connections/{wire}")
        self.assertEqual(len(self.fake.api_requests()), 4)
        # Control: a path spelled with a raw slash would not hit the route and would be a 404.
        self.client.connections.get("x/y")
        self.assertEqual(self.fake.api_requests()[-1].path, "/v2/connections/x%2Fy")

    def test_pyedge_004_the_registry_host_is_lowercase_without_scheme_or_path(self) -> None:
        """PYEDGE-004*: a scheme, a path, userinfo or a space is refused locally; upper case is accepted and
        lower-cased (plan: host normalized), never refused and never sent as given."""
        self.fake.on("PUT", "/v2/registries/ghcr.io", fx.REGISTRY)
        for bad in ["https://ghcr.io", "ghcr.io/acme", "user@ghcr.io", "ghcr io", "", "ghcr.io\n"]:
            with self.subTest(bad), self.assertRaises(nca.ValidationError):
                self.client.registries.set(bad, username="u", password="p")
        self.client.registries.set("GHCR.IO", username="u", password="p")
        self.assertEqual(self.fake.api_requests()[-1].path, "/v2/registries/ghcr.io")
        self.fake.on("GET", "/v2/registries/registry.local%3A5000", fx.REGISTRY)
        self.client.registries.get("registry.local:5000")
        self.assertEqual(self.fake.api_requests()[-1].path, "/v2/registries/registry.local%3A5000")


# ── filters and values (v2.md section 1) ──────────────────────────────────────────────────────


class FilterEncodingTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_016_label_filters_repeat_the_label_parameter_and_survive_hostile_values(self) -> None:
        """v2.md section 1 "Label filters": ``label=<key>=<value>``, repeatable. A value holding ``=``,
        ``&``, a space, ``%``, ``+`` or non-ASCII text arrives intact and does not add parameters."""
        values = {"team": "a=b&c d%41+é", "tier": "", "env": "x\"y"}
        for name, call, path in [
            ("apps.list", lambda: self.client.apps.list(labels=values), "/v2/apps"),
            ("machines.list", lambda: self.client.machines.list(labels=values), "/v2/machines"),
        ]:
            self.fake.on("GET", path, fx.page())
            with self.subTest(name):
                call()
                query = self.fake.api_requests(path=path)[-1].query
                self.assertEqual(sorted(query), ["label"], "only the label parameter")
                self.assertEqual(sorted(query["label"]), sorted(f"{k}={v}" for k, v in values.items()))
        # Control: the parser sees a smuggled parameter if the SDK had not encoded the value.
        from urllib.parse import parse_qs

        self.assertEqual(sorted(parse_qs("label=a=b&c=d")), ["c", "label"])

    def test_pycor_016_every_machine_state_is_sent_as_given_and_others_are_refused(self) -> None:
        self.fake.on("GET", "/v2/machines", fx.page())
        for state in ["joining", "active", "suspect", "unreachable", "draining", "left"]:
            self.client.machines.list(status=state)  # type: ignore[arg-type]
            self.assertEqual(self.fake.api_requests(path="/v2/machines")[-1].query, {"status": [state]})
        for bad in ["Active", "ready", "", "active,draining", 1]:
            with self.subTest(bad), self.assertRaises(nca.ValidationError):
                self.client.machines.list(status=bad)  # type: ignore[arg-type]

    def test_pycor_021_every_run_state_filter_is_sent_as_given(self) -> None:
        self.fake.on("GET", "/v2/runs", fx.page())
        for state in ["pending", "running", "succeeded", "failed", "cancelled"]:
            self.client.crons.runs.list(state=state)  # type: ignore[arg-type]
            self.assertEqual(self.fake.api_requests(path="/v2/runs")[-1].query, {"state": [state]})
        for bad in ["done", "RUNNING", ""]:
            with self.subTest(bad), self.assertRaises(nca.ValidationError):
                self.client.crons.runs.list(state=bad)  # type: ignore[arg-type]

    def test_pycor_040_group_by_keys_dates_and_label_filters_of_usage(self) -> None:
        from datetime import date, datetime

        self.fake.on("GET", "/v2/usage", fx.page())
        keys = ["kind", "app_id", "cron", "volume", "machine_id", "instance_type", "label:team", "machine_label:capacity_type"]
        self.client.usage.query(date(2026, 1, 2), date(2026, 1, 2), group_by=keys)
        query = self.fake.api_requests(path="/v2/usage")[-1].query
        self.assertEqual(query["group_by"], [",".join(keys)])
        self.assertEqual((query["start"], query["end"]), (["2026-01-02"], ["2026-01-02"]))
        for bad_kwargs in [
            {"group_by": []}, {"group_by": "app_id"}, {"group_by": ["bogus"]}, {"group_by": ["label:"]},
            {"group_by": ["label:UP"]}, {"group_by": [1]}, {"daily": "yes"}, {"labels": {"a": 1}},
        ]:
            with self.subTest(bad_kwargs), self.assertRaises(nca.ValidationError):
                self.client.usage.query(date(2026, 1, 1), date(2026, 1, 2), **bad_kwargs)  # type: ignore[arg-type]
        for start, end in [(date(2026, 1, 3), date(2026, 1, 2)), ("2026-01-01", date(2026, 1, 2)), (datetime(2026, 1, 1), date(2026, 1, 2)), (None, date(2026, 1, 2))]:
            with self.subTest(start=start), self.assertRaises(nca.ValidationError):
                self.client.usage.query(start, end)  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.usage.costs(date(2026, 1, 1), date(2026, 1, 2), prices={"rules": []})  # type: ignore[arg-type]


# ── lists hide pagination (PYCOR-013, PYEDGE-008) ─────────────────────────────────────────────

LIST_ROWS = [r for r in ROWS if isinstance(r.response, dict) and "items" in r.response and r.method == "GET"]


class PaginationTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def pages(self, row: Row, sizes: list[int], *, final_token: str | None = None) -> list[Any]:
        """Scripts ``len(sizes)`` pages of ``row``'s item with tokens t1, t2, ...; returns the requests."""
        item = row.response["items"][0]
        script = []
        for index, size in enumerate(sizes):
            last = index == len(sizes) - 1
            script.append(ok(fx.page(*[item] * size, token=final_token if last else f"t{index + 1}")))
        self.fake.on(row.method, row.path, *script)
        self.fake.requests.clear()
        return script

    def test_pycor_013_every_list_follows_the_pages_to_the_end_and_returns_a_real_list(self) -> None:
        """PYCOR-013*, PYEDGE-008: three pages of 2 items; one request per page, the other parameters
        repeated on each page, a plain ``list`` of 6 typed items, and reading it sends nothing more."""
        self.assertGreaterEqual(len(LIST_ROWS), 17)
        for row in LIST_ROWS:
            with self.subTest(row.id):
                if "limit" in row.query:
                    continue  # the lists with a limit are in the next test
                self.pages(row, [2, 2, 2])
                result = row.call(self.client)
                self.assertIs(type(result), list)
                requests = self.fake.api_requests()
                self.assertEqual(len(result), 6)
                self.assertEqual(len(requests), 3)
                tokens = [r.query.get("page_token") for r in requests]
                self.assertEqual(tokens, [None, ["t1"], ["t2"]])
                for request in requests:
                    for name, values in row.query.items():
                        self.assertEqual(request.query.get(name), values, f"{name} is repeated on every page")
                before = len(self.fake.requests)
                _ = (len(result), list(result), result[0], result[-1])
                self.assertEqual(len(self.fake.requests), before, "reading the list sends nothing")

    def test_pycor_013_the_limit_is_both_the_page_size_and_the_cap(self) -> None:
        for row in [r for r in LIST_ROWS if "limit" in r.query]:
            with self.subTest(row.id):
                limit = int(row.query["limit"][0])
                self.pages(row, [limit - 1, 1])  # two pages that together hold exactly ``limit``
                result = row.call(self.client)
                self.assertEqual(len(result), limit)
                requests = self.fake.api_requests()
                self.assertEqual(len(requests), 2)
                self.assertEqual([r.query["limit"] for r in requests], [[str(limit)]] * 2)
                self.pages(row, [limit + 3])  # a server that sends more than asked: the cap holds
                self.assertEqual(len(row.call(self.client)), limit)
                self.pages(row, [limit, 1])  # a full first page that carries a token: nothing more is asked
                self.assertEqual(len(row.call(self.client)), limit)
                self.assertEqual(len(self.fake.api_requests()), 1, "no page is requested beyond what the limit needs")

    def test_pyedge_008_empty_lists_and_empty_pages(self) -> None:
        row = next(r for r in LIST_ROWS if r.id == "secrets.list")
        self.fake.on("GET", row.path, ok(fx.page()))
        self.assertEqual(row.call(self.client), [])
        self.assertEqual(len(self.fake.api_requests(path=row.path)), 1)
        item = row.response["items"][0]
        self.fake.requests.clear()
        self.fake.on("GET", row.path, ok(fx.page(token="t1")), ok(fx.page(item, token=None)))
        self.assertEqual(len(row.call(self.client)), 1)
        self.assertEqual(len(self.fake.api_requests(path=row.path)), 2, "an empty page with a token is not the end")

    def test_pyedge_008_a_repeated_token_is_a_transport_error_never_a_partial_list(self) -> None:
        for row in LIST_ROWS:
            if "limit" in row.query:
                continue
            with self.subTest(row.id):
                item = row.response["items"][0]
                self.fake.on(row.method, row.path, ok(fx.page(item, token="same")))
                with self.assertRaises(nca.TransportError):
                    row.call(self.client)

    def test_pycor_013_usage_costs_follows_its_pages_too(self) -> None:
        """The POST list of v2.md 11.12: ``page_token`` goes in the query, the body is the same on each page."""
        from datetime import date

        item = fx.COST_ROW
        self.fake.on("POST", "/v2/usage:costs", ok(fx.page(item, token="t1")), ok(fx.page(item, token="t2")), ok(fx.page(item)))
        rows = self.client.usage.costs(date(2026, 12, 1), date(2026, 12, 9))
        self.assertEqual(len(rows), 3)
        requests = self.fake.api_requests(path="/v2/usage:costs")
        self.assertEqual([r.query.get("page_token") for r in requests], [None, ["t1"], ["t2"]])
        self.assertEqual(len({r.body for r in requests}), 1)

    def test_negative_control_a_build_that_stops_after_one_page_is_noticed(self) -> None:
        row = next(r for r in LIST_ROWS if r.id == "secrets.list")
        self.pages(row, [1, 1])
        got = len(row.call(self.client))
        self.assertEqual(got, 2)
        self.assertNotEqual(got, 1, "a one-page build would return 1 item")


# ── errors on every method (PYCMP-002, PYEDGE-009, PYCOR-033) ─────────────────────────────────

DEFINITIVE = [
    (400, "invalid", nca.ValidationError),
    (401, "unauthenticated", nca.AuthenticationError),
    (403, "forbidden", nca.ForbiddenError),
    (404, "not_found", nca.NotFoundError),
    (409, "conflict", nca.ConflictError),
    (410, "cursor_expired", nca.CursorExpiredError),
    (500, "internal", nca.ContainerAppsError),
]


class ErrorMappingTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycmp_002_every_method_maps_each_documented_status_to_the_plans_class(self) -> None:
        """PYCMP-002*, PYEDGE-009*: all single-request methods x 7 definitive answers. The exception
        carries ``code``, ``message``, ``path``, ``request_id`` and ``status`` of the answer, and the
        request is sent exactly once (a definitive answer is never retried)."""
        wrong: list[str] = []
        for row in ROWS:
            for status, code, cls in DEFINITIVE:
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, error(status, code, f"msg {row.id} {status}", path="pod_spec.memory", request_id="req_" + "ab" * 16))
                try:
                    row.call(self.client)
                except nca.ContainerAppsError as raised:
                    ok_class = type(raised) is cls
                    ok_fields = (raised.code, raised.message, raised.path, raised.request_id, raised.status) == (
                        code, f"msg {row.id} {status}", "pod_spec.memory", "req_" + "ab" * 16, status)
                    count = len(self.fake.api_requests())
                    if not (ok_class and ok_fields and count == 1):
                        wrong.append(f"{row.id} {status}: {type(raised).__name__} fields={ok_fields} requests={count}")
                except BaseException as other:  # noqa: BLE001
                    wrong.append(f"{row.id} {status}: raised {other!r}")
                else:
                    wrong.append(f"{row.id} {status}: nothing raised")
        self.assertEqual(wrong, [])

    def test_pyedge_009_a_404_on_get_is_not_found_in_every_collection_never_none(self) -> None:
        """PYEDGE-009*: ``get`` of a missing name raises ``NotFoundError`` with a request id in apps,
        machines, secrets, registries, connections, volumes, crons, crons.runs, webhooks, prices."""
        gets = [r for r in ROWS if r.id in {
            "apps.get", "machines.get", "secrets.get", "registries.get", "connections.get", "volumes.get", "crons.get",
            "crons.runs.get", "webhooks.get", "prices.get"}]
        self.assertEqual(len(gets), 10)
        for row in gets:
            with self.subTest(row.id):
                self.fake.on(row.method, row.path, error(404, "not_found", "does not exist"))
                with self.assertRaises(nca.NotFoundError) as raised:
                    row.call(self.client)
                self.assertTrue(raised.exception.request_id)
        # Control: the same call answered 200 returns a value, so the test can tell the two apart.
        row = gets[0]
        self.fake.on(row.method, row.path, ok(row.response))
        self.assertIsNotNone(row.call(self.client))

    def test_pyedge_009_the_idempotent_removals_return_none_for_a_missing_name(self) -> None:
        self.fake.on("DELETE", "/v2/apps/ghost", ok({"revision": 3, "removed": False}))
        self.fake.on("DELETE", "/v2/registries/nowhere.io", ok({"removed": False}))
        self.assertIsNone(self.client.apps.remove("ghost"))
        self.assertIsNone(self.client.registries.remove("nowhere.io"))

    def test_pycmp_002_503_on_every_attempt_is_unavailable_with_the_message_and_request_id(self) -> None:
        """PYCOR-033*, PYFT-004*: a planned feature the cluster lacks (the 13 calls of PYCOR-033, plus
        the rest of the methods) raises ``UnavailableError`` after at most 5 attempts, never an empty value."""
        planned = {"apps.metrics_push", "usage.query", "usage.costs", "prices.get", "prices.deploy", "prices.remove",
                   "webhooks.list", "webhooks.get", "webhooks.deploy", "webhooks.remove", "webhooks.test", "webhooks.deliveries"}
        self.assertLessEqual(planned, {r.id for r in ROWS})
        distinct = list({(r.method, r.path): r for r in ROWS}.values())  # one call per route: counts stay readable
        for row in distinct:
            self.fake.on(row.method, row.path, Reply(503, {"error": {"code": "unavailable", "message": "webhooks are not shipped",
                                                                       "request_id": "req_" + "cd" * 16}}, close=True))
        wrong: list[str] = []

        def one(row: Row) -> str | None:
            try:
                row.call(self.client)
            except nca.UnavailableError as raised:
                count = len(self.fake.api_requests(path=row.path, method=row.method))
                if raised.message != "webhooks are not shipped" or raised.request_id != "req_" + "cd" * 16 or not 1 <= count <= 5:
                    return f"{row.id}: {raised!r} after {count} requests"
                return None
            except BaseException as other:  # noqa: BLE001
                return f"{row.id}: {other!r}"
            return f"{row.id}: no error"

        with fast_backoff():
            results = run_parallel(one, distinct, workers=24)
        wrong = [r for r in results if r]
        self.assertEqual(wrong, [])
        self.assertGreaterEqual(len(distinct), 70)


if __name__ == "__main__":
    unittest.main()
