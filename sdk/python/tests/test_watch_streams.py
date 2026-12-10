"""NDJSON streams and ``Cluster.watch``: reconnects, expired cursors, unknown events, closing, memory.

Records covered: PYFT-008*, PYFT-009, PYFT-010, PYEDGE-012, PYEDGE-011, PYCOR-020 (the client half),
PYEDGE-001 (watch), PYSEC-003 (streams), PYCMP-003 (stream errors).

Streams are driven through ``cluster.watch()`` (public) and ``cluster._transport.stream()`` (the
call every log method will use).
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import asyncio
import itertools
import os
import random
import threading
import time
import tracemalloc
import unittest
from unittest import mock

import nabedra_container_apps as nca
from nabedra_container_apps import events as events_module
from support import FakeCase, Gate, Raw, Reply, Stream, error, exception_text, leaks, ok

CLUSTER = "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10"
SLOW = os.environ.get("NCA_SLOW") == "1"


def ev(i: int, type_: str = "app.created", **extra: object) -> dict:
    return {"id": i, "cursor": i, "type": type_, "timestamp": 1700000000000 + i, "cluster_id": CLUSTER,
            "app_id": "web", "machine_id": None, "data": {"n": i}, **extra}


def take(watch, n: int, timeout: float = 10.0) -> list:  # noqa: ANN001
    """The next ``n`` events of a watch, with a watchdog so a hang fails the test instead of the run."""
    out: list = []
    done = threading.Event()

    def run() -> None:
        try:
            for event in watch:
                out.append(event)
                if len(out) >= n:
                    break
        except BaseException as error_:  # noqa: BLE001
            out.append(error_)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    if not done.wait(timeout):
        watch.close()
        raise AssertionError(f"the watch hung after {len(out)} events")
    return out


class WatchBasicsTests(FakeCase):
    def test_pycor_020_events_arrive_in_order_with_the_request_the_docs_describe(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1), ev(2), ev(3)], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        with self.cluster().watch(events=["app.*", "capacity.needed"], cursor=0) as watch:
            got = take(watch, 3)
        self.assertEqual([e.id for e in got], [1, 2, 3])
        request = self.fake.requests_to("/v2/events")[0]
        self.assertEqual(request.method, "GET")
        self.assertEqual(request.query["follow"], ["true"])
        self.assertEqual(request.query["types"], ["app.*,capacity.needed"])
        self.assertEqual(request.query["cursor"], ["0"])
        self.assertEqual(request.headers["accept"], "application/x-ndjson")
        self.assertEqual(request.headers["x-nca-api-version"], "2")

    def test_pycor_020_without_a_cursor_none_is_sent_and_the_header_cursor_is_used(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(11)], end="cut", headers={"X-NCA-Event-Cursor": "10"}),
                     Stream([ev(12)], end="hold"))
        with self.cluster().watch() as watch:
            got = take(watch, 2)
        self.assertEqual([e.id for e in got], [11, 12])
        first, second = self.fake.requests_to("/v2/events")
        self.assertNotIn("cursor", first.query)
        self.assertNotIn("types", first.query)
        self.assertEqual(second.query["cursor"], ["11"])

    def test_pycor_020_a_stream_that_breaks_before_the_server_named_a_cursor_raises_instead_of_skipping(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([], end="cut"))
        watch = self.cluster().watch()
        got = take(watch, 1)
        self.assertIsInstance(got[0], nca.TransportError)
        self.assertEqual(len(self.fake.requests_to("/v2/events")), 1, "no blind reconnect from 'now'")

    def test_pyedge_012_unknown_types_blank_lines_and_odd_lines(self) -> None:
        types = ["machine.hibernated", "x.y", "t" * 200, "tipo.über-漢字", "e.empty-data"]
        items: list = [""]
        expected = []
        for i in range(1, 101):
            type_ = types[i % 5] if i % 5 == 0 or i % 5 == 3 else "app.created"
            if i % 5 == 3:
                type_ = types[(i // 5) % 5]
            expected.append((i, type_))
            line = ev(i, type_)
            if type_ == "e.empty-data":
                line["data"] = {}
            items += [line, ""] if i % 7 == 0 else [line]
            if i % 13 == 0:
                items.append({"keepalive": True})  # not an event: skipped without moving the cursor
        self.assertGreaterEqual(sum(t in types for _, t in expected), 20)
        self.fake.on("GET", "/v2/events", Stream(items, end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        watch = self.cluster().watch()
        got = take(watch, 100)
        self.assertEqual([(e.id, e.type) for e in got], expected)
        self.assertEqual(watch.cursor, 100)
        watch.close()

    def test_pyedge_012_async_watch_yields_the_same_events(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1, "x.y"), "", ev(2, "machine.hibernated")], end="hold",
                                                  headers={"X-NCA-Event-Cursor": "0"}))
        watch = self.cluster().watch()

        async def main() -> list[tuple[int, str]]:
            out = []
            async for event in watch:
                out.append((event.id, event.type))
                if len(out) == 2:
                    break
            return out

        self.assertEqual(asyncio.run(asyncio.wait_for(main(), 10)), [(1, "x.y"), (2, "machine.hibernated")])
        watch.close()

    def test_pycor_020_a_malformed_event_line_ends_the_watch_with_transport_error(self) -> None:
        for label, line in {"id string": {**ev(1), "id": "1"}, "no type": {"id": 1, "timestamp": 0, "cluster_id": "c"},
                            "data list": {**ev(1), "data": [1]}}.items():
            with self.subTest(label):
                fake = self.new_fake()
                fake.on("GET", "/v2/events", Stream([line], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
                got = take(self.cluster(fake).watch(), 1)
                self.assertIsInstance(got[0], nca.TransportError)

    def test_pycor_020_arguments_are_validated_before_any_request(self) -> None:
        cluster = self.cluster()
        bad = [dict(events="app.*"), dict(events=b"app.*"), dict(events=["a,b"]), dict(events=[""]), dict(events=[5]),
               dict(events=["a b"]), dict(events=[f"t{i}.x" for i in range(65)]), dict(events=5), dict(cursor=-1),
               dict(cursor=True), dict(cursor="5"), dict(cursor=1.5)]
        for kw in bad:
            with self.subTest(str(kw)[:40]), self.assertRaises(nca.ValidationError):
                cluster.watch(**kw)
        self.assertEqual(self.fake.requests, [])
        # Control: 64 types is the limit and is accepted; a filter naming an unknown type is sent as given.
        self.fake.on("GET", "/v2/events", Stream([], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        watch = cluster.watch(events=[f"t{i}.x" for i in range(64)] + [])
        watch.close()
        odd = cluster.watch(events=["no.such.type", "weird.*"])
        odd.close()
        self.assertEqual(self.fake.requests_to("/v2/events")[-1].query["types"], ["no.such.type,weird.*"])

    def test_pyedge_001_a_watch_of_a_closed_client_fails_without_io(self) -> None:
        cluster = self.cluster()
        cluster.close()
        with self.assertRaises(nca.TransportError):
            cluster.watch()
        self.assertEqual(self.fake.requests, [])


class ReconnectTests(FakeCase):
    TOTAL = 30

    def serve(self, rng: random.Random, replay: bool) -> None:
        """A server holding events 1..TOTAL: each connection delivers 1-3 events after the cursor, then cuts; the last holds."""

        def route(request):  # noqa: ANN001
            after = int(request.query.get("cursor", ["0"])[0])
            n = rng.randint(1, 3)
            start = max(1, after - 1) if replay else after + 1  # at-least-once: replay one event already delivered
            if replay and after >= 1:
                n += 2  # the replayed event, the last delivered one, and then 1-3 new ones
            chosen = list(range(start, min(start + n, self.TOTAL + 1)))
            end = "hold" if chosen and chosen[-1] >= self.TOTAL else "cut"
            return Stream([ev(i) for i in chosen], end=end, headers={"X-NCA-Event-Cursor": "0"})

        self.fake.on("GET", "/v2/events", route)

    def test_pyft_009_cut_streams_resume_with_no_gap_and_no_repeat(self) -> None:
        for seed in range(20):
            for replay in (False, True):
                with self.subTest(seed=seed, replay=replay):
                    fake = self.new_fake()
                    self.fake = fake
                    self.serve(random.Random(seed), replay)
                    cluster = self.cluster(fake)
                    watch = cluster.watch(cursor=0)
                    got = take(watch, self.TOTAL)
                    watch.close()
                    self.assertEqual([e.id for e in got], list(range(1, self.TOTAL + 1)))
                    cursors = [int(r.query["cursor"][0]) for r in fake.requests_to("/v2/events")]
                    self.assertEqual(cursors[0], 0)
                    self.assertGreaterEqual(len(cursors), 10, "many reconnections took place")
                    self.assertEqual(cursors, sorted(cursors), "every reconnect uses the last delivered cursor, never the original")

    def test_pyft_009_reconnecting_with_the_original_cursor_would_repeat_events(self) -> None:
        """Negative control of the rubric: the check above compares each reconnect's cursor with the last id."""
        self.serve(random.Random(1), replay=False)
        watch = self.cluster().watch(cursor=0)
        take(watch, 10)
        watch.close()
        self.assertTrue(any(int(r.query["cursor"][0]) > 0 for r in self.fake.requests_to("/v2/events")))

    def test_pyft_009_event_split_across_a_reconnect_after_event_50_resumes_at_51(self) -> None:
        self.fake.on("GET", "/v2/events",
                     Stream([ev(i) for i in range(1, 51)], end="cut", headers={"X-NCA-Event-Cursor": "0"}),
                     Stream([ev(i) for i in range(51, 101)], end="hold", headers={"X-NCA-Event-Cursor": "50"}))
        watch = self.cluster().watch(cursor=0)
        got = take(watch, 100)
        watch.close()
        self.assertEqual([e.id for e in got], list(range(1, 101)))
        self.assertEqual([r.query["cursor"] for r in self.fake.requests_to("/v2/events")], [["0"], ["50"]])

    def test_pyft_009_clean_end_of_a_follow_stream_also_reconnects(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="close", headers={"X-NCA-Event-Cursor": "0"}),
                     Stream([ev(2)], end="hold", headers={"X-NCA-Event-Cursor": "1"}))
        watch = self.cluster().watch(cursor=0)
        self.assertEqual([e.id for e in take(watch, 2)], [1, 2])
        watch.close()

    @unittest.expectedFailure
    def test_pyft_009_gives_up_with_transport_error_after_5_failed_attempts(self) -> None:
        # PRODUCT: docs/api/v2.md 13.1 ("SDK Watch ... reconnects ... within the 6.2 budget") and 6.2 (at most 5 attempts
        # and 5 minutes, back-off 0.5/1/2/4 s) with decision 34 (PYFT-009); events.py Watch._reconnect (_RECONNECT_ATTEMPTS
        # = 30, _RECONNECT_FIRST = 0.5, _RECONNECT_MAX = 5.0) makes 30 attempts with waits up to 5 s, about 2 minutes.
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="cut", headers={"X-NCA-Event-Cursor": "0"}))
        with mock.patch.object(events_module, "_RECONNECT_FIRST", 0.001), mock.patch.object(events_module, "_RECONNECT_MAX", 0.003):
            watch = self.cluster().watch(cursor=0)
            iterator = iter(watch)
            self.assertEqual(next(iterator).id, 1)
            self.fake.refuse_tls = True
            baseline = self.fake.accepted
            started = time.monotonic()
            with self.assertRaises(nca.TransportError):
                next(iterator)
            self.assertLess(time.monotonic() - started, 30)
        self.assertEqual(self.fake.accepted - baseline, 5, "at most 5 consecutive attempts (v2.md 6.2)")

    def test_negative_control_pyft_009_the_watch_gives_up_with_transport_error_when_nothing_answers(self) -> None:
        """Whatever the budget, a watch whose endpoint refuses every connection ends with ``TransportError`` and does
        not retry for ever: the attempts are counted and bounded (the expected failure above is about their number)."""
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="cut", headers={"X-NCA-Event-Cursor": "0"}))
        with mock.patch.object(events_module, "_RECONNECT_FIRST", 0.001), mock.patch.object(events_module, "_RECONNECT_MAX", 0.003):
            watch = self.cluster().watch(cursor=0)
            iterator = iter(watch)
            self.assertEqual(next(iterator).id, 1)
            self.fake.refuse_tls = True
            baseline = self.fake.accepted
            with self.assertRaises(nca.TransportError):
                next(iterator)
        attempts = self.fake.accepted - baseline
        self.assertGreaterEqual(attempts, 1)
        self.assertLessEqual(attempts, 30)

    @unittest.skipUnless(SLOW, "about 2 minutes against the current SDK: NCA_SLOW=1")
    @unittest.expectedFailure
    def test_pyft_009_the_real_reconnect_schedule_is_the_6_2_budget(self) -> None:
        # PRODUCT: as above (events.py Watch._reconnect): the real schedule takes about 2 minutes and 30 attempts; the
        # 6.2 schedule is 5 attempts with 0.5, 1, 2 and 4 s waits (7.5 s plus up to 20 % jitter, 9 s at most).
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="cut", headers={"X-NCA-Event-Cursor": "0"}))
        watch = self.cluster().watch(cursor=0)
        iterator = iter(watch)
        self.assertEqual(next(iterator).id, 1)
        self.fake.refuse_tls = True
        baseline = self.fake.accepted
        started = time.monotonic()
        with self.assertRaises(nca.TransportError):
            next(iterator)
        elapsed = time.monotonic() - started
        self.assertEqual(self.fake.accepted - baseline, 5)
        self.assertTrue(7 < elapsed < 12, elapsed)

    def test_pyft_009_a_failed_reconnect_that_recovers_resumes_where_it_stopped(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1), ev(2)], end="cut", headers={"X-NCA-Event-Cursor": "0"}),
                     Stream([ev(3)], end="hold", headers={"X-NCA-Event-Cursor": "2"}))
        with mock.patch.object(events_module, "_RECONNECT_FIRST", 0.01), mock.patch.object(events_module, "_RECONNECT_MAX", 0.02):
            watch = self.cluster().watch(cursor=0)
            iterator = iter(watch)
            self.assertEqual([next(iterator).id, next(iterator).id], [1, 2])
            self.fake.refuse_tls = True
            threading.Timer(0.3, lambda: setattr(self.fake, "refuse_tls", False)).start()
            self.assertEqual(next(iterator).id, 3)
            watch.close()


class CursorExpiredTests(FakeCase):
    def expired(self) -> Reply:
        return error(410, "cursor_expired", "cursor 5 is older than the oldest retained event 40")

    def test_pyft_010_a_new_watch_below_the_floor_raises_on_the_first_next(self) -> None:
        self.fake.on("GET", "/v2/events", self.expired())
        started = time.monotonic()
        watch = self.cluster().watch(cursor=5)
        with self.assertRaises(nca.CursorExpiredError) as raised:
            next(iter(watch))
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIs(type(raised.exception), nca.CursorExpiredError)
        self.assertNotIsInstance(raised.exception, nca.NotFoundError)
        self.assertIn("5", raised.exception.message)
        self.assertEqual(len(self.fake.requests_to("/v2/events")), 1, "no silent restart from a later event")

    def test_pyft_010_the_async_iteration_raises_too(self) -> None:
        self.fake.on("GET", "/v2/events", self.expired())
        watch = self.cluster().watch(cursor=5)

        async def main() -> None:
            async for _ in watch:
                self.fail("no event may be yielded")

        with self.assertRaises(nca.CursorExpiredError):
            asyncio.run(asyncio.wait_for(main(), 5))

    def test_pyft_010_a_cursor_that_expires_while_reconnecting_raises_and_yields_nothing_past_the_gap(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1), ev(2), ev(3)], end="cut", headers={"X-NCA-Event-Cursor": "0"}), self.expired())
        watch = self.cluster().watch(cursor=0)
        got = take(watch, 10)
        self.assertEqual([e.id for e in got[:3]], [1, 2, 3])
        self.assertIsInstance(got[3], nca.CursorExpiredError)
        self.assertEqual(len(got), 4)
        self.assertEqual(len(self.fake.requests_to("/v2/events")), 2)

    def test_pyft_010_the_watch_is_finished_after_a_cursor_expired_on_reconnect(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="cut", headers={"X-NCA-Event-Cursor": "0"}), self.expired())
        watch = self.cluster().watch(cursor=0)
        got = take(watch, 10)
        self.assertIsInstance(got[-1], nca.CursorExpiredError)
        with self.assertRaises(StopIteration):
            next(iter(watch))
        self.assertEqual(len(self.fake.requests_to("/v2/events")), 2)

    def test_pyft_010_an_error_line_in_the_stream_raises_the_mapped_error_and_ends_the_watch(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1), {"error": {"code": "cursor_expired", "message": "trimmed past you", "request_id": "req_x"}},
                                                  ev(99)], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
        got = take(self.cluster().watch(cursor=0), 5)
        self.assertEqual(got[0].id, 1)
        self.assertIs(type(got[1]), nca.CursorExpiredError)
        self.assertEqual(got[1].request_id, "req_x")
        self.assertEqual(len(got), 2, "event 99 after the error is never yielded")
        self.assertEqual(len(self.fake.requests_to("/v2/events")), 1)

    def test_pycmp_002_error_lines_map_like_error_answers(self) -> None:
        for code, cls in (("unavailable", nca.UnavailableError), ("forbidden", nca.ForbiddenError), ("internal", nca.ContainerAppsError),
                          ("conflict", nca.ConflictError), ("weird", nca.ContainerAppsError)):
            with self.subTest(code):
                fake = self.new_fake()
                fake.on("GET", "/v2/events", Stream([{"error": {"code": code, "message": "m"}}], end="hold", headers={"X-NCA-Event-Cursor": "0"}))
                got = take(self.cluster(fake).watch(cursor=0), 1)
                self.assertIs(type(got[0]), cls)

    def test_pyft_010_the_error_status_before_the_stream_maps_like_any_answer(self) -> None:
        for status, code, cls in ((401, "unauthenticated", nca.AuthenticationError), (403, "forbidden", nca.ForbiddenError),
                                  (400, "invalid", nca.ValidationError)):
            with self.subTest(code):
                fake = self.new_fake()
                fake.on("GET", "/v2/events", error(status, code, "no"))
                with self.assertRaises(cls):
                    next(iter(self.cluster(fake).watch(cursor=0)))
                self.assertEqual(len(fake.requests_to("/v2/events")), 1)


class ClosingTests(FakeCase):
    def hold(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="hold", headers={"X-NCA-Event-Cursor": "0"}))

    def test_pyft_008_close_from_another_thread_ends_the_loop_within_two_seconds(self) -> None:
        self.hold()
        watch = self.cluster().watch(cursor=0)
        result: dict[str, object] = {}

        def loop() -> None:
            try:
                result["ids"] = [e.id for e in watch]
            except BaseException as error_:  # noqa: BLE001
                result["error"] = error_

        thread = threading.Thread(target=loop)
        thread.start()
        deadline = time.monotonic() + 5
        while self.fake.open_connections < 1 and time.monotonic() < deadline:
            time.sleep(0.02)
        time.sleep(0.2)
        started = time.monotonic()
        watch.close()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(result, {"ids": [1]})
        self.assertTrue(self.fake.wait_open_connections(0, 2.0), "the stream's connection is released")
        watch.close()  # twice does nothing
        with self.assertRaises(StopIteration):
            next(watch)

    def test_pyft_008_close_from_another_task_ends_the_async_loop(self) -> None:
        self.hold()
        watch = self.cluster().watch(cursor=0)

        async def main() -> list[int]:
            got: list[int] = []

            async def reader() -> None:
                async for event in watch:
                    got.append(event.id)

            task = asyncio.create_task(reader())
            await asyncio.sleep(0.5)
            started = time.monotonic()
            watch.close()
            await asyncio.wait_for(task, 2.0)
            self.assertLess(time.monotonic() - started, 2.0)
            return got

        self.assertEqual(asyncio.run(main()), [1])
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))

    def test_pyft_008_leaving_the_with_block_closes_the_connection(self) -> None:
        self.hold()
        with self.cluster().watch(cursor=0) as watch:
            self.assertEqual(take(watch, 1)[0].id, 1)
            self.assertEqual(self.fake.open_connections, 1)
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))

    def test_pyft_008_closing_the_client_ends_the_watch_with_transport_error(self) -> None:
        self.hold()
        cluster = self.cluster()
        watch = cluster.watch(cursor=0)
        self.assertEqual(take(watch, 1)[0].id, 1)
        blocked: list = []
        thread = threading.Thread(target=lambda: blocked.append(take(watch, 1, 5)[0]))
        thread.start()
        time.sleep(0.3)
        started = time.monotonic()
        cluster.close()
        thread.join(5)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertIsInstance(blocked[0], nca.TransportError)
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))

    def test_pyft_012_closing_the_client_leaves_the_stream_server_side_untouched(self) -> None:
        """Close is local: the fake saw one request and no further call (nothing is stopped or sent on close)."""
        self.hold()
        cluster = self.cluster()
        watch = cluster.watch(cursor=0)
        take(watch, 1)
        before = len(self.fake.requests)
        cluster.close()
        self.assertEqual(len(self.fake.requests), before)


class StreamTests(FakeCase):
    def lines(self, n: int, size: int = 20) -> list[dict]:
        return [{"n": i, "pad": "x" * size} for i in range(n)]

    def test_pyft_008_clean_close_yields_every_line_then_stops(self) -> None:
        rng = random.Random(8)
        cluster = self.cluster()
        for i in range(20):
            n = rng.choice([1, 2, 5, 50, 500, 5000, 3, 17, 1000, 4999])
            with self.subTest(i, lines=n):
                self.fake.on("GET", f"/v2/s{i}", Stream(self.lines(n), end="close"))
                got = list(cluster._transport.stream(f"/v2/s{i}", query={"follow": True}))
                self.assertEqual([x["n"] for x in got], list(range(n)))

    def test_pyft_008_a_stream_that_breaks_without_the_clean_close_raises_transport_error(self) -> None:
        cluster = self.cluster()
        rng = random.Random(9)
        for i in range(20):
            n = rng.choice([0, 1, 5, 50, 500])
            with self.subTest(i, lines=n):
                self.fake.on("GET", f"/v2/c{i}", Stream(self.lines(n), end="cut"))
                seen = []
                with self.assertRaises(nca.TransportError):
                    for item in cluster._transport.stream(f"/v2/c{i}", query={"follow": True}):
                        seen.append(item["n"])
                self.assertEqual(seen, list(range(n)), "every line before the break was delivered first")

    def test_pyft_008_a_stream_cut_inside_a_line_raises_transport_error(self) -> None:
        self.fake.on("GET", "/v2/c", Stream([{"n": 1}, b'{"n": 2, "pa'], end="cut"))
        seen = []
        with self.assertRaises(nca.TransportError):
            for item in self.cluster()._transport.stream("/v2/c"):
                seen.append(item["n"])
        self.assertEqual(seen, [1])

    def test_pyft_008_breaking_out_of_the_loop_releases_the_connection_within_two_seconds(self) -> None:
        self.fake.on("GET", "/v2/s", Stream(self.lines(10), end="hold"))
        stream = self.cluster()._transport.stream("/v2/s")
        count = 0
        for _ in stream:
            count += 1
            if count == 10:
                break
        started = time.monotonic()
        stream.close()
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))
        self.assertLess(time.monotonic() - started, 2.0)
        stream.close()
        self.assertEqual(list(stream), [])

    def test_pyft_008_a_stream_in_a_with_block_is_released(self) -> None:
        self.fake.on("GET", "/v2/s", Stream(self.lines(3), end="hold"))
        with self.cluster()._transport.stream("/v2/s") as stream:
            self.assertEqual(next(stream)["n"], 0)
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))

    def test_pyft_008_close_from_another_thread_ends_a_blocked_iteration(self) -> None:
        self.fake.on("GET", "/v2/s", Stream([{"n": 0}], end="hold"))
        stream = self.cluster()._transport.stream("/v2/s")
        out: list = []
        thread = threading.Thread(target=lambda: out.extend(item["n"] for item in stream))
        thread.start()
        time.sleep(0.4)
        started = time.monotonic()
        stream.close()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(out, [0])

    def test_pycmp_003_keepalive_blank_lines_are_skipped_and_do_not_end_the_stream(self) -> None:
        self.fake.on("GET", "/v2/s", Stream(["", {"n": 1}, "", "", "   ", b"\r\n", {"n": 2}], end="close"))
        self.assertEqual([x["n"] for x in self.cluster()._transport.stream("/v2/s")], [1, 2])

    def test_pycmp_003_non_json_lines_raise_transport_error(self) -> None:
        for line in ("not json", "{nope", "☃", '{"a": '):
            with self.subTest(line):
                fake = self.new_fake()
                fake.on("GET", "/v2/s", Stream([{"n": 1}, line, {"n": 3}], end="close"))
                seen = []
                with self.assertRaises(nca.TransportError):
                    for item in self.cluster(fake)._transport.stream("/v2/s"):
                        seen.append(item["n"])
                self.assertEqual(seen, [1])

    def test_pycmp_003_invalid_utf8_line_raises_a_typed_error(self) -> None:
        self.fake.on("GET", "/v2/s", Stream([{"n": 1}, b'{"a": "\xff"}\n'], end="close"))
        with self.assertRaises(nca.ContainerAppsError):
            list(self.cluster()._transport.stream("/v2/s"))

    def test_pycmp_003_a_deeply_nested_line_raises_a_typed_error(self) -> None:
        self.fake.on("GET", "/v2/s", Stream([{"n": 1}, "[" * 1_000_000 + "]" * 1_000_000], end="close"))
        with self.assertRaises(nca.ContainerAppsError):
            list(self.cluster()._transport.stream("/v2/s"))

    def test_pycmp_002_an_error_line_ends_the_stream_with_the_mapped_error_and_nothing_follows(self) -> None:
        self.fake.on("GET", "/v2/s", Stream([{"n": 1}, {"error": {"code": "not_found", "message": "pod gone", "request_id": "req_9"}}, {"n": 3}], end="close"))
        stream = self.cluster()._transport.stream("/v2/s")
        self.assertEqual(next(stream)["n"], 1)
        with self.assertRaises(nca.NotFoundError) as raised:
            next(stream)
        self.assertEqual((raised.exception.code, raised.exception.request_id), ("not_found", "req_9"))
        self.assertEqual(list(stream), [], "after the error the stream is finished")

    def test_pysec_004_error_lines_redact_the_key(self) -> None:
        key = self.fake.api_key
        self.fake.on("GET", "/v2/s", Stream([{"error": {"code": "internal", "message": f"bad bearer {key.text}"}}], end="close"))
        with self.assertRaises(nca.ContainerAppsError) as raised:
            list(self.cluster()._transport.stream("/v2/s"))
        self.assertEqual(leaks(exception_text(raised.exception), key.leak_markers), [])

    def test_pycor_001_errors_before_the_stream_starts_map_like_answers(self) -> None:
        for status, code, cls in ((404, "not_found", nca.NotFoundError), (409, "conflict", nca.ConflictError),
                                  (500, "internal", nca.ContainerAppsError)):
            with self.subTest(code):
                fake = self.new_fake()
                fake.on("GET", "/v2/s", error(status, code, "no"))
                with self.assertRaises(cls):
                    self.cluster(fake)._transport.stream("/v2/s")
                self.assertEqual(len(fake.requests_to("/v2/s")), 1)

    def test_pyft_002_the_idle_limit_is_a_resumable_break(self) -> None:
        """No line at all for idle_timeout seconds is a broken connection (v2.md section 13 says 45 s;
        the argument lets the test use half a second)."""
        self.fake.on("GET", "/v2/s", Stream([{"n": 1}], end="hold"))
        stream = self.cluster()._transport.stream("/v2/s", idle_timeout=0.5)
        self.assertEqual(next(stream)["n"], 1)
        started = time.monotonic()
        with self.assertRaises(nca.TransportError):
            next(stream)
        self.assertTrue(0.4 < time.monotonic() - started < 3.0)
        self.assertTrue(stream.broken)
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))

    def test_pyft_002_keepalives_keep_a_quiet_stream_alive(self) -> None:
        items: list = []
        for _ in range(8):
            items += [0.2, ""]
        self.fake.on("GET", "/v2/s", Stream(items + [{"n": 9}], end="close"))
        started = time.monotonic()
        got = list(self.cluster()._transport.stream("/v2/s", idle_timeout=0.6))
        self.assertEqual(got, [{"n": 9}])
        self.assertGreater(time.monotonic() - started, 1.4, "longer than the idle limit, kept alive by blank lines")

    @unittest.skipUnless(SLOW, "45 s: NCA_SLOW=1")
    def test_pyft_002_a_watch_treats_45_seconds_of_silence_as_a_break_and_reconnects(self) -> None:
        self.fake.on("GET", "/v2/events", Stream([ev(1)], end="hold", headers={"X-NCA-Event-Cursor": "0"}),
                     Stream([ev(2)], end="hold", headers={"X-NCA-Event-Cursor": "1"}))
        watch = self.cluster().watch(cursor=0)
        started = time.monotonic()
        self.assertEqual([e.id for e in take(watch, 2, 70)], [1, 2])
        self.assertTrue(44 < time.monotonic() - started < 52)
        watch.close()

    def test_pysec_003_a_stream_that_is_redirected_raises_without_following(self) -> None:
        other = self.new_fake()
        self.fake.on("GET", "/v2/s", Reply(307, headers={"Location": other.endpoint + "/v2/s"}))
        with self.assertRaises(nca.TransportError):
            self.cluster()._transport.stream("/v2/s")
        self.assertEqual(other.accepted, 0)


class MemoryTests(FakeCase):
    def test_pyedge_011_the_first_record_arrives_before_the_rest_of_the_stream(self) -> None:
        gate = Gate()
        self.fake.on("GET", "/v2/s", Stream([{"n": 1}, gate, {"n": 2}], end="close"))
        stream = self.cluster()._transport.stream("/v2/s")
        started = time.monotonic()
        self.assertEqual(next(stream), {"n": 1})
        self.assertLess(time.monotonic() - started, 2.0)
        gate.open()
        self.assertEqual(next(stream), {"n": 2})

    def test_pyedge_011_a_16_kib_line_arrives_whole(self) -> None:
        text = "L" * (16 * 1024)
        self.fake.on("GET", "/v2/s", Stream([{"line": text}], end="close"))
        self.assertEqual(list(self.cluster()._transport.stream("/v2/s")), [{"line": text}])

    def test_pyedge_011_a_long_stream_is_read_in_bounded_memory(self) -> None:
        """16 MiB of 100-byte numbered lines: every line comes out in order and the peak stays far
        under the stream's size (a build that reads the whole body first would peak above 16 MiB)."""
        total = 16 * 1024 * 1024 // 100
        pad = "x" * 70
        chunk = b"".join(('{"n": %d, "pad": "%s"}\n' % (i, pad)).encode() for i in range(1000))
        batches = total // 1000
        self.fake.on("GET", "/v2/s", Stream([b"".join(
            ('{"n": %d, "pad": "%s"}\n' % (b * 1000 + i, pad)).encode() for i in range(1000)) for b in range(batches)], end="close"))
        stream = self.cluster()._transport.stream("/v2/s")
        self.assertGreater(len(chunk) * batches, 14 * 1024 * 1024)
        tracemalloc.start()
        try:
            count = 0
            last = -1
            for item in stream:
                assert item["n"] == last + 1
                last = item["n"]
                count += 1
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(count, batches * 1000)
        self.assertLess(peak, 12 * 1024 * 1024, f"peak {peak / 2**20:.1f} MiB while streaming ~16 MiB")

    def test_pyedge_011_more_than_16_mib_without_a_line_end_raises_transport_error_in_bounded_memory(self) -> None:
        block = b"a" * (1024 * 1024)
        self.fake.on("GET", "/v2/s", Stream([b'{"n": 0}\n'] + [block] * 20, end="close"))
        stream = self.cluster()._transport.stream("/v2/s")
        tracemalloc.start()
        try:
            self.assertEqual(next(stream), {"n": 0})
            with self.assertRaises(nca.TransportError) as raised:
                next(stream)
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertIn("too long", raised.exception.message)
        self.assertLess(peak, 40 * 1024 * 1024, f"peak {peak / 2**20:.1f} MiB")


if __name__ == "__main__":
    unittest.main()
