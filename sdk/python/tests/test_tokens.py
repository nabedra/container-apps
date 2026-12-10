"""``cluster.tokens``: local validation, the issuance bodies and the one-time value.

Records covered (launch blockers marked *): PYCOR-032* (scopes, local refusals, ``Token`` fields, ``list``
hides ``value`` and ``bootstrap``), PYCMP-003 (a token value is never in a repr, an error or a log record),
PYEDGE-003 (opaque ids), PYFT-003*; plan acceptance SDK-14.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import logging
import unittest

import nabedra_container_apps as nca
from support import FakeCase, FakeDaemon, error, exception_text, fast_backoff
from support import fixtures as fx

SCOPES = ["admin", "read", "infrastructure", "join-as-worker", "join-as-controller"]


class TokenTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    def create_body(self) -> dict:
        return self.fake.api_requests(path="/v2/tokens")[0].json()

    def test_pycor_032_every_scope_issues_and_sends_the_documented_body(self) -> None:
        """PYCOR-032*: the body is ``{"scope", "expires_in", "max_uses", "labels"}`` with nulls for what was not given."""
        for scope in SCOPES:
            with self.subTest(scope):
                self.fake.requests.clear()
                token = self.client.tokens.create(scope=scope)  # type: ignore[arg-type]
                self.assertEqual(token.scope, scope)
                self.assertEqual(self.create_body(), {"scope": scope, "expires_in": None, "max_uses": None, "labels": None})
                self.assertTrue(token.value)
                self.assertEqual(token.bootstrap is not None, scope.startswith("join-"))

    def test_pycor_032_expiry_uses_and_labels_are_sent_as_given(self) -> None:
        self.client.tokens.create(scope="join-as-worker", expires_in="30m", max_uses=4, labels={"zone": "a"})
        self.assertEqual(self.create_body(), {"scope": "join-as-worker", "expires_in": 1800000, "max_uses": 4, "labels": {"zone": "a"}})
        self.fake.requests.clear()
        self.client.tokens.create(scope="read", expires_in="1m")
        self.assertEqual(self.create_body()["expires_in"], 60000)

    def test_pycor_032_what_the_plan_refuses_locally_never_reaches_the_wire(self) -> None:
        cases = [
            ({"scope": "join"}, "scope"), ({"scope": "join-control-plane"}, "scope"), ({"scope": ""}, "scope"), ({"scope": None}, "scope"),
            ({"scope": "Admin"}, "scope"),
            ({"scope": "read", "max_uses": 1}, "max_uses"), ({"scope": "admin", "max_uses": 3}, "max_uses"),
            ({"scope": "join-as-worker", "max_uses": 0}, "max_uses"), ({"scope": "join-as-worker", "max_uses": -2}, "max_uses"),
            ({"scope": "join-as-worker", "max_uses": True}, "max_uses"), ({"scope": "join-as-worker", "max_uses": 2.0}, "max_uses"),
            ({"scope": "read", "labels": {"a": "b"}}, "labels"), ({"scope": "join-as-controller", "labels": {"a": "b"}}, "labels"),
            ({"scope": "join-as-worker", "labels": {"a": 2}}, 'labels["a"]'),
            ({"scope": "read", "expires_in": "0s"}, "expires_in"), ({"scope": "read", "expires_in": -1}, "expires_in"),
            ({"scope": "read", "expires_in": "later"}, "expires_in"), ({"scope": "read", "expires_in": True}, "expires_in"),
        ]
        for kwargs, path in cases:
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.tokens.create(**kwargs)  # type: ignore[arg-type]
                self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_032_scope_is_keyword_only(self) -> None:
        with self.assertRaises(TypeError):
            self.client.tokens.create("read")  # type: ignore[misc]

    def test_pycor_032_list_returns_metadata_without_values_and_revoke_returns_none(self) -> None:
        self.fake.on("GET", "/v2/tokens", fx.page(fx.TOKEN_LISTED))
        tokens = self.client.tokens.list()
        self.assertEqual(len(tokens), 1)
        self.assertIsInstance(tokens[0], nca.Token)
        self.assertIsNone(tokens[0].value)
        self.assertIsNone(tokens[0].bootstrap)
        self.fake.on("DELETE", "/v2/tokens/4b1d0c9e7a21", {})
        self.assertIsNone(self.client.tokens.revoke("4b1d0c9e7a21"))
        request = self.fake.api_requests(method="DELETE")[0]
        self.assertRegex(request.key or "", r"^[0-9a-f]{32}$")

    def test_pyedge_003_an_unusable_token_id_is_refused_before_any_request(self) -> None:
        for bad in ("", None, 5, "a/b"):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.tokens.revoke(bad)  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycmp_003_the_value_and_bootstrap_never_appear_in_repr_str_or_log_records(self) -> None:
        """PYCMP-003*: ``repr`` and ``str`` of the token, and everything the SDK logged while issuing it."""
        records: list[logging.LogRecord] = []

        class Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = Collect(level=logging.DEBUG)
        root = logging.getLogger()
        previous = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        try:
            token = self.client.tokens.create(scope="join-as-worker")
        finally:
            root.removeHandler(handler)
            root.setLevel(previous)
        assert token.value and token.bootstrap
        for text in (repr(token), str(token), " ".join(r.getMessage() for r in records), repr([vars(r) for r in records])):
            self.assertNotIn(token.value, text)
            self.assertNotIn(token.bootstrap, text)
        self.assertIn(token.id, repr(token), "control: the id is shown, only the secrets are hidden")

    def test_pycmp_003_a_failed_issue_does_not_leak_the_value_of_the_token_it_made(self) -> None:
        daemon_handle = self.fake.fallback

        def handle(request: object) -> object:
            if request.path.endswith(":confirm"):  # type: ignore[attr-defined]
                token = next(iter(self.daemon.tokens.values()))
                return error(500, "internal", f"cannot confirm {token['value']}")
            return daemon_handle(request)  # type: ignore[misc]

        self.fake.fallback = handle
        with fast_backoff():
            with self.assertRaises(nca.ContainerAppsError) as caught:
                self.client.tokens.create(scope="admin")
        token = next(iter(self.daemon.tokens.values()))
        self.assertNotIn(token["value"], exception_text(caught.exception))

    def test_pycmp_003_the_api_key_of_the_client_never_appears_in_an_error_either(self) -> None:
        self.fake.on("POST", "/v2/tokens", error(400, "invalid", f"bad request, caller used {self.fake.api_key.text}"))
        with self.assertRaises(nca.ValidationError) as caught:
            self.client.tokens.create(scope="read")
        self.assertNotIn(self.fake.api_key.text, exception_text(caught.exception))


if __name__ == "__main__":
    unittest.main()
