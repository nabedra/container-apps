"""Controls for the harness itself: the leak scan sees a leak, the fake cluster refuses a wrong
key, the handler really talks to the fake AWS (so a pass is not a handler that does nothing)."""

from __future__ import annotations

import unittest

from .harness import AWS_SECRET, HandlerCase, Result


class HarnessControls(HandlerCase):
    def test_the_secret_scan_finds_each_kind_of_secret(self) -> None:
        self.api.invites.append({"value": "ncaj_JOIN-VALUE-0001-ZZtestonlyZZ", "bootstrap": "#!/bin/sh\nexport X=1\n"})
        for what, text in [
            ("api key", self.fake.api_key.text), ("api key secret", self.fake.api_key.secret_part),
            ("aws secret", AWS_SECRET), ("invite value", self.api.invites[0]["value"]),
            ("bootstrap script", self.api.invites[0]["bootstrap"]),
        ]:
            with self.subTest(what), self.assertRaises(AssertionError):
                self.assertNoSecrets(Result(0, f"x {text} y", ""))
        self.assertNoSecrets(Result(0, "aws-handler: launched 2 x m5.xlarge: i-123", ""))

    def test_a_wrong_key_is_refused_by_the_fake_cluster(self) -> None:
        from support import call
        from nabedra_container_apps import Cluster
        from nabedra_container_apps import errors

        bad = self.fake.make_key(secret=b"x" * 32)
        self.fake.accepted_keys.discard(bad.text)
        with Cluster(self.fake.endpoint, api_key=bad.text) as cluster:
            with self.assertRaises(errors.ContainerAppsError):
                call(cluster, "GET", "/v2/machines")

    def test_an_event_of_no_interest_exits_zero_without_touching_aws_or_the_cluster(self) -> None:
        result = self.run_handler(self.event("app.updated", {}))
        self.assertEqual(result.code, 0, result.err)
        self.assertEqual(self.api.paths(), [])
        self.assertEqual([c for c in self.aws.calls], [])

    def test_a_missing_event_is_an_error(self) -> None:
        result = self.run_handler("")
        self.assertNotEqual(result.code, 0)
        self.assertNoSecrets(result)


if __name__ == "__main__":
    unittest.main()
