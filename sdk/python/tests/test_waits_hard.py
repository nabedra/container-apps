"""The three waits under transient faults and under answers that waiting cannot change.

Records covered (launch blockers marked *): PYFT-007 (waits end at their timeout; before the deadline they raise
only for an answer waiting cannot change; ``drain`` ends no later than the timeout plus 30 s), PYCOR-034*
(``wait_ready`` verdicts), PYFT-012 (closing the client ends a wait), PYCMP-002 (the classes); plan acceptance
SDK-08, SDK-12, SDK-13.

The waits are ``Deployment.wait_ready`` (polls every 1 s), ``crons.runs.wait`` (every 1 s) and ``machines.drain``
(every 2 s, first poll after the first interval). Their polls run on the virtual clock of ``support/clock.py``
(the SDK's own decisions to ask again and to give up); the transport keeps the real clock and its retry
back-off is shortened by ``fast_backoff`` so that a poll that exhausts its five attempts costs milliseconds.
Two tests use the real clock to measure how far a poll in flight can carry a wait past its deadline.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import threading
import time
import unittest
from typing import Any, Callable
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import _machines
from support import Drop, FakeCase, Hang, Reply, error, fast_backoff, unavailable, virtual_time
from support import fixtures as fx

MID = "00000000000000a1"
RUN = "r-0001f3"
DEP = "d-1042"

# A poll that fails only because its five attempts ran out.
TRANSIENT: dict[str, Callable[[], Any]] = {
    "503 on every attempt": unavailable,
    "504 on every attempt": lambda: Reply(504, {"error": {"code": "unknown_outcome", "message": "lost"}}),
    "no answer on every attempt": Drop,
}


class Subject:
    """One wait: how to start it against the fake and which documents it polls."""

    name = ""
    interval = 1.0
    extra = 0.0  # seconds a never-ending condition adds to the requested timeout
    method = "GET"
    path = ""

    def prepare(self, case: "WaitCase", client: Any = None) -> Callable[[Any], Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def running(self) -> Any:  # pragma: no cover - interface
        raise NotImplementedError

    def done(self) -> Any:  # pragma: no cover - interface
        raise NotImplementedError

    def check_done(self, test: unittest.TestCase, result: Any) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def malformed(self) -> dict[str, Any]:  # pragma: no cover - interface
        raise NotImplementedError

    def verdicts(self) -> dict[str, tuple[Any, type[Exception]]]:
        return {}


class WaitReady(Subject):
    name = "Deployment.wait_ready"
    path = f"/v2/deployments/{DEP}"

    def doc(self, state: str, message: str | None = None) -> dict[str, Any]:
        return dict(fx.DEPLOYMENT_STATUS, deployment_id=DEP, state=state, message=message)

    def prepare(self, case: "WaitCase", client: Any = None) -> Callable[[Any], Any]:
        client = client or case.client
        case.fake.on("PUT", "/v2/apps/web", Reply(200, dict(fx.DEPLOYMENT, id=DEP)))
        deployment = client.apps.deploy(nca.App("web", pod_spec=nca.PodSpec(image="nginx:1")))
        return lambda timeout: deployment.wait_ready(timeout=timeout)

    def running(self) -> Any:
        return self.doc("rolling_out")

    def done(self) -> Any:
        return self.doc("ready")

    def check_done(self, test: unittest.TestCase, result: Any) -> None:
        test.assertEqual(result.state, "ready")

    def malformed(self) -> dict[str, Any]:
        return {
            "not an object": Reply(200, [1, 2]),
            "no state": Reply(200, {k: v for k, v in self.doc("ready").items() if k != "state"}),
            "state not a string": Reply(200, dict(self.doc("ready"), state=5)),
            "apps not a list": Reply(200, dict(self.doc("ready"), apps="x")),
        }

    def verdicts(self) -> dict[str, tuple[Any, type[Exception]]]:
        return {
            "failed": (self.doc("failed", "crash loop"), nca.DeploymentFailedError),
            "superseded": (self.doc("superseded", None), nca.SupersededError),
            "stopped": (self.doc("stopped", None), nca.DeploymentStoppedError),
        }


class RunWait(Subject):
    name = "crons.runs.wait"
    path = f"/v2/runs/{RUN}"

    def doc(self, state: str, **kw: Any) -> dict[str, Any]:
        doc = dict(fx.CRON_RUN, id=RUN, state=state)
        if state in ("pending", "running"):
            doc.update(finished_at=None, exit_code=None, started_at=None if state == "pending" else 1765275244000)
        doc.update(kw)
        return doc

    def prepare(self, case: "WaitCase", client: Any = None) -> Callable[[Any], Any]:
        client = client or case.client
        return lambda timeout: client.crons.runs.wait(RUN, timeout=timeout)

    def running(self) -> Any:
        return self.doc("running")

    def done(self) -> Any:
        return self.doc("succeeded")

    def check_done(self, test: unittest.TestCase, result: Any) -> None:
        test.assertEqual((result.id, result.state), (RUN, "succeeded"))

    def malformed(self) -> dict[str, Any]:
        return {
            "not an object": Reply(200, [1, 2]),
            "no state": Reply(200, {k: v for k, v in self.doc("running").items() if k != "state"}),
            "state not a string": Reply(200, dict(self.doc("running"), state=5)),
            "attempt a string": Reply(200, self.doc("running", attempt="1")),
        }


class Drain(Subject):
    name = "machines.drain"
    interval = 2.0
    extra = 30.0
    path = f"/v2/machines/{MID}/drain"

    def doc(self, state: str, message: str | None = None, **kw: Any) -> dict[str, Any]:
        return {"machine_id": MID, "state": state, "deadline": 1765275843000, "message": message, **kw}

    def prepare(self, case: "WaitCase", client: Any = None) -> Callable[[Any], Any]:
        client = client or case.client
        case.fake.on("POST", f"/v2/machines/{MID}:drain", Reply(202, self.doc("running")))
        return lambda timeout: client.machines.drain(MID, timeout=timeout)

    def running(self) -> Any:
        return self.doc("running")

    def done(self) -> Any:
        return self.doc("completed")

    def check_done(self, test: unittest.TestCase, result: Any) -> None:
        test.assertIsNone(result)

    def malformed(self) -> dict[str, Any]:
        return {
            "not an object": Reply(200, [1, 2]),
            "no state": Reply(200, {"machine_id": MID, "deadline": None, "message": None}),
            "state not a string": Reply(200, dict(self.doc("running"), state=5)),
            "empty state": Reply(200, dict(self.doc("running"), state="")),
        }

    def verdicts(self) -> dict[str, tuple[Any, type[Exception]]]:
        return {
            "failed (unsafe)": (self.doc("failed", "pod pg-0 holds a local persistent volume"), nca.ConflictError),
            "none": (self.doc("none"), nca.ConflictError),
        }


SUBJECTS: list[Subject] = [WaitReady(), RunWait(), Drain()]

# Answers that waiting cannot change, for every wait: (label, reply, class, code or None to skip the code check)
FINAL_ANSWERS: list[tuple[str, Callable[[], Reply], type[Exception], str | None]] = [
    ("401", lambda: error(401, "unauthenticated", "key revoked"), nca.AuthenticationError, "unauthenticated"),
    ("403", lambda: error(403, "forbidden", "scope"), nca.ForbiddenError, "forbidden"),
    ("404", lambda: error(404, "not_found", "gone"), nca.NotFoundError, "not_found"),
    ("400 invalid", lambda: error(400, "invalid", "bad id"), nca.ValidationError, "invalid"),
    ("409", lambda: error(409, "conflict", "state forbids"), nca.ConflictError, "conflict"),
    ("500 internal", lambda: error(500, "internal", "bug"), nca.ContainerAppsError, "internal"),
    ("302 redirect", lambda: Reply(302, headers={"Location": "https://elsewhere.invalid/"}), nca.TransportError, "transport"),
    ("200 that is not JSON", lambda: Reply(200, raw_body=b"<html>proxy</html>"), nca.TransportError, "invalid_response"),
]


class WaitCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def polls(self, subject: Subject) -> int:
        return len(self.fake.api_requests(method=subject.method, path=subject.path))

    def script(self, subject: Subject, *steps: Any) -> Callable[[Any], Any]:
        self.fake.requests.clear()
        runner = subject.prepare(self)
        self.fake.on(subject.method, subject.path, *steps)
        return runner


# ── transient failures are absorbed, with a bounded back-off ────────────────────────────────


class AbsorbTests(WaitCase):
    def test_pyft_007_failed_polls_are_absorbed_and_the_cadence_backs_off_up_to_a_cap(self) -> None:
        """PYFT-007: one poll answered, then seven polls that each exhaust their five attempts, then the end: the wait
        returns; the gaps between polls grow from the interval to the 30 s cap and never exceed it."""
        for subject in SUBJECTS:
            for name, failure in TRANSIENT.items():
                with self.subTest(subject.name, failure=name), fast_backoff(), virtual_time() as clock:
                    times: list[float] = []

                    def at(reply: Any) -> Callable[[Any], Any]:
                        def step(request: Any) -> Any:
                            times.append(clock.now)
                            return reply
                        return step

                    runner = self.script(subject, at(subject.running()), *([at(failure())] * 35), at(subject.done()))
                    subject.check_done(self, runner("30m"))
                    self.assertEqual(len(times), 37, "5 attempts per failed poll, none more")
                    polls = sorted(set(times))
                    self.assertEqual(len(polls), 9)
                    gaps = [b - a for a, b in zip(polls, polls[1:])]
                    self.assertAlmostEqual(gaps[0], subject.interval, delta=0.25, msg="no failure yet: the plain cadence")
                    streak = gaps[1:]
                    self.assertGreater(streak[0], subject.interval + 0.2, "after a failed poll it waits longer")
                    for before, after in zip(streak, streak[1:]):
                        self.assertGreaterEqual(after, before - 0.25, "the back-off never shrinks during a streak")
                    self.assertLessEqual(max(gaps), 30.25, "bounded: no gap above the 30 s cap")
                    self.assertGreaterEqual(streak[-1], 29.75, "and it reaches the cap")

    def test_pyft_007_a_poll_that_succeeds_returns_the_cadence_to_the_interval(self) -> None:
        for subject in SUBJECTS:
            with self.subTest(subject.name), fast_backoff(), virtual_time() as clock:
                times: list[float] = []

                def at(reply: Any) -> Callable[[Any], Any]:
                    def step(request: Any) -> Any:
                        times.append(clock.now)
                        return reply
                    return step

                runner = self.script(subject, *([at(unavailable())] * 15), *([at(subject.running())] * 3), at(subject.done()))
                subject.check_done(self, runner("30m"))
                polls = sorted(set(times))
                gaps = [b - a for a, b in zip(polls, polls[1:])]
                self.assertEqual(len(polls), 7)
                self.assertGreater(gaps[1], gaps[0], "the streak of three failed polls backs off")
                for gap in gaps[-3:]:
                    self.assertAlmostEqual(gap, subject.interval, delta=0.25, msg="answers again: the interval again")

    def test_negative_control_a_wait_that_did_not_absorb_would_have_raised_the_transient_error(self) -> None:
        """The transient errors above are real errors of the transport: outside a wait the same script raises them."""
        for name, failure in TRANSIENT.items():
            with self.subTest(name), fast_backoff():
                self.fake.on("GET", RunWait.path, failure())
                with self.assertRaises((nca.UnavailableError, nca.TransportError)):
                    self.client.crons.runs.get(RUN)


# ── what waiting cannot change ends the wait at once ────────────────────────────────────────


class EndAtOnceTests(WaitCase):
    def test_pyft_007_answers_waiting_cannot_change_end_the_wait_at_the_first_poll(self) -> None:
        """PYFT-007: each such answer ends the wait with its own class, after exactly one poll, before the deadline."""
        for subject in SUBJECTS:
            for label, make, cls, code in FINAL_ANSWERS:
                with self.subTest(subject.name, answer=label), fast_backoff(), virtual_time() as clock:
                    runner = self.script(subject, make())
                    with self.assertRaises(Exception) as raised:
                        runner("5m")
                    self.assertIs(type(raised.exception), cls, f"{raised.exception!r}")
                    self.assertEqual(raised.exception.code, code)  # type: ignore[attr-defined]
                    self.assertNotIsInstance(raised.exception, nca.TimeoutError)
                    self.assertEqual(self.polls(subject), 1)
                    self.assertLess(clock.elapsed, subject.interval + 0.3, "no wait after the answer")

    def test_pyft_007_the_same_answers_end_a_wait_that_has_already_absorbed_a_transient_poll(self) -> None:
        """PYFT-007: a poll that exhausted its retries is absorbed; the next poll's final answer still ends the wait at once."""
        for subject in SUBJECTS:
            for label, make, cls, code in FINAL_ANSWERS:
                with self.subTest(subject.name, answer=label), fast_backoff(), virtual_time():
                    runner = self.script(subject, *([unavailable()] * 5), make())
                    with self.assertRaises(Exception) as raised:
                        runner("5m")
                    self.assertIs(type(raised.exception), cls, f"{raised.exception!r}")
                    self.assertEqual(self.polls(subject), 6, "five attempts of the absorbed poll, one of the final one")

    def test_pyft_007_a_malformed_answer_ends_the_wait_as_invalid_response_at_once(self) -> None:
        """PYFT-007, PYCMP-002: a poll answer of the wrong shape is not transient: ``TransportError`` with code
        ``invalid_response`` after one poll, not a wait that runs to its deadline."""
        for subject in SUBJECTS:
            for label, reply in subject.malformed().items():
                with self.subTest(subject.name, shape=label), fast_backoff(), virtual_time():
                    runner = self.script(subject, reply)
                    with self.assertRaises(Exception) as raised:
                        runner("5m")
                    self.assertIs(type(raised.exception), nca.TransportError, f"{raised.exception!r}")
                    self.assertEqual(raised.exception.code, "invalid_response")  # type: ignore[attr-defined]
                    self.assertEqual(self.polls(subject), 1)

    def test_pyft_007_the_verdicts_of_the_wait_itself_end_it_at_once_after_a_transient_poll_too(self) -> None:
        """PYCOR-034*, PYFT-007: failed, superseded and stopped (``wait_ready``), a failed or absent drain, end the wait with their
        own error; a finished run is returned, whatever it ended as."""
        for subject in SUBJECTS:
            for label, (doc, cls) in subject.verdicts().items():
                for transient in (0, 5):
                    with self.subTest(subject.name, verdict=label, transient_attempts=transient), fast_backoff(), virtual_time():
                        runner = self.script(subject, *([unavailable()] * transient), doc)
                        with self.assertRaises(Exception) as raised:
                            runner("5m")
                        self.assertIs(type(raised.exception), cls, f"{raised.exception!r}")
                        self.assertEqual(self.polls(subject), transient + 1)
        for state, code in (("failed", 3), ("cancelled", None)):
            with self.subTest("crons.runs.wait", terminal=state), fast_backoff(), virtual_time():
                runner = self.script(RunWait(), *([unavailable()] * 5), RunWait().doc("running"), RunWait().doc(state, exit_code=code))
                run = runner("5m")
                self.assertEqual((run.state, run.exit_code), (state, code))

    def test_pyft_012_a_closed_client_ends_each_wait_at_the_first_poll_with_transport_error(self) -> None:
        for subject in SUBJECTS:
            with self.subTest(subject.name):
                client = self.cluster()
                self.fake.requests.clear()
                runner = subject.prepare(self, client)
                self.fake.on(subject.method, subject.path, subject.done())
                client.close()
                self.fake.requests.clear()
                with self.assertRaises(nca.TransportError) as raised:
                    runner("5m")
                self.assertIs(type(raised.exception), nca.TransportError)
                self.assertIn("closed", raised.exception.message)
                self.assertEqual(self.fake.api_requests(), [])

    def test_pyft_012_closing_the_client_between_transient_polls_ends_the_wait_with_transport_error_not_timeout(self) -> None:
        """PYFT-012: the wait is in its back-off after a failed poll; ``close()`` from another thread ends it within a
        second as ``TransportError`` ("closed"), not as ``TimeoutError`` and not by waiting out the deadline."""
        for subject in SUBJECTS:
            with self.subTest(subject.name), fast_backoff():
                client = self.cluster()
                runner = subject.prepare(self, client)
                self.fake.requests.clear()
                self.fake.on(subject.method, subject.path, unavailable())
                outcome: list[BaseException | None] = []

                def waiter() -> None:
                    try:
                        runner("30m")
                        outcome.append(None)
                    except BaseException as caught:  # noqa: BLE001
                        outcome.append(caught)

                thread = threading.Thread(target=waiter, daemon=True)
                thread.start()
                end = time.monotonic() + 10
                while self.polls(subject) < 5 and time.monotonic() < end:
                    thread.join(0.05)
                self.assertGreaterEqual(self.polls(subject), 5, "the first poll exhausted its attempts and was absorbed")
                started = time.monotonic()
                client.close()
                thread.join(3.0)
                self.assertFalse(thread.is_alive(), "the wait ended")
                self.assertLess(time.monotonic() - started, 1.5)
                self.assertEqual(len(outcome), 1)
                self.assertIs(type(outcome[0]), nca.TransportError, f"{outcome[0]!r}")
                self.assertIn("closed", outcome[0].message)  # type: ignore[union-attr]


# ── the deadline ────────────────────────────────────────────────────────────────────────────


class DeadlineTests(WaitCase):
    def test_pyft_007_at_the_deadline_of_a_wait_that_never_got_an_answer_it_is_timeout_error_with_the_last_transient_error_as_cause(self) -> None:
        """PYFT-007: every poll exhausts its retries until the deadline: ``TimeoutError`` itself, at the timeout (the
        drain: plus 30 s), caused by the transport error of the last poll; polls are bounded by the back-off."""
        for subject in SUBJECTS:
            for name, failure in TRANSIENT.items():
                with self.subTest(subject.name, failure=name), fast_backoff(), virtual_time() as clock:
                    runner = self.script(subject, failure())
                    with self.assertRaises(nca.TimeoutError) as raised:
                        runner("5m")
                    error_ = raised.exception
                    self.assertIs(type(error_), nca.TimeoutError)
                    cause = error_.__cause__
                    self.assertIsInstance(cause, (nca.UnavailableError, nca.TransportError), f"{cause!r}")
                    if name.startswith("503"):
                        self.assertIs(type(cause), nca.UnavailableError)
                    else:
                        self.assertIs(type(cause), nca.TransportError)
                    self.assertTrue(300 + subject.extra - 0.2 <= clock.elapsed <= 300 + subject.extra + 0.6, clock.elapsed)
                    polls = self.polls(subject) / 5
                    self.assertTrue(8 <= polls <= 20, f"{polls} polls: bounded by the back-off, not one a second")

    def test_pyft_007_the_cause_is_the_last_transient_error_not_the_first(self) -> None:
        for subject in SUBJECTS:
            with self.subTest(subject.name), fast_backoff(), virtual_time():
                runner = self.script(subject, *([unavailable("first fault")] * 5), Drop())
                with self.assertRaises(nca.TimeoutError) as raised:
                    runner("2m")
                self.assertIs(type(raised.exception.__cause__), nca.TransportError, "the last poll's error, not the 503s")

    def test_pyft_007_answered_polls_that_never_end_the_wait_are_timeout_error_without_a_cause(self) -> None:
        for subject in SUBJECTS:
            with self.subTest(subject.name), fast_backoff(), virtual_time() as clock:
                runner = self.script(subject, subject.running())
                with self.assertRaises(nca.TimeoutError) as raised:
                    runner("40s")
                self.assertIsNone(raised.exception.__cause__)
                self.assertTrue(40 + subject.extra - 0.2 <= clock.elapsed <= 40 + subject.extra + 0.6, clock.elapsed)

    def test_pyft_007_a_transient_failure_after_answers_keeps_the_state_in_the_timeout_message(self) -> None:
        """The wait reports what it last saw: the polls answered ``running``, then none did: the message still names the state."""
        for subject in SUBJECTS:
            with self.subTest(subject.name), fast_backoff(), virtual_time():
                runner = self.script(subject, subject.running(), unavailable())
                with self.assertRaises(nca.TimeoutError) as raised:
                    runner("90s")
                text = str(raised.exception)
                self.assertTrue("running" in text or "rolling_out" in text, text)
                self.assertIsInstance(raised.exception.__cause__, nca.UnavailableError)

    def test_pyft_007_the_drain_gives_up_at_the_timeout_plus_30_seconds_whatever_the_timeout(self) -> None:
        """PYFT-007: the fallback for a daemon that never reports the end of the drain is the requested timeout plus 30 s
        (not a fixed time and not plus 60 s): 20 s gives 50 s, 1 s gives 31 s, 3 minutes gives 210 s."""
        for timeout, want in (("20s", 50.0), (1, 31.0), ("3m", 210.0), (0.5, 30.5)):
            with self.subTest(timeout=timeout), fast_backoff(), virtual_time() as clock:
                subject = Drain()
                runner = self.script(subject, subject.running())
                with self.assertRaises(nca.TimeoutError) as raised:
                    runner(timeout)
                self.assertIs(type(raised.exception), nca.TimeoutError)
                self.assertIn(MID, str(raised.exception))
                self.assertTrue(want - 0.2 <= clock.elapsed <= want + 0.6, f"{clock.elapsed} for {want}")

    def test_pyft_007_a_drain_whose_polls_all_fail_still_ends_at_the_timeout_plus_30_seconds(self) -> None:
        with fast_backoff(), virtual_time() as clock:
            subject = Drain()
            runner = self.script(subject, unavailable())
            with self.assertRaises(nca.TimeoutError) as raised:
                runner("20s")
        self.assertIs(type(raised.exception.__cause__), nca.UnavailableError)
        self.assertTrue(49.8 <= clock.elapsed <= 50.6, clock.elapsed)

    def test_negative_control_with_no_deadline_the_wait_goes_on_past_where_the_deadline_would_have_been(self) -> None:
        """A wait with ``timeout=None`` outlives the 51 s a deadline of 20 s would allow: the bound is the timeout."""
        subject = Drain()
        with fast_backoff(), virtual_time() as clock:
            runner = self.script(subject, *([subject.running()] * 40), subject.done())
            self.assertIsNone(runner(None))
        self.assertGreater(clock.elapsed, 51.0)


class RealClockMarginTests(WaitCase):
    """A poll in flight at the deadline gets a time budget of at least one interval (v2.md: the poll's own retry time
    never carries the wait past its deadline by more than that), measured on the real clock."""

    def test_pyft_007_a_poll_that_hangs_at_the_deadline_carries_wait_ready_and_runs_wait_at_most_one_interval_past_it(self) -> None:
        for subject in (WaitReady(), RunWait()):
            with self.subTest(subject.name):
                runner = self.script(subject, Hang())
                started = time.monotonic()
                with self.assertRaises(nca.TimeoutError) as raised:
                    runner(1.5)
                elapsed = time.monotonic() - started
                self.assertIs(type(raised.exception), nca.TimeoutError)
                self.assertIs(type(raised.exception.__cause__), nca.TransportError, "the hung poll's error")
                self.assertTrue(1.4 <= elapsed <= 1.5 + subject.interval + 0.8, elapsed)
                self.assertLessEqual(self.polls(subject), 2, "the poll in flight used the whole budget; at most one more, of one interval")

    def test_pyft_007_the_same_for_a_drain_whose_fallback_is_shortened(self) -> None:
        """The 30 s fallback is lowered to 1 s so that the real clock can be used: the poll that hangs at the
        deadline (first poll after the 2 s interval) ends the drain no more than one interval later."""
        with mock.patch.object(_machines, "_DRAIN_GRACE_SECONDS", 1.0):
            subject = Drain()
            runner = self.script(subject, Hang())
            started = time.monotonic()
            with self.assertRaises(nca.TimeoutError) as raised:
                runner(0.5)
            elapsed = time.monotonic() - started
        self.assertIs(type(raised.exception.__cause__), nca.TransportError)
        self.assertTrue(1.4 <= elapsed <= 1.5 + subject.interval + 0.8, elapsed)


# ── decision 30: the drain failure reason is a wire field ───────────────────────────────────


class DrainReasonTests(WaitCase):
    @unittest.expectedFailure
    def test_decision_30_a_failed_drain_with_reason_timeout_is_timeout_error_whatever_its_message_says(self) -> None:
        # PRODUCT: DECISIONS.md point 30 makes ``DrainStatus.reason`` (``timeout``, ``unsafe``, ``cancelled``) the only input
        # for TimeoutError, but the SDK decides from the message text (_machines.py _drain_timed_out) and the wire (v2.md 11.4,
        # daemon wire.rs DrainStatus) has no reason field yet.
        subject = Drain()
        runner = self.script(subject, subject.doc("running"), subject.doc("failed", "the deadline passed with pods left", reason="timeout"))
        with fast_backoff(), virtual_time():
            with self.assertRaises(nca.TimeoutError):
                runner("20s")

    @unittest.expectedFailure
    def test_decision_30_a_failed_drain_with_reason_unsafe_is_conflict_error_even_if_its_message_says_timeout(self) -> None:
        # PRODUCT: as above; a message such as "pod pg-0 timed out flushing its volume" makes the SDK raise TimeoutError
        # for an unsafe evacuation.
        subject = Drain()
        runner = self.script(subject, subject.doc("failed", "pod pg-0 timed out flushing its volume", reason="unsafe"))
        with fast_backoff(), virtual_time():
            with self.assertRaises(nca.ConflictError) as raised:
                runner("20s")
        self.assertIsNot(type(raised.exception), nca.TimeoutError)


if __name__ == "__main__":
    unittest.main()
