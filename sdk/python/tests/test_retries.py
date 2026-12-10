"""Retries, idempotency and the class of the error that ends a call, for every collection method.

Records covered (launch blockers marked *): PYFT-003* (a write's key is stable across its retries and new
per call), PYFT-004* (resent only when safe, at most 5 attempts), PYFT-011* (the class that follows what is
known: ``UnavailableError``, ``UnknownOutcomeError`` for the four non-repeatable writes, else
``TransportError``), PYFT-013* (a lost answer yields one effect and the original result), PYCOR-032*
(``tokens.create`` and ``machines.invite``: create, then confirm, never two tokens), PYCOR-033* (unavailable
features), PYCMP-001 (the class table); plan acceptance SDK-05, SDK-06, SDK-14.

Part one runs every distinct method of ``support/wire_table.py`` through the same scripted faults; part two
uses the stateful model of the daemon (``support/daemon.py``) to count real effects.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import re
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import Drop, FakeCase, FakeDaemon, Reply, error, fast_backoff, ok, unavailable, unknown_outcome
from support.wire_table import ROWS, Row, by_kind

NON_REPEATABLE = {"apps.restart", "apps.rollback", "secrets.rotate", "crons.runs.trigger"}


def distinct() -> list[Row]:
    seen: set[tuple[str, str]] = set()
    rows = []
    for row in ROWS:
        if (row.method, row.path) not in seen:
            seen.add((row.method, row.path))
            rows.append(row)
    return rows


def expected_after_all_drops(row: Row) -> type[Exception]:
    return nca.UnknownOutcomeError if row.kind == "N" else nca.TransportError


class MatrixCase(FakeCase):
    """Every distinct method against one scripted fault, on a fresh client per method."""

    def attempt(self, row: Row, *script: Any) -> tuple[Any, list[Any]]:
        client = self.cluster()
        self.fake.requests.clear()
        self.fake.on(row.method, row.path, *script)
        try:
            result: Any = row.call(client)
        except Exception as caught:  # noqa: BLE001 - the caller classifies it
            result = caught
        return result, self.fake.api_requests()


class RetryMatrixTests(MatrixCase):
    def test_pyft_011_the_four_non_repeatable_writes_are_exactly_those_the_contract_names(self) -> None:
        """PYFT-011*: ``apps.restart``, ``apps.rollback``, ``secrets.rotate``, ``crons.runs.trigger`` and no other method."""
        self.assertEqual({row.id for row in by_kind("N")}, NON_REPEATABLE)
        self.assertGreaterEqual(len(by_kind("W")), 30)
        self.assertGreaterEqual(len(by_kind("read")), 30)

    def test_pyft_004_a_lost_connection_once_is_repaired_with_the_same_key(self) -> None:
        """PYFT-004*, PYFT-003*, PYFT-005*: one dropped answer, then success: the call returns the answer; a write's
        two copies carry one key; a read carries none."""
        rows = distinct()
        self.assertGreaterEqual(len(rows), 70)
        for row in rows:
            with self.subTest(row.id), fast_backoff():
                result, requests = self.attempt(row, Drop(), Reply(row.status, row.response))
                self.assertNotIsInstance(result, Exception, row.id)
                self.assertEqual(len(requests), 2, [r.target for r in requests])
                if row.kind in ("W", "N"):
                    self.assertTrue(requests[0].key and requests[0].key == requests[1].key, row.id)
                assert row.check is not None
                row.check(result, self)

    def test_pyft_011_every_attempt_lost_gives_the_class_that_follows_what_is_known(self) -> None:
        """PYFT-011*, PYFT-004*: after all attempts lost, ``UnknownOutcomeError`` for the four non-repeatable writes
        and ``TransportError`` for every other method (a read never an unknown outcome); 2 to 5 requests."""
        for row in distinct():
            with self.subTest(row.id), fast_backoff():
                result, requests = self.attempt(row, Drop())
                want = expected_after_all_drops(row)
                self.assertIs(type(result), want, f"{row.id}: {result!r}")
                self.assertTrue(2 <= len(requests) <= 5, f"{row.id}: {len(requests)} requests")
                if row.kind in ("W", "N"):
                    self.assertEqual(len({r.key for r in requests}), 1, "every resend keeps the key")

    def test_pyft_011_every_attempt_unavailable_gives_unavailable_error_for_every_kind(self) -> None:
        """PYFT-011*, PYCOR-033*: five ``503`` answers: ``UnavailableError`` with the answer's message and request id,
        5 attempts, also for the non-repeatable writes (the request was never proposed)."""
        for row in distinct():
            with self.subTest(row.id), fast_backoff():
                result, requests = self.attempt(row, unavailable("not supported by this cluster", request_id="req_feature"))
                self.assertIs(type(result), nca.UnavailableError, f"{row.id}: {result!r}")
                self.assertEqual(result.message, "not supported by this cluster")
                self.assertEqual(result.request_id, "req_feature")
                self.assertEqual(result.code, "unavailable")
                self.assertEqual(len(requests), 5, row.id)

    def test_pyft_011_every_attempt_unknown_outcome_answered_by_the_server(self) -> None:
        """PYFT-011*: ``504 unknown_outcome`` on every attempt: ``UnknownOutcomeError`` for the four, ``TransportError`` otherwise."""
        for row in distinct():
            with self.subTest(row.id), fast_backoff():
                result, requests = self.attempt(row, unknown_outcome())
                self.assertIs(type(result), expected_after_all_drops(row), f"{row.id}: {result!r}")
                self.assertEqual(len(requests), 5, row.id)

    def test_pyft_011_a_mix_of_unavailable_and_dropped_answers_is_not_unavailable(self) -> None:
        """PYFT-011*: ``UnavailableError`` only when *every* attempt was answered ``unavailable``."""
        for row in [r for r in distinct() if r.id in {"apps.restart", "apps.stop", "apps.get", "secrets.rotate"}]:
            with self.subTest(row.id), fast_backoff():
                result, _ = self.attempt(row, unavailable(), unavailable(), Drop(), unavailable(), unavailable())
                self.assertIs(type(result), expected_after_all_drops(row), f"{row.id}: {result!r}")

    def test_pyft_004_a_definite_answer_is_never_resent(self) -> None:
        """PYFT-004*: ``invalid``, ``conflict``, ``forbidden``, ``unauthenticated``, ``not_found`` and ``incompatible_api``
        end the call after exactly 1 request, with the class of the table and the answer's code, message, path, request id."""
        cases = [
            (400, "invalid", nca.ValidationError), (409, "conflict", nca.ConflictError), (403, "forbidden", nca.ForbiddenError),
            (401, "unauthenticated", nca.AuthenticationError), (404, "not_found", nca.NotFoundError),
        ]
        for row in distinct():
            for status, code, cls in cases:
                with self.subTest(f"{row.id} {code}"), fast_backoff():
                    if status == 401:
                        continue  # the fake rejects before routing for 401: covered by test_transport
                    result, requests = self.attempt(row, error(status, code, f"{code} here", path="x.y", request_id="req_abc"))
                    self.assertIs(type(result), cls, f"{row.id}: {result!r}")
                    self.assertEqual((result.code, result.message, result.path, result.request_id, result.status),
                                     (code, f"{code} here", "x.y", "req_abc", status))
                    self.assertEqual(len(requests), 1)

    def test_pyft_004_incompatible_api_is_final_and_unavailable(self) -> None:
        for row in [r for r in distinct() if r.id in {"apps.get", "apps.stop", "secrets.rotate", "usage.query"}]:
            with self.subTest(row.id), fast_backoff():
                result, requests = self.attempt(row, error(400, "incompatible_api", "speaks 3"))
                self.assertIsInstance(result, nca.UnavailableError)
                self.assertEqual(len(requests), 1)

    def test_pyft_011_when_no_attempt_reached_the_daemon_it_is_transport_error_even_for_non_repeatable_writes(self) -> None:
        """PYFT-011*: connection refused before the handshake on every attempt: ``TransportError`` for all kinds, 0 requests."""
        for row in [r for r in distinct() if r.kind == "N" or r.id in {"apps.get", "apps.stop", "secrets.set", "apps.deploy"}]:
            with self.subTest(row.id), fast_backoff():
                client = self.cluster()
                self.fake.requests.clear()
                self.fake.on(row.method, row.path, Reply(row.status, row.response))
                self.fake.plan_connections(*([True] * 12))
                try:
                    row.call(client)
                except Exception as caught:  # noqa: BLE001
                    result: Any = caught
                else:
                    self.fail(f"{row.id}: no error")
                self.assertIs(type(result), nca.TransportError, f"{row.id}: {result!r}")
                self.assertEqual(self.fake.api_requests(), [])
                self.fake.plan_connections()

    def test_pyft_003_two_calls_never_share_a_key_even_with_the_same_arguments(self) -> None:
        """PYFT-003*: 14 write methods called twice: 28 distinct keys."""
        names = ["apps.deploy", "apps.remove", "apps.rollback", "apps.restart", "apps.stop", "secrets.set", "secrets.rotate",
                 "crons.runs.trigger", "crons.pause", "registries.set", "connections.deploy", "machines.label", "machines.remove",
                 "webhooks.deploy"]
        rows = {r.id: r for r in ROWS}
        keys: list[str] = []
        for name in names:
            row = rows[name]
            self.assertIn(row.kind, ("W", "N"), name)
            client = self.cluster()
            self.fake.on(row.method, row.path, Reply(row.status, row.response))
            row.call(client)
            row.call(client)
            sent = [r for r in self.fake.api_requests(method=row.method, path=row.path)]
            self.assertEqual(len(sent), 2, name)
            keys.extend(r.key for r in sent)
            self.fake.requests.clear()
        self.assertEqual(len(keys), 28)
        self.assertEqual(len(set(keys)), 28)
        for key in keys:
            self.assertRegex(key, r"^[0-9a-f]{32}$")

    def test_pyft_003_keys_are_never_visible_to_the_caller(self) -> None:
        """PYFT-003*: not in a result's repr, not in an exception's text."""
        from support import exception_text

        row = next(r for r in ROWS if r.id == "apps.deploy")
        client = self.cluster()
        self.fake.on(row.method, row.path, Reply(row.status, row.response))
        result = row.call(client)
        key = self.fake.api_requests()[-1].key
        self.assertTrue(key)
        self.assertNotIn(key, repr(result))
        self.fake.on(row.method, row.path, unknown_outcome("lost"))
        with fast_backoff():
            with self.assertRaises(nca.TransportError) as caught:
                row.call(client)
        self.assertNotIn(self.fake.api_requests()[-1].key, exception_text(caught.exception))

    def test_negative_control_the_matrix_distinguishes_a_read_from_a_non_repeatable_write(self) -> None:
        """The classes asserted above differ between kinds, so a transport that ignored ``write=`` would fail them."""
        classes = {expected_after_all_drops(r) for r in ROWS}
        self.assertEqual(classes, {nca.UnknownOutcomeError, nca.TransportError})


# ── a stateful daemon: the effects, not only the requests ─────────────────────────────────────


def app(app_id: str = "web", image: str = "nginx:1") -> nca.App:
    return nca.App(id=app_id, pod_spec=nca.PodSpec(image=image))


class EffectCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    def attempts(self, method: str, pattern: str) -> list[Any]:
        return [r for r in self.fake.api_requests(method=method) if re.fullmatch(pattern, r.path)]


class LostAnswerTests(EffectCase):
    def test_pyft_013_a_deploy_whose_answer_is_lost_once_yields_one_revision_and_the_original_receipt(self) -> None:
        """PYFT-013*: the SDK resends with the same key; the daemon replays; one revision; the receipt is the original."""
        self.daemon.lose_answers("PUT", r"/v2/apps/web", 1)
        with fast_backoff():
            deployment = self.client.apps.deploy(app())
        self.assertEqual(self.daemon.effects["revision"], 1)
        self.assertEqual(self.daemon.replays, 1)
        sent = self.attempts("PUT", "/v2/apps/web")
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0].key, sent[1].key)
        self.assertEqual(deployment.action, "created", "the replayed answer, not an `unchanged` from applying twice")
        self.assertEqual(len(deployment.changes), 1)

    def test_pyft_013_without_the_key_the_second_copy_would_be_unchanged(self) -> None:
        """Negative control: the model really would answer ``unchanged`` to a resend that had no stored receipt."""
        first = self.client.apps.deploy(app())
        again = self.client.apps.deploy(app())
        self.assertEqual((first.action, again.action), ("created", "unchanged"))

    def test_pyft_013_a_batch_whose_answer_is_lost_every_time_is_transport_error_with_one_effect(self) -> None:
        self.daemon.lose_answers("POST", r"/v2/apps:deploy", 5)
        with fast_backoff():
            with self.assertRaises(nca.TransportError) as caught:
                self.client.deploy(app("a"), app("b"))
        self.assertIs(type(caught.exception), nca.TransportError)
        self.assertEqual(self.daemon.effects["revision"], 1)
        self.assertEqual(sorted(self.daemon.apps), ["a", "b"])
        # "calling a repeatable write again changes nothing further"
        self.assertEqual(self.client.deploy(app("a"), app("b")).action, "unchanged")
        self.assertEqual(self.daemon.effects["revision"], 1)

    def test_pyft_013_restart_lost_once_restarts_once_and_returns_the_original(self) -> None:
        self.client.apps.deploy(app())
        self.daemon.lose_answers("POST", r"/v2/apps/web:restart", 1)
        with fast_backoff():
            deployment = self.client.apps.restart("web")
        self.assertEqual(deployment.action, "restarted")
        self.assertEqual(self.daemon.effects["rollout"], 1)
        self.assertEqual(self.daemon.apps["web"]["generation"], 2)
        self.assertEqual(self.daemon.replays, 1)

    def test_pyft_013_restart_lost_every_time_is_unknown_outcome_with_one_effect(self) -> None:
        """PYFT-011*, PYFT-013*: the caller learns it may have happened; it did, exactly once."""
        self.client.apps.deploy(app())
        self.daemon.lose_answers("POST", r"/v2/apps/web:restart", 5)
        with fast_backoff():
            with self.assertRaises(nca.UnknownOutcomeError):
                self.client.apps.restart("web")
        self.assertEqual(self.daemon.effects["rollout"], 1)
        self.assertEqual(self.daemon.apps["web"]["generation"], 2)
        # The next call by the caller is a new write with a new key: a second rollout, as documented.
        self.client.apps.restart("web")
        self.assertEqual(self.daemon.apps["web"]["generation"], 3)

    def test_pyft_013_rollback_lost_once_rolls_back_once(self) -> None:
        first = self.client.apps.deploy(app("web", "nginx:1"))
        self.client.apps.deploy(app("web", "nginx:2"))
        wanted = first.revision
        self.daemon.lose_answers("POST", r"/v2/apps/web:rollback", 1)
        with fast_backoff():
            deployment = self.client.apps.rollback("web", wanted)
        self.assertEqual(self.daemon.effects["rollout"], 1)
        self.assertEqual(self.daemon.apps["web"]["spec"]["pod_spec"]["image"], "nginx:1")
        self.assertEqual(deployment.action, "updated")
        self.assertEqual(self.daemon.replays, 1)

    def test_pyft_013_rollback_lost_every_time_is_unknown_outcome_with_one_effect(self) -> None:
        first = self.client.apps.deploy(app("web", "nginx:1"))
        self.client.apps.deploy(app("web", "nginx:2"))
        self.daemon.lose_answers("POST", r"/v2/apps/web:rollback", 5)
        with fast_backoff():
            with self.assertRaises(nca.UnknownOutcomeError):
                self.client.apps.rollback("web", first.revision)
        self.assertEqual(self.daemon.effects["rollout"], 1)

    def test_pyft_013_rotate_lost_once_rotates_once_and_returns_the_original_version(self) -> None:
        self.client.secrets.set("db-password", "first-value")
        self.daemon.lose_answers("POST", r"/v2/secrets/db-password:rotate", 1)
        with fast_backoff():
            info = self.client.secrets.rotate("db-password", "second-value")
        self.assertEqual(info.version, 2)
        self.assertEqual(self.daemon.secrets["db-password"]["version"], 2)
        self.assertEqual(self.daemon.replays, 1)

    def test_pyft_013_rotate_lost_every_time_is_unknown_outcome_without_the_value_in_the_error(self) -> None:
        from support import exception_text

        self.client.secrets.set("db-password", "first-value")
        self.daemon.lose_answers("POST", r"/v2/secrets/db-password:rotate", 5)
        with fast_backoff():
            with self.assertRaises(nca.UnknownOutcomeError) as caught:
                self.client.secrets.rotate("db-password", "SUPER-SECRET-VALUE-9")
        self.assertNotIn("SUPER-SECRET-VALUE-9", exception_text(caught.exception))
        self.assertEqual(self.daemon.secrets["db-password"]["version"], 2)

    def test_pyft_013_trigger_lost_once_makes_exactly_one_run_and_returns_it(self) -> None:
        self.client.crons.deploy(nca.Cron("nightly", pod_spec=nca.PodSpec(image="job:1"), schedule=None))
        self.daemon.lose_answers("POST", r"/v2/crons/nightly/runs", 1)
        with fast_backoff():
            run = self.client.crons.runs.trigger("nightly")
        self.assertEqual(self.daemon.effects["run"], 1)
        self.assertEqual([r["id"] for r in self.daemon.runs], [run.id])
        self.assertEqual(self.client.crons.runs.get(run.id).id, run.id)
        self.assertEqual(self.daemon.replays, 1)

    def test_pyft_013_trigger_lost_every_time_is_unknown_outcome_and_one_run_exists(self) -> None:
        """PYFT-011*: the SDK must not start a second run to find out; the caller lists the runs."""
        self.client.crons.deploy(nca.Cron("nightly", pod_spec=nca.PodSpec(image="job:1"), schedule=None))
        self.daemon.lose_answers("POST", r"/v2/crons/nightly/runs", 5)
        with fast_backoff():
            with self.assertRaises(nca.UnknownOutcomeError):
                self.client.crons.runs.trigger("nightly")
        self.assertEqual(self.daemon.effects["run"], 1)
        self.assertEqual(len(self.client.crons.runs.list("nightly")), 1)

    def test_pyft_013_repeatable_secret_set_lost_once_is_one_version(self) -> None:
        self.daemon.lose_answers("PUT", r"/v2/secrets/api-key", 1)
        with fast_backoff():
            info = self.client.secrets.set("api-key", "v")
        self.assertEqual(info.version, 1)
        self.assertEqual(self.daemon.effects["secret_version"], 1)


class TokenIssuanceTests(EffectCase):
    """PYCOR-032*: create inactive, confirm only after the value arrived, never two tokens."""

    def test_pycor_032_a_token_is_created_then_confirmed_in_that_order_and_only_then_returned(self) -> None:
        token = self.client.tokens.create(scope="read")
        requests = self.fake.api_requests()
        self.assertEqual([(r.method, r.path) for r in requests], [("POST", "/v2/tokens"), ("POST", f"/v2/tokens/{token.id}:confirm")])
        self.assertNotEqual(requests[0].key, requests[1].key, "each of the two requests has its own key")
        self.assertTrue(token.value and token.value.startswith("nca_v1."))
        self.assertEqual([t["id"] for t in self.daemon.active_tokens()], [token.id])
        self.assertEqual(self.daemon.effects["token"], 1)

    def test_pycor_032_an_invite_is_created_then_confirmed(self) -> None:
        token = self.client.machines.invite(role="worker", labels={"zone": "a"})
        requests = self.fake.api_requests()
        self.assertEqual([(r.method, r.path) for r in requests], [("POST", "/v2/machines:invite"), ("POST", f"/v2/tokens/{token.id}:confirm")])
        self.assertEqual(token.scope, "join-as-worker")
        self.assertIsNotNone(token.bootstrap)
        self.assertEqual(self.daemon.effects["token"], 1)
        self.assertEqual(len(self.daemon.active_tokens()), 1)

    def test_pycor_032_a_lost_create_answer_is_retried_with_its_key_and_mints_one_token(self) -> None:
        """PYCOR-032*, PYFT-013*: the daemon deduplicates the resend and returns the original issuance."""
        self.daemon.lose_answers("POST", r"/v2/tokens", 1)
        with fast_backoff():
            token = self.client.tokens.create(scope="admin")
        self.assertEqual(self.daemon.effects["token"], 1)
        self.assertEqual([t["id"] for t in self.daemon.active_tokens()], [token.id])
        creates = self.attempts("POST", "/v2/tokens")
        self.assertEqual(len(creates), 2)
        self.assertEqual(creates[0].key, creates[1].key)

    def test_pycor_032_a_lost_invite_answer_mints_one_token(self) -> None:
        self.daemon.lose_answers("POST", r"/v2/machines:invite", 2)
        with fast_backoff():
            token = self.client.machines.invite()
        self.assertEqual(self.daemon.effects["token"], 1)
        self.assertEqual([t["id"] for t in self.daemon.active_tokens()], [token.id])

    def test_pycor_032_a_create_whose_answer_never_arrives_sends_no_confirm_and_is_transport_error(self) -> None:
        """PYCOR-032*: ``TransportError`` (never ``UnknownOutcomeError``); no confirm; the token stays inactive; calling again is safe."""
        self.daemon.lose_answers("POST", r"/v2/tokens", 5)
        with fast_backoff():
            with self.assertRaises(nca.TransportError) as caught:
                self.client.tokens.create(scope="read")
        self.assertIs(type(caught.exception), nca.TransportError)
        self.assertEqual(self.attempts("POST", r"/v2/tokens/[^/]+:confirm"), [])
        self.assertEqual(self.daemon.active_tokens(), [])
        again = self.client.tokens.create(scope="read")
        self.assertEqual([t["id"] for t in self.daemon.active_tokens()], [again.id])

    def test_pycor_032_a_lost_confirm_answer_is_retried_and_the_token_is_returned(self) -> None:
        self.daemon.lose_answers("POST", r"/v2/tokens/[^/]+:confirm", 1)
        with fast_backoff():
            token = self.client.tokens.create(scope="infrastructure")
        self.assertEqual([t["id"] for t in self.daemon.active_tokens()], [token.id])
        self.assertEqual(self.daemon.effects["token"], 1)

    def test_pycor_032_a_confirm_that_fails_raises_without_the_token_value_or_script(self) -> None:
        """PYCOR-032*, PYFT-011: the error of the confirm step carries neither the value nor the bootstrap script,
        even when the daemon's own message quotes them."""
        from support import exception_text

        daemon_handle = self.fake.fallback

        def handle(request: Any) -> Any:
            if request.path.endswith(":confirm"):
                token = next(iter(self.daemon.tokens.values()))
                return error(409, "conflict", f"cannot confirm {token['value']} ({token['bootstrap']})")
            return daemon_handle(request)

        self.fake.fallback = handle
        with self.assertRaises(nca.ConflictError) as caught:
            self.client.machines.invite()
        token = next(iter(self.daemon.tokens.values()))
        text = exception_text(caught.exception)
        self.assertNotIn(token["value"], text)
        self.assertNotIn(token["bootstrap"], text)
        self.assertIn("***", text, "control: the message was kept and only the secret masked")
        self.assertEqual(self.daemon.active_tokens(), [])


class UnsupportedFeatureTests(MatrixCase):
    def test_pycor_033_each_planned_feature_raises_unavailable_error_after_at_most_five_attempts(self) -> None:
        """PYCOR-033*: the 12 calls of the record that are single requests (``App(scale=Autoscale)`` is a deploy)."""
        wanted = {"apps.metrics_push", "usage.query", "usage.costs", "prices.get", "prices.deploy", "prices.remove", "webhooks.list",
                  "webhooks.get", "webhooks.deploy", "webhooks.remove", "webhooks.test", "webhooks.deliveries"}
        rows = [r for r in distinct() if r.id in wanted]
        self.assertEqual({r.id for r in rows}, wanted)
        for row in rows:
            with self.subTest(row.id), fast_backoff():
                result, requests = self.attempt(row, unavailable("this cluster does not support webhooks", request_id="req_unsup"))
                self.assertIs(type(result), nca.UnavailableError)
                self.assertEqual(result.request_id, "req_unsup")
                self.assertLessEqual(len(requests), 5)

    def test_pycor_033_an_autoscaled_deploy_is_sent_and_its_refusal_is_unavailable(self) -> None:
        scaled = nca.App("web", pod_spec=nca.PodSpec(image="nginx"), scale=nca.Autoscale(min=1, max=3))
        client = self.cluster()
        self.fake.on("PUT", "/v2/apps/web", unavailable("autoscaling is not supported"))
        with fast_backoff():
            with self.assertRaises(nca.UnavailableError):
                client.apps.deploy(scaled)
        sent = self.fake.api_requests()
        self.assertEqual(len(sent), 5)
        self.assertEqual(sent[0].json()["scale"]["max"], 3, "the declaration was not dropped")

    def test_pycor_033_the_same_endpoint_answering_normally_lets_each_call_work(self) -> None:
        for row in distinct():
            if row.id in {"usage.query", "prices.get", "webhooks.list"}:
                with self.subTest(row.id):
                    result, requests = self.attempt(row, Reply(row.status, row.response))
                    self.assertNotIsInstance(result, Exception)
                    self.assertEqual(len(requests), 1)


if __name__ == "__main__":
    unittest.main()
