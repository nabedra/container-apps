"""The reconnect budget of ``Watch`` (decision 41, v2.md 6.2 and 13.1) and what a followed log does on a break.

Records covered (launch blockers marked *): PYFT-009 (a watch reconnects with no gap and no repeat, within the 6.2 budget:
5 consecutive failed attempts, 0.5/1/2/4 s back-off, 5 minutes; decisions 34 and 41), PYFT-010 (a cursor that expired
ends the watch), PYFT-012* (closing the client ends a wait for a reconnect), PYSEC-003* (a redirect is never followed or
retried), PYCMP-002* (the class of the error that ends the watch), PYCOR-019 (a followed log: what the SDK does when the
stream breaks).

The attempts are counted from the requests the fake endpoint received. The waits between attempts are not slept: the
back-off constants of ``events`` are shortened (the number of attempts, the 45 s reset and the jitter stay the product's
own), or ``Watch._pause`` records the wait it was asked for. The real 8 s schedule is the ``NCA_SLOW=1`` test of
``test_watch_streams.py``.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import contextlib
import sys
import threading
import time
import unittest
from typing import Any, Iterator
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import events as events_module
from support import Drop, FakeCase, Reply, Stream, error, fixtures as fx, unavailable, unknown_outcome

CLUSTER = "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10"
PATH = "/v2/events"


def ev(i: int, type_: str = "app.created") -> dict[str, Any]:
    return {"id": i, "cursor": i, "type": type_, "timestamp": 1700000000000 + i, "cluster_id": CLUSTER,
            "app_id": "web", "machine_id": None, "data": {"n": i}}


def opening(*events: dict[str, Any], end: str = "cut", cursor: int = 0) -> Stream:
    """A stream that names ``cursor``, delivers ``events`` and then ends as ``end`` says."""
    return Stream(list(events), end=end, headers={"X-NCA-Event-Cursor": str(cursor)})


def take(watch: Any, n: int, timeout: float = 20.0) -> list[Any]:
    """The next ``n`` events of a watch (an exception that ends it is the last element), with a watchdog."""
    out: list[Any] = []
    done = threading.Event()

    def run() -> None:
        try:
            for event in watch:
                out.append(event)
                if len(out) >= n:
                    break
        except BaseException as caught:  # noqa: BLE001
            out.append(caught)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    if not done.wait(timeout):
        watch.close()
        raise AssertionError(f"the watch hung after {len(out)} events")
    return out


@contextlib.contextmanager
def short_waits(reset: float | None = None) -> Iterator[None]:
    """The 0.5/1/2/4/8 s waits of a reconnect shortened to milliseconds (and, if given, the 45 s reset to ``reset``)."""
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(events_module, "_RECONNECT_FIRST", 0.001))
        stack.enter_context(mock.patch.object(events_module, "_RECONNECT_MAX", 0.004))
        if reset is not None:
            stack.enter_context(mock.patch.object(events_module, "_RECONNECT_RESET", reset))
        yield


# What a failed attempt can look like: (label, factory of the scripted answer, class the watch ends with).
FAILURES: list[tuple[str, Any, type[nca.ContainerAppsError]]] = [
    ("503", lambda: unavailable(), nca.UnavailableError),
    ("no answer", lambda: Drop(), nca.TransportError),
    ("504", lambda: unknown_outcome(), nca.TransportError),
    ("stream that ends cleanly at once", lambda: opening(end="close"), nca.TransportError),
    ("stream that is cut at once", lambda: opening(end="cut"), nca.TransportError),
]


class AttemptBudgetTests(FakeCase):
    """PYFT-009, decision 41, v2.md 6.2: exactly 5 consecutive failed attempts, and the class of the last one."""

    def test_pyft_009_the_watch_ends_after_exactly_5_failed_attempts_and_recovers_from_4(self) -> None:
        """For each kind of failed attempt: 4 failures and then a good stream resume (event 2 arrives, 5 requests after the
        outage began); 5 failures end the watch with the class of the last attempt (5 requests, never a sixth).
        The 4-failure run is the control of the 5-failure one: the same script, one failure less."""
        for label, failure, cls in FAILURES:
            for failures, ends in ((4, False), (5, True)):
                with self.subTest(failure=label, failures=failures), short_waits():
                    fake = self.new_fake()
                    fake.on("GET", PATH, opening(ev(1)), *[failure() for _ in range(failures)], opening(ev(2), end="hold", cursor=1))
                    watch = self.cluster(fake).watch(cursor=0)
                    got = take(watch, 2)
                    watch.close()
                    sent = len(fake.requests_to(PATH))
                    if ends:
                        self.assertEqual(len(got), 2, got)
                        self.assertEqual(got[0].id, 1)
                        self.assertIs(type(got[1]), cls, got[1])
                        self.assertEqual(sent, 1 + 5, "the first stream and then exactly 5 attempts")
                    else:
                        self.assertEqual([e.id for e in got], [1, 2])
                        self.assertEqual(sent, 1 + failures + 1)

    def test_pyft_009_a_connection_that_is_refused_counts_5_attempts_too(self) -> None:
        """The attempts that never reach the daemon (refused, TLS handshake failure) are counted like the others."""
        with short_waits():
            self.fake.on("GET", PATH, Stream([ev(1), lambda: setattr(self.fake, "refuse_tls", True)], end="cut",
                                             headers={"X-NCA-Event-Cursor": "0"}))
            watch = self.cluster().watch(cursor=0)
            iterator = iter(watch)
            self.assertEqual(next(iterator).id, 1)
            baseline = self.fake.accepted
            with self.assertRaises(nca.TransportError) as raised:
                next(iterator)
        self.assertIs(type(raised.exception), nca.TransportError)
        self.assertEqual(self.fake.accepted - baseline, 5)

    def test_pyft_009_the_waits_between_the_attempts_are_the_6_2_back_off(self) -> None:
        """0.5, 1, 2 and 4 s plus 0-20 % jitter after the first four failures, none after the fifth, no sleeping here."""
        waits: list[float] = []
        self.fake.on("GET", PATH, opening(ev(1)), unavailable())
        with mock.patch.object(events_module.Watch, "_pause", lambda _self, seconds: waits.append(seconds)):
            got = take(self.cluster().watch(cursor=0), 2)
        self.assertIsInstance(got[1], nca.UnavailableError)
        self.assertEqual(len(waits), 4, waits)
        for wait, base in zip(waits, (0.5, 1.0, 2.0, 4.0)):
            self.assertGreaterEqual(wait, base)
            self.assertLessEqual(wait, base * 1.2 + 1e-9)
        self.assertEqual(len(self.fake.requests_to(PATH)), 1 + 5)

    def test_negative_control_pyft_009_the_wait_recorder_sees_the_waits_of_a_watch_that_recovers_too(self) -> None:
        """The recorder above is not blind: one failed attempt means exactly one recorded wait (the first attempt is at once)."""
        waits: list[float] = []
        self.fake.on("GET", PATH, opening(ev(1)), unavailable(), opening(ev(2), end="hold", cursor=1))
        with mock.patch.object(events_module.Watch, "_pause", lambda _self, seconds: waits.append(seconds)):
            watch = self.cluster().watch(cursor=0)
            got = take(watch, 2)
            watch.close()
        self.assertEqual([e.id for e in got], [1, 2])
        self.assertEqual(len(waits), 1)
        self.assertTrue(0.5 <= waits[0] <= 0.6 + 1e-9, waits)

    def test_pycmp_002_the_class_of_the_last_attempt_decides_what_ends_the_watch(self) -> None:
        """PYCMP-002*: ``UnavailableError`` after a 503 and ``TransportError`` otherwise, however the earlier attempts failed;
        the 503 error keeps its code and status."""
        mixes = {
            "503 after no answer": ([Drop(), Drop(), Drop(), Drop(), unavailable()], nca.UnavailableError),
            "no answer after 503": ([unavailable(), unavailable(), unavailable(), unavailable(), Drop()], nca.TransportError),
            "a clean end after 503": ([unavailable()] * 4 + [opening(end="close")], nca.TransportError),
            "503 after a cut stream": ([opening(end="cut")] * 4 + [unavailable()], nca.UnavailableError),
        }
        for label, (steps, cls) in mixes.items():
            with self.subTest(label), short_waits():
                fake = self.new_fake()
                fake.on("GET", PATH, opening(ev(1)), *steps)
                got = take(self.cluster(fake).watch(cursor=0), 2)
                self.assertIs(type(got[1]), cls, got[1])
                self.assertEqual(len(fake.requests_to(PATH)), 1 + 5)
                if cls is nca.UnavailableError:
                    self.assertEqual((got[1].code, got[1].status), ("unavailable", 503))

    def test_pyft_009_the_watch_is_finished_after_it_gave_up(self) -> None:
        with short_waits():
            self.fake.on("GET", PATH, opening(ev(1)), unavailable())
            watch = self.cluster().watch(cursor=0)
            got = take(watch, 2)
            self.assertIsInstance(got[1], nca.UnavailableError)
            before = len(self.fake.requests_to(PATH))
            with self.assertRaises(StopIteration):
                next(iter(watch))
            self.assertEqual(len(self.fake.requests_to(PATH)), before, "no connection after the end")
        self.assertEqual(watch.cursor, 1, "a new watch can resume from the last delivered cursor")


class ResetTests(FakeCase):
    """The budget starts again once a stream delivers an event or stays open 45 s (decision 41)."""

    def serve_outages(self, failures_per_outage: int, events: int) -> None:
        """Every reconnect meets ``failures_per_outage`` 503s and then a stream that delivers the next event and is cut."""
        seen: dict[int, int] = {}

        def route(request: Any) -> Any:
            cursor = int(request.query.get("cursor", ["0"])[0])
            if cursor == 0:
                return opening(ev(1))
            if seen.get(cursor, 0) < failures_per_outage:
                seen[cursor] = seen.get(cursor, 0) + 1
                return unavailable()
            return opening(ev(cursor + 1), end="hold" if cursor + 1 >= events else "cut", cursor=cursor)

        self.fake.on("GET", PATH, route)

    def test_pyft_009_a_delivered_event_resets_the_budget_so_many_short_outages_never_end_the_watch(self) -> None:
        """12 events, each after an outage of 4 failed attempts (44 failed attempts in all, never 5 in a row)."""
        self.serve_outages(4, 12)
        with short_waits():
            watch = self.cluster().watch(cursor=0)
            got = take(watch, 12)
            watch.close()
        self.assertEqual([e.id for e in got], list(range(1, 13)))
        self.assertEqual(len(self.fake.requests_to(PATH)), 1 + 11 * 5)

    def test_negative_control_pyft_009_an_outage_of_5_failed_attempts_ends_the_same_watch(self) -> None:
        """The same server with one more failure per outage ends the watch at the first outage."""
        self.serve_outages(5, 12)
        with short_waits():
            got = take(self.cluster().watch(cursor=0), 12)
        self.assertEqual(len(got), 2, got)
        self.assertIs(type(got[1]), nca.UnavailableError)
        self.assertEqual(len(self.fake.requests_to(PATH)), 1 + 5)

    def serve_quiet_streams(self, quiet: float, streams: int) -> None:
        """After event 1: ``streams`` reconnects that stay open ``quiet`` seconds without an event and are cut; then event 2."""
        self.fake.on("GET", PATH, opening(ev(1)), *[Stream([quiet], end="cut", headers={"X-NCA-Event-Cursor": "1"})] * streams,
                     opening(ev(2), end="hold", cursor=1))

    def test_pyft_009_a_stream_that_stays_open_for_the_reset_time_without_events_resets_the_budget(self) -> None:
        """The 45 s of the decision is patched to 0.3 s: 7 streams of 0.6 s without an event (more than 5 in a row)
        do not end the watch, because each of them stayed open long enough."""
        self.serve_quiet_streams(0.6, 7)
        with short_waits(reset=0.3):
            watch = self.cluster().watch(cursor=0)
            got = take(watch, 2, timeout=30)
            watch.close()
        self.assertEqual([e.id for e in got], [1, 2])
        self.assertEqual(len(self.fake.requests_to(PATH)), 1 + 7 + 1)

    def test_negative_control_pyft_009_streams_that_end_before_the_reset_time_count_as_failed_attempts(self) -> None:
        """The same script with streams open 0.05 s (under the 0.3 s) ends the watch after 5 attempts."""
        self.serve_quiet_streams(0.05, 7)
        with short_waits(reset=0.3):
            got = take(self.cluster().watch(cursor=0), 2, timeout=30)
        self.assertEqual(len(got), 2, got)
        self.assertIs(type(got[1]), nca.TransportError)
        self.assertEqual(len(self.fake.requests_to(PATH)), 1 + 5)

    def test_pyft_009_the_reset_time_is_45_seconds(self) -> None:
        """The constant the tests above patch is the 45 s of the decision (and of v2.md 13)."""
        self.assertEqual(events_module._RECONNECT_RESET, 45.0)
        self.assertEqual(events_module._RECONNECT_ATTEMPTS, 5)
        self.assertEqual(events_module._RECONNECT_WINDOW, 300.0)


class EndsAtOnceTests(FakeCase):
    """Anything that is not a failure §6.2 retries ends the watch at the first attempt, with its own error."""

    # (label, answer(other fake) -> the scripted answer, class the watch ends with)
    ANSWERS: list[tuple[str, Any, type[nca.ContainerAppsError]]] = [
        ("cursor_expired", lambda other: error(410, "cursor_expired", "cursor 1 is older than the oldest retained event 40"), nca.CursorExpiredError),
        ("401", lambda other: error(401, "unauthenticated", "key revoked"), nca.AuthenticationError),
        ("403", lambda other: error(403, "forbidden", "scope"), nca.ForbiddenError),
        ("400", lambda other: error(400, "invalid", "bad types"), nca.ValidationError),
        ("404", lambda other: error(404, "not_found", "gone"), nca.NotFoundError),
        ("409", lambda other: error(409, "conflict", "no"), nca.ConflictError),
        ("500", lambda other: error(500, "internal", "bug"), nca.ContainerAppsError),
        ("redirect 302", lambda other: Reply(302, headers={"Location": other.endpoint + PATH}), nca.TransportError),
        ("redirect 307", lambda other: Reply(307, headers={"Location": other.endpoint + PATH}), nca.TransportError),
        ("incompatible_api", lambda other: error(410, "incompatible_api", "use API v2"), nca.UnavailableError),
    ]

    def test_pyft_010_each_of_these_answers_ends_the_watch_at_the_first_attempt(self) -> None:
        """PYFT-010, PYSEC-003*, PYCMP-002*: the error is the answer's own class, 2 requests in all (the stream and the one
        reconnect), the watch is finished afterwards and the events delivered before it were all delivered."""
        for label, answer, cls in self.ANSWERS:
            with self.subTest(label), short_waits():
                fake = self.new_fake()
                other = self.new_fake()
                fake.on("GET", PATH, opening(ev(1), ev(2)), answer(other))
                watch = self.cluster(fake).watch(cursor=0)
                got = take(watch, 10)
                self.assertEqual([e.id for e in got[:2]], [1, 2])
                self.assertEqual(len(got), 3, got)
                self.assertIs(type(got[2]), cls, got[2])
                self.assertEqual(len(fake.requests_to(PATH)), 2, "one stream and one attempt, no second one")
                with self.assertRaises(StopIteration):
                    next(iter(watch))
                self.assertEqual(len(fake.requests_to(PATH)), 2)
                self.assertEqual(other.accepted, 0)

    def test_pysec_003_a_failed_tls_verification_of_a_reconnect_ends_the_watch_at_once(self) -> None:
        """The leaf certificate changes to one the key's CA did not sign: the reconnect is one attempt and a ``TransportError``."""
        leaves = ("other_ca", "expired", "wrong_san", "self_signed") + (("no_aki",) if sys.version_info >= (3, 13) else ())  # strict X.509 from 3.13
        for leaf in leaves:
            with self.subTest(leaf), short_waits():
                fake = self.new_fake()
                fake.on("GET", PATH, Stream([ev(1), lambda fake=fake, leaf=leaf: fake.set_cert(leaf)], end="cut",
                                            headers={"X-NCA-Event-Cursor": "0"}))
                watch = self.cluster(fake).watch(cursor=0)
                iterator = iter(watch)
                self.assertEqual(next(iterator).id, 1)
                baseline = fake.accepted
                with self.assertRaises(nca.TransportError) as raised:
                    next(iterator)
                self.assertIs(type(raised.exception), nca.TransportError)
                self.assertEqual(fake.accepted - baseline, 1, "one attempt, not five")
                self.assertEqual(len(fake.requests_to(PATH)), 1)
                with self.assertRaises(StopIteration):
                    next(iterator)

    def test_pyft_012_closing_the_client_while_the_watch_waits_to_reconnect_ends_it_at_once(self) -> None:
        """A wait of 2 s between two attempts is cut short by ``client.close()``: ``TransportError`` within a second and no
        further attempt."""
        self.fake.on("GET", PATH, opening(ev(1)), unavailable())
        client = self.cluster()
        with mock.patch.object(events_module, "_RECONNECT_FIRST", 2.0), mock.patch.object(events_module, "_RECONNECT_MAX", 2.0):
            watch = client.watch(cursor=0)
            outcome: list[Any] = []
            thread = threading.Thread(target=lambda: outcome.extend(take(watch, 2, timeout=20)), daemon=True)
            thread.start()
            deadline = time.monotonic() + 10
            while len(self.fake.requests_to(PATH)) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.2)  # inside the 2 s wait
            started = time.monotonic()
            client.close()
            thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertEqual(outcome[0].id, 1)
        self.assertIs(type(outcome[1]), nca.TransportError)
        self.assertEqual(len(self.fake.requests_to(PATH)), 2, "no attempt after the close")
        with self.assertRaises(StopIteration):
            next(iter(watch))

    def test_negative_control_pyft_012_without_the_close_the_same_watch_goes_on_to_the_next_attempt(self) -> None:
        """The wait of the test above is real: left alone, the watch makes its second attempt after about 2 s."""
        self.fake.on("GET", PATH, opening(ev(1)), unavailable())
        client = self.cluster()
        with mock.patch.object(events_module, "_RECONNECT_FIRST", 0.6), mock.patch.object(events_module, "_RECONNECT_MAX", 0.6):
            watch = client.watch(cursor=0)
            iterator = iter(watch)
            self.assertEqual(next(iterator).id, 1)
            started = time.monotonic()
            threading.Thread(target=lambda: next(iterator, None), daemon=True).start()
            deadline = time.monotonic() + 5
            while len(self.fake.requests_to(PATH)) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreaterEqual(len(self.fake.requests_to(PATH)), 3)
            self.assertGreaterEqual(time.monotonic() - started, 0.5)
            watch.close()


class NoRepeatNoGapTests(FakeCase):
    TOTAL = 40

    def serve(self, sent: list[int], seen_cursors: list[tuple[int, int]]) -> None:
        """A server with events 1..TOTAL that mixes 503s, streams that end at once, and streams that replay the 2 events
        before the cursor (at-least-once) before 1-3 new ones; the last one holds."""
        state = {"n": 0}

        def route(request: Any) -> Any:
            state["n"] += 1
            cursor = int(request.query.get("cursor", ["0"])[0])
            seen_cursors.append((cursor, max(sent, default=0)))
            kind = state["n"] % 4
            if kind == 0 and cursor > 0:
                return unavailable()
            if kind == 1 and cursor > 0:
                return opening(end="close")
            start = max(1, cursor - 1)
            chosen = list(range(start, min(cursor + 1 + (state["n"] % 3) + 1, self.TOTAL + 1)))
            sent.extend(chosen)
            return opening(*[ev(i) for i in chosen], end="hold" if chosen[-1] >= self.TOTAL else "cut")

        self.fake.on("GET", PATH, route)

    def test_pyft_009_across_outages_and_replays_no_event_is_delivered_twice_or_skipped(self) -> None:
        sent: list[int] = []
        cursors: list[tuple[int, int]] = []
        self.serve(sent, cursors)
        with short_waits():
            watch = self.cluster().watch(cursor=0)
            got = take(watch, self.TOTAL)
            watch.close()
        self.assertEqual([e.id for e in got], list(range(1, self.TOTAL + 1)), "each id once, in order")
        self.assertGreater(len(sent), len(set(sent)), "control: the server did replay events the watch had already delivered")
        self.assertGreaterEqual(len(cursors), 12, "many reconnects took place")
        for cursor, last_sent in cursors:
            self.assertEqual(cursor, last_sent, "every reconnect resumes from the last delivered id")

    def test_negative_control_pyft_009_the_replay_would_show_in_an_undeduplicated_reading(self) -> None:
        """The ids the server sent (what a watch without the 'already delivered' rule would yield) are not the ids the
        watch yielded: the check above compares them."""
        sent: list[int] = []
        self.serve(sent, [])
        with short_waits():
            watch = self.cluster().watch(cursor=0)
            got = take(watch, self.TOTAL)
            watch.close()
        self.assertNotEqual(sent[: len(got)], [e.id for e in got])


class FollowedLogTests(FakeCase):
    """What the SDK does when a followed log breaks: nothing. v2.md 13.2 says logs are best effort and the SDK
    (``LogStream``) does not reconnect them; a broken connection raises ``TransportError``."""

    def lines(self, first: int, last: int) -> list[dict[str, Any]]:
        return [dict(fx.LOG_LINE, message=f"line {i}") for i in range(first, last + 1)]

    def test_pycor_019_a_followed_log_that_breaks_raises_transport_error_and_is_not_resumed(self) -> None:
        self.fake.on("GET", "/v2/apps/web/logs", Stream(self.lines(1, 5), end="cut"), Stream(self.lines(6, 9), end="close"))
        with self.cluster().apps.logs("web", follow=True) as logs:
            got: list[str] = []
            with self.assertRaises(nca.TransportError) as raised:
                for log in logs:
                    got.append(log.message)
            self.assertEqual(got, [f"line {i}" for i in range(1, 6)], "every line before the break, once, in order")
            self.assertIs(type(raised.exception), nca.TransportError)
            self.assertEqual(list(logs), [], "finished after the error")
        self.assertEqual(len(self.fake.requests_to("/v2/apps/web/logs")), 1, "no second connection")

    def test_pycor_019_a_followed_log_that_ends_cleanly_ends_the_iteration_without_a_second_request(self) -> None:
        self.fake.on("GET", "/v2/apps/web/logs", Stream(self.lines(1, 3), end="close"), Stream(self.lines(4, 6), end="close"))
        with self.cluster().apps.logs("web", follow=True) as logs:
            self.assertEqual([log.message for log in logs], ["line 1", "line 2", "line 3"])
        self.assertEqual(len(self.fake.requests_to("/v2/apps/web/logs")), 1)

    def test_negative_control_pycor_019_the_watch_does_reconnect_where_the_log_does_not(self) -> None:
        """The same cut that ends the log above is repaired by a watch (the two behave differently, on purpose)."""
        self.fake.on("GET", PATH, opening(ev(1)), opening(ev(2), end="hold", cursor=1))
        with short_waits():
            watch = self.cluster().watch(cursor=0)
            self.assertEqual([e.id for e in take(watch, 2)], [1, 2])
            watch.close()
        self.assertEqual(len(self.fake.requests_to(PATH)), 2)


if __name__ == "__main__":
    unittest.main()
