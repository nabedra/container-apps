"""``Pod`` as ``machines.pods`` and ``apps.pods`` return it.

Records covered (launch blockers marked *): PYCOR-014 (result classes parse the wire exactly), PYCMP-003* (a malformed
answer is a typed error, never a raw ``KeyError`` / ``TypeError``); plan acceptance SDK-12.

``created_at`` is Unix milliseconds, read as an aware UTC datetime.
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
    del document["kind"]
    document["state"] = document.pop("status")
    document.update(reserved_cpu=0.5, max_cpu=1.0, reserved_memory=536870912, max_memory=1073741824)
    for name, value in changes.items():
        if value is ...:
            document.pop(name, None)
        else:
            document[name] = value
    return document


class PodRecordTests(FakeCase):
    def machine_pods(self, *documents: dict[str, Any]) -> list[Any]:
        self.fake.on("GET", f"/v3/machines/{MID}/pods", Reply(200, fx.page(*documents)))
        return self.cluster().machines.pods(MID)

    def app_pods(self, *documents: dict[str, Any]) -> list[Any]:
        self.fake.on("GET", "/v3/apps/api/pods", Reply(200, fx.page(*documents)))
        return self.cluster().apps.pods("api")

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


if __name__ == "__main__":
    unittest.main()
