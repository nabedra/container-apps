"""``Pod`` as ``machines.pods`` and ``apps.pods`` return it (v2.md 9, 11.2, 11.4; decisions 31 and 38).

Records covered (launch blockers marked *): PYCOR-014 (result classes parse the wire exactly), PYCMP-003* (a malformed
answer is a typed error, never a raw ``KeyError`` / ``TypeError``); plan acceptance SDK-12.

A pod's ``kind`` is ``app``, ``handler`` or (decision 38) ``cron``, the attempt of a cron run that ``machines.pods`` lists;
a kind a newer daemon sends is returned as given. A pod the app should run that no machine took yet has ``machine_id`` null
(or absent), ``status`` ``pending`` and the reason in ``message`` (decision 31). ``created_at`` is Unix milliseconds,
read as an aware UTC datetime.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import unittest
from datetime import datetime, timezone
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, Reply, fixtures as fx

MID = "00000000000000a1"
UTC = timezone.utc


def pod(**changes: Any) -> dict[str, Any]:
    document = dict(fx.POD)
    for name, value in changes.items():
        if value is ...:
            document.pop(name, None)
        else:
            document[name] = value
    return document


class PodRecordTests(FakeCase):
    def machine_pods(self, *documents: dict[str, Any]) -> list[Any]:
        self.fake.on("GET", f"/v2/machines/{MID}/pods", Reply(200, fx.page(*documents)))
        return self.cluster().machines.pods(MID)

    def app_pods(self, *documents: dict[str, Any]) -> list[Any]:
        self.fake.on("GET", "/v2/apps/api/pods", Reply(200, fx.page(*documents)))
        return self.cluster().apps.pods("api")

    def test_pycor_014_the_three_kinds_are_accepted_by_both_calls(self) -> None:
        documents = [pod(id=f"api:{i}", kind=kind) for i, kind in enumerate(("app", "handler", "cron"))]
        for read in (self.machine_pods, self.app_pods):
            with self.subTest(read.__name__):
                pods = read(*documents)
                self.assertEqual([p.kind for p in pods], ["app", "handler", "cron"])
                self.assertTrue(all(isinstance(p, nca.Pod) for p in pods))

    def test_pycor_014_a_kind_this_sdk_does_not_know_is_returned_as_the_daemon_sent_it(self) -> None:
        for kind in ("batch", "Cron", "app ", "sidecar", "x" * 200, "漢字"):
            with self.subTest(kind):
                (got,) = self.machine_pods(pod(kind=kind))
                self.assertEqual(got.kind, kind)
                self.assertEqual((got.id, got.status), (fx.POD["id"], "ready"), "the rest of the pod is untouched")

    def test_pycor_014_a_kind_that_is_not_a_string_is_a_typed_malformed_answer(self) -> None:
        """Negative control of the two tests above: the tolerance is for strings only."""
        for kind in (None, 5, ["cron"], {"k": 1}, True):
            with self.subTest(repr(kind)), self.assertRaises(nca.ContainerAppsError) as raised:
                self.machine_pods(pod(kind=kind))
            self.assertIsInstance(raised.exception, nca.TransportError)

    def test_pycor_014_a_pending_pod_has_no_machine_whether_the_field_is_null_or_absent(self) -> None:
        reason = "no machine has room for 2 cpu and 4 GiB"
        for label, machine in (("null", None), ("absent", ...)):
            for read in (self.machine_pods, self.app_pods):
                with self.subTest(machine=label, call=read.__name__):
                    (got,) = read(pod(id="api:1:0", machine_id=machine, status="pending", ready=False, addresses=[], message=reason,
                                      cpu_usage=None, memory_usage=None))
                    self.assertIsNone(got.machine_id)
                    self.assertEqual((got.status, got.ready, got.addresses, got.message), ("pending", False, [], reason))
                    self.assertIsNone(got.cpu_usage)
                    self.assertIsNone(got.memory_usage)

    def test_pycor_014_a_placed_pod_keeps_its_machine_id(self) -> None:
        """Control: the optional field is read, not dropped."""
        (got,) = self.machine_pods(pod())
        self.assertEqual(got.machine_id, MID)

    def test_pycor_014_a_machine_id_that_is_not_text_is_a_typed_malformed_answer(self) -> None:
        for machine in (5, True, ["a"], {"id": MID}):
            with self.subTest(repr(machine)), self.assertRaises(nca.TransportError):
                self.machine_pods(pod(machine_id=machine))

    def test_pycor_014_created_at_is_unix_milliseconds_as_an_aware_utc_datetime(self) -> None:
        for ms, expected in (
            (1765275243000, datetime(2025, 12, 9, 10, 14, 3, tzinfo=UTC)),
            (1765275243123, datetime(2025, 12, 9, 10, 14, 3, 123000, tzinfo=UTC)),
            (1700000000123, datetime(2023, 11, 14, 22, 13, 20, 123000, tzinfo=UTC)),
            (1, datetime(1970, 1, 1, 0, 0, 0, 1000, tzinfo=UTC)),
        ):
            with self.subTest(ms):
                (got,) = self.machine_pods(pod(created_at=ms))
                self.assertEqual(got.created_at, expected)
                self.assertIsNotNone(got.created_at.tzinfo)
                self.assertEqual(got.created_at.utcoffset().total_seconds(), 0)

    def test_pycor_014_a_created_at_that_is_not_milliseconds_is_a_typed_malformed_answer(self) -> None:
        """Control: the datetime above is parsed from a number, not guessed from any value."""
        for value in ("2025-12-09T10:14:03Z", "1765275243000", None, True, [1]):
            with self.subTest(repr(value)), self.assertRaises(nca.ContainerAppsError):
                self.machine_pods(pod(created_at=value))

    def test_pycor_014_a_pod_with_a_missing_required_field_is_a_typed_malformed_answer(self) -> None:
        for field in ("id", "app_id", "kind", "generation", "image", "status", "ready", "addresses", "created_at"):
            with self.subTest(field), self.assertRaises(nca.ContainerAppsError) as raised:
                self.machine_pods(pod(**{field: ...}))
            self.assertIsInstance(raised.exception, nca.TransportError)

    def test_pycor_014_a_full_listing_with_every_kind_and_state_keeps_the_order_and_the_values(self) -> None:
        documents = [
            pod(id="api:0:1", kind="app"),
            pod(id="api:h:2", kind="handler", status="running", ready=False),
            pod(id="nightly:3", app_id="nightly", kind="cron", status="stopped", ready=False, message="exit 0"),
            pod(id="api:1:0", machine_id=None, status="pending", ready=False, addresses=[], message="waiting for room"),
        ]
        pods = self.machine_pods(*documents)
        self.assertEqual([p.id for p in pods], ["api:0:1", "api:h:2", "nightly:3", "api:1:0"])
        self.assertEqual([p.kind for p in pods], ["app", "handler", "cron", "app"])
        self.assertEqual([p.status for p in pods], ["ready", "running", "stopped", "pending"])
        self.assertEqual(pods[2].app_id, "nightly")
        self.assertIsNone(pods[3].machine_id)


if __name__ == "__main__":
    unittest.main()
