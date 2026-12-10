"""``machines.drain`` (a helper that polls), ``machines.invite`` and ``machines.label``.

Records covered (launch blockers marked *): PYFT-007* (waits end at their timeout: ``drain`` no later than
timeout + 30 s, and raise before the deadline only for answers waiting cannot change), PYCOR-032*
(``machines.invite`` issues in two requests), PYEDGE-003 (opaque ids), PYCOR-016 (wire of the drain pair);
plan acceptance SDK-12 (machines), SDK-14 (invite).

v2.md section 11.2: ``POST /v2/machines/{id}:drain`` answers ``202 {state: running}``; the SDK polls
``GET /v2/machines/{id}/drain`` every 2 s until ``completed`` (return), ``failed`` (``ConflictError``, or
``TimeoutError`` when the daemon reports a timeout) or ``none`` (nothing in progress).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import unittest
from typing import Any

import nabedra_container_apps as nca
from support import Drop, FakeCase, FakeDaemon, Reply, error, fast_backoff, ok, unavailable, virtual_time

MID = "00000000000000a1"
START = f"/v2/machines/{MID}:drain"
POLL = f"/v2/machines/{MID}/drain"


def drain_doc(state: str, message: str | None = None) -> dict[str, Any]:
    return {"machine_id": MID, "state": state, "deadline": 1765275843000, "message": message}


class DrainTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def script(self, *polls: Any, start: Any = None) -> None:
        self.fake.on("POST", START, start or Reply(202, drain_doc("running")))
        self.fake.on("GET", POLL, *polls)

    def polls(self) -> int:
        return len(self.fake.api_requests(method="GET", path=POLL))

    def test_pyft_007_drain_polls_every_two_seconds_until_completed_and_returns_none(self) -> None:
        """PYFT-007*, SDK-12: the cadence is 2 s; the answer ``completed`` ends it with ``None``."""
        self.script(drain_doc("running"), drain_doc("running"), drain_doc("running"), drain_doc("completed"))
        with virtual_time() as clock:
            result = self.client.machines.drain(MID)
        self.assertIsNone(result)
        self.assertEqual(self.polls(), 4)
        self.assertAlmostEqual(sum(clock.sleeps), 8.0, places=3)

    def test_pyft_007_a_drain_that_completed_at_once_makes_no_poll(self) -> None:
        self.script(start=Reply(202, drain_doc("completed")))
        with virtual_time() as clock:
            self.assertIsNone(self.client.machines.drain(MID))
        self.assertEqual(self.polls(), 0)
        self.assertEqual(clock.elapsed, 0.0)

    def test_pycor_016_the_start_request_carries_the_timeout_in_milliseconds_and_a_write_key(self) -> None:
        """PYCOR-016, PYFT-003*: ``"20s"`` and ``20`` are 20000, the default ``"10m"`` is 600000, ``None`` is ``null``."""
        for timeout, ms in [("20s", 20000), (20, 20000), (20.5, 20500), ("10m", 600000), (None, None)]:
            with self.subTest(repr(timeout)):
                self.fake.requests.clear()
                self.script(start=Reply(202, drain_doc("completed")))
                self.client.machines.drain(MID, timeout=timeout)
                request = self.fake.api_requests()[0]
                self.assertEqual((request.method, request.path), ("POST", START))
                self.assertEqual(request.json(), {"timeout": ms})
                self.assertRegex(request.key or "", r"^[0-9a-f]{32}$")
        self.fake.requests.clear()
        self.script(start=Reply(202, drain_doc("completed")))
        self.client.machines.drain(MID)
        self.assertEqual(self.fake.api_requests()[0].json(), {"timeout": 600000})

    def test_pycor_016_the_poll_is_a_read_without_a_key(self) -> None:
        self.script(drain_doc("completed"))
        with virtual_time():
            self.client.machines.drain(MID)
        poll = self.fake.api_requests(method="GET")[0]
        self.assertIsNone(poll.key)
        self.assertEqual(poll.path, POLL)

    def test_pyft_007_failed_is_conflict_error_with_the_daemons_message(self) -> None:
        """The machine is back to ``active``; the error says so and carries the reason."""
        self.script(drain_doc("running"), drain_doc("failed", "pod pg-0 holds a local persistent volume"))
        with virtual_time():
            with self.assertRaises(nca.ConflictError) as caught:
                self.client.machines.drain(MID)
        self.assertIn("local persistent volume", str(caught.exception))
        self.assertIn(MID, str(caught.exception))
        self.assertIn("active again", str(caught.exception))
        self.assertIs(type(caught.exception), nca.ConflictError)

    def test_pyft_007_a_timed_out_drain_reported_by_the_daemon_is_timeout_error_itself(self) -> None:
        """PYFT-007*: ``nabedra_container_apps.TimeoutError`` (not a subclass) naming the machine; it is undone (``active again``)."""
        self.script(drain_doc("running"), drain_doc("failed", "drain timed out after 20s"))
        with virtual_time():
            with self.assertRaises(nca.TimeoutError) as caught:
                self.client.machines.drain(MID, timeout="20s")
        self.assertIs(type(caught.exception), nca.TimeoutError)
        self.assertIn(MID, str(caught.exception))
        self.assertIn("active again", str(caught.exception))

    def test_pyft_007_drain_state_none_is_a_conflict(self) -> None:
        self.script(drain_doc("none"))
        with virtual_time():
            with self.assertRaises(nca.ConflictError):
                self.client.machines.drain(MID)

    def test_pyft_007_a_refused_start_is_the_mapped_error_with_one_request(self) -> None:
        """v2.md 11.2: ``409`` for a machine with a local persistent volume: ``ConflictError``, never retried, no poll."""
        self.script(start=error(409, "conflict", "machine holds a local persistent volume"))
        with self.assertRaises(nca.ConflictError) as caught:
            self.client.machines.drain(MID)
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pyft_007_not_found_during_the_polls_ends_the_wait(self) -> None:
        self.script(drain_doc("running"), error(404, "not_found", "machine left"))
        with virtual_time():
            with self.assertRaises(nca.NotFoundError):
                self.client.machines.drain(MID)
        self.assertEqual(self.polls(), 2)

    def test_pyft_007_a_drain_the_daemon_never_finishes_ends_no_later_than_timeout_plus_30_seconds(self) -> None:
        """PYFT-007*: a condition that never holds ends at the deadline with ``TimeoutError`` naming the machine and its
        state, "no later than the timeout plus 30 s"."""
        self.script(drain_doc("running"))
        with virtual_time() as clock:
            with self.assertRaises(nca.TimeoutError) as caught:
                self.client.machines.drain(MID, timeout="20s")
        self.assertIs(type(caught.exception), nca.TimeoutError)
        self.assertIn(MID, str(caught.exception))
        self.assertIn("running", str(caught.exception))
        self.assertGreaterEqual(clock.elapsed, 20.0)
        self.assertLessEqual(clock.elapsed, 20.0 + 30.0)
    # PRODUCT: drain waits timeout + 60 s (_DRAIN_GRACE_SECONDS) before giving up on a daemon that never reports; PYFT-007 allows timeout + 30 s (_machines.py drain)
    test_pyft_007_a_drain_the_daemon_never_finishes_ends_no_later_than_timeout_plus_30_seconds = unittest.expectedFailure(
        test_pyft_007_a_drain_the_daemon_never_finishes_ends_no_later_than_timeout_plus_30_seconds
    )

    def test_pyft_007_timeout_none_waits_without_a_deadline(self) -> None:
        self.script(*([drain_doc("running")] * 400), drain_doc("completed"))
        with virtual_time() as clock:
            self.assertIsNone(self.client.machines.drain(MID, timeout=None))
        self.assertGreater(clock.elapsed, 700.0)
        self.assertEqual(self.fake.api_requests()[0].json(), {"timeout": None})

    def test_pyft_007_a_poll_that_loses_its_connection_is_repaired_and_the_drain_goes_on(self) -> None:
        self.script(drain_doc("running"), Drop(), drain_doc("completed"))
        with fast_backoff(), virtual_time():
            self.assertIsNone(self.client.machines.drain(MID))

    def test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_drain(self) -> None:
        """PYFT-007*: before the deadline a wait raises only for an answer waiting cannot change; five unavailable
        answers to one poll are not that."""
        self.script(drain_doc("running"), *([unavailable()] * 5), drain_doc("completed"))
        with fast_backoff(), virtual_time():
            self.assertIsNone(self.client.machines.drain(MID, timeout="5m"))
    # PRODUCT: a poll of drain whose retries are exhausted raises UnavailableError/TransportError instead of continuing to the deadline (_machines.py drain)
    test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_drain = unittest.expectedFailure(
        test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_drain
    )

    def test_pyft_007_a_bad_timeout_is_refused_before_any_request(self) -> None:
        for bad in ("soon", -5, 0, False, "5 m"):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.machines.drain(MID, timeout=bad)  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pyedge_003_an_empty_or_non_string_machine_id_is_refused_before_any_request(self) -> None:
        for bad in ("", None, 7):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.machines.drain(bad)  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pyft_012_closing_the_client_ends_a_drain_that_is_waiting(self) -> None:
        import threading

        self.script(drain_doc("running"))
        client = self.cluster()
        outcome: list[BaseException | None] = []

        def waiter() -> None:
            try:
                client.machines.drain(MID, timeout="5m")
                outcome.append(None)
            except BaseException as caught:  # noqa: BLE001
                outcome.append(caught)

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        for _ in range(100):
            if self.polls() >= 1:
                break
            thread.join(0.05)
        client.close()
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome[0], nca.ContainerAppsError)


class InviteAndLabelTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.daemon = FakeDaemon(self.fake)
        self.client = self.cluster()

    def test_pycor_032_invite_sends_its_arguments_as_given(self) -> None:
        """PYCOR-032*: the defaults (worker, 15 minutes, 1 use) and an explicit call; the expiry in milliseconds."""
        self.client.machines.invite()
        self.client.machines.invite(role="worker", labels={"zone": "a"}, expires_in="2h", max_uses=3)
        creates = self.fake.api_requests(method="POST", path="/v2/machines:invite")
        self.assertEqual(creates[0].json(), {"role": "worker", "labels": {}, "expires_in": 900000, "max_uses": 1})
        self.assertEqual(creates[1].json(), {"role": "worker", "labels": {"zone": "a"}, "expires_in": 7200000, "max_uses": 3})

    def test_pycor_032_a_controller_invite_has_no_labels_and_a_join_as_controller_scope(self) -> None:
        token = self.client.machines.invite(role="controller")
        self.assertEqual(token.scope, "join-as-controller")
        self.assertEqual(self.fake.api_requests(path="/v2/machines:invite")[0].json()["role"], "controller")

    def test_pycor_032_invalid_invites_are_refused_before_any_request(self) -> None:
        cases = [
            ({"role": "admin"}, "role"), ({"role": "Worker"}, "role"), ({"role": None}, "role"),
            ({"role": "controller", "labels": {"a": "b"}}, "labels"), ({"labels": {"a": 1}}, 'labels["a"]'),
            ({"max_uses": 0}, "max_uses"), ({"max_uses": True}, "max_uses"), ({"max_uses": 1.5}, "max_uses"),
            ({"expires_in": "0s"}, "expires_in"), ({"expires_in": -1}, "expires_in"), ({"expires_in": "soon"}, "expires_in"),
        ]
        for kwargs, path in cases:
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError) as caught:
                    self.client.machines.invite(**kwargs)
                self.assertEqual(caught.exception.path, path)
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_016_labels_none_deletes_a_label_and_others_are_set(self) -> None:
        self.fake.on("POST", f"/v2/machines/{MID}:label", {})
        self.client.machines.label(MID, {"zone": "b", "old": None})
        request = self.fake.api_requests()[0]
        self.assertEqual(request.json(), {"labels": {"zone": "b", "old": None}})
        for bad in ({"a": 1}, {"": "x"}, "zone=b", None):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.machines.label(MID, bad)  # type: ignore[arg-type]
        self.assertEqual(len(self.fake.api_requests()), 1)


if __name__ == "__main__":
    unittest.main()
