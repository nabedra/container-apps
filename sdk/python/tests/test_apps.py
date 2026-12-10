"""``apps.logs`` and ``crons.runs.logs``: arguments on the wire, records as they arrive, and the end of the stream.

Records covered (launch blockers marked *): PYFT-008* (a clean close ends the iterator, a broken stream raises
``TransportError`` and is not resumed, leaving the loop releases the connection within 2 s), PYEDGE-011*
(the first record arrives before the rest of the stream), PYFT-006* (a cut log stream never ends as if it
were complete), PYCOR-017, PYCOR-016, PYEDGE-001 (a closed client), PYCMP-002 (errors before the stream);
plan acceptance SDK-11 (logs).

``cluster.watch`` (cursor resume, ``cursor_expired``) is covered end to end by ``test_watch_streams.py``;
this module drives the log iterators of the collections.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import gc
import threading
import time
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, Gate, Stream, error, fast_backoff, unavailable
from support import fixtures as fx

APP_LOGS = "/v2/apps/web/logs"
RUN_LOGS = "/v2/runs/r-0001f3/logs"


def line(i: int, stream: str = "stdout") -> dict[str, Any]:
    return dict(fx.LOG_LINE, message=f"line {i}", stream=stream, timestamp=1765275243000 + i)


def collect(stream: Any, n: int, timeout: float = 5.0) -> list[Any]:
    out: list[Any] = []
    done = threading.Event()

    def run() -> None:
        try:
            for item in stream:
                out.append(item)
                if len(out) >= n:
                    break
        except BaseException as caught:  # noqa: BLE001
            out.append(caught)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    if not done.wait(timeout):
        stream.close()
        raise AssertionError(f"the stream hung after {len(out)} records")
    return out


class AppLogsTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def request(self) -> Any:
        return self.fake.api_requests(path=APP_LOGS)[0]

    def test_pycor_016_default_logs_is_a_plain_get_with_no_query(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(1)]))
        list(self.client.apps.logs("web"))
        request = self.request()
        self.assertEqual((request.method, request.query), ("GET", {}))
        self.assertIsNone(request.key)
        self.assertEqual(request.headers["x-nca-api-version"], "2")

    def test_pycor_016_every_argument_goes_on_the_wire_as_given(self) -> None:
        cases = [
            ({"follow": True}, {"follow": ["true"]}),
            ({"pod_id": "web:0:12"}, {"pod_id": ["web:0:12"]}),
            ({"tail": 0}, {"tail": ["0"]}),
            ({"tail": 200}, {"tail": ["200"]}),
            ({"stream": "stderr"}, {"stream": ["stderr"]}),
            ({"stream": "stdout"}, {"stream": ["stdout"]}),
            ({"stream": "all"}, {}),
            ({"follow": True, "pod_id": "p1", "tail": 5, "stream": "stderr"}, {"follow": ["true"], "pod_id": ["p1"], "tail": ["5"], "stream": ["stderr"]}),
        ]
        for kwargs, query in cases:
            with self.subTest(kwargs):
                self.fake.requests.clear()
                self.fake.on("GET", APP_LOGS, Stream([]))
                list(self.client.apps.logs("web", **kwargs))
                self.assertEqual(self.request().query, query)

    def test_pycor_017_records_are_log_objects_with_the_documented_fields(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(1), line(2, "stderr"), dict(line(3), stream="syslog"), {"message": "bare"}]))
        logs = list(self.client.apps.logs("web"))
        self.assertTrue(all(type(log) is nca.Log for log in logs))
        self.assertEqual([log.message for log in logs], ["line 1", "line 2", "line 3", "bare"])
        self.assertEqual([log.stream for log in logs], ["stdout", "stderr", "unknown", "unknown"])
        self.assertEqual((logs[0].app_id, logs[0].pod_id), ("api", "api:0:4711"))
        self.assertIsNotNone(logs[0].timestamp)
        self.assertIsNone(logs[3].timestamp)

    def test_pyedge_011_a_follow_record_is_delivered_before_the_stream_ends(self) -> None:
        """PYEDGE-011*: the first record arrives while the server is still holding the rest back."""
        gate = Gate()
        self.fake.on("GET", APP_LOGS, Stream([line(1), gate, line(2)], end="close"))
        with self.client.apps.logs("web", follow=True) as stream:
            first = collect(stream, 1)
            self.assertEqual([log.message for log in first], ["line 1"])
            gate.open()
            rest = collect(stream, 1)
            self.assertEqual([log.message for log in rest], ["line 2"])

    def test_pyft_008_a_clean_close_ends_the_iterator_without_an_exception(self) -> None:
        for count in (0, 1, 7, 300):
            with self.subTest(count):
                self.fake.on("GET", APP_LOGS, Stream([line(i) for i in range(count)], end="close"))
                logs = list(self.client.apps.logs("web", follow=True))
                self.assertEqual(len(logs), count)
                self.assertTrue(self.fake.wait_open_connections(0, 2.0), "the server's end releases the connection")

    def test_pyft_008_a_broken_stream_raises_transport_error_after_the_lines_it_delivered(self) -> None:
        """PYFT-008*, PYFT-006*: a log stream that is cut never ends as if it were complete, and is not resumed."""
        self.fake.on("GET", APP_LOGS, Stream([line(1), line(2)], end="cut"), Stream([line(3)], end="close"))
        seen: list[str] = []
        with self.assertRaises(nca.TransportError):
            for log in self.client.apps.logs("web", follow=True):
                seen.append(log.message)
        self.assertEqual(seen, ["line 1", "line 2"])
        self.assertEqual(len(self.fake.api_requests(path=APP_LOGS)), 1, "no reconnect for logs")

    def test_pyft_006_a_line_cut_in_the_middle_raises_transport_error(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(1), b'{"message": "half a li'], end="cut"))
        seen: list[str] = []
        with self.assertRaises(nca.TransportError):
            for log in self.client.apps.logs("web"):
                seen.append(log.message)
        self.assertEqual(seen, ["line 1"])

    def test_pyft_008_leaving_the_loop_early_releases_the_connection_within_two_seconds(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(i) for i in range(10)], end="hold"))
        stream = self.client.apps.logs("web", follow=True)
        for count, _ in enumerate(stream, 1):
            if count == 3:
                break
        self.assertEqual(self.fake.open_connections, 1, "control: the stream holds a connection of its own")
        started = time.monotonic()
        stream.close()
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))
        self.assertLess(time.monotonic() - started, 2.0)
        stream.close()  # twice does nothing
        self.assertEqual(list(stream), [])
        self.assertIsNone(next(iter(stream), None))

    def test_pyft_008_with_releases_the_connection_even_on_an_exception(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(1), line(2)], end="hold"))
        base = self.fake.open_connections
        with self.assertRaises(RuntimeError):
            with self.client.apps.logs("web", follow=True) as stream:
                next(stream)
                raise RuntimeError("caller bug")
        self.assertTrue(self.fake.wait_open_connections(base, 2.0))

    def test_pyft_008_abandoning_the_iterator_releases_the_connection(self) -> None:
        """PYFT-008*: dropping the last reference closes the stream (garbage collection)."""
        self.fake.on("GET", APP_LOGS, Stream([line(1)], end="hold"))
        base = self.fake.open_connections
        stream = self.client.apps.logs("web", follow=True)
        next(stream)
        self.assertEqual(self.fake.open_connections, base + 1)
        del stream
        gc.collect()
        self.assertTrue(self.fake.wait_open_connections(base, 2.0))

    def test_pyft_008_close_from_another_thread_ends_a_blocked_iteration(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(1)], end="hold"))
        stream = self.client.apps.logs("web", follow=True)
        got: list[Any] = []
        thread = threading.Thread(target=lambda: got.extend(log.message for log in stream), daemon=True)
        thread.start()
        deadline = time.monotonic() + 3
        while not got and time.monotonic() < deadline:
            time.sleep(0.02)
        started = time.monotonic()
        stream.close()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(got, ["line 1"])

    def test_pyedge_001_closing_the_client_ends_an_open_log_stream_with_an_error_or_the_end(self) -> None:
        self.fake.on("GET", APP_LOGS, Stream([line(1)], end="hold"))
        client = self.cluster()
        stream = client.apps.logs("web", follow=True)
        self.assertEqual(next(stream).message, "line 1")
        client.close()
        self.assertTrue(self.fake.wait_open_connections(0, 2.0))
        try:
            rest = list(stream)
        except nca.ContainerAppsError:
            rest = []
        self.assertEqual(rest, [])
        with self.assertRaises(nca.TransportError):
            client.apps.logs("web")

    def test_pycmp_002_an_error_before_the_stream_is_the_mapped_error_with_its_fields(self) -> None:
        self.fake.on("GET", APP_LOGS, error(404, "not_found", "app web does not exist", request_id="req_logs"))
        with self.assertRaises(nca.NotFoundError) as caught:
            self.client.apps.logs("web")
        self.assertEqual((caught.exception.code, caught.exception.request_id), ("not_found", "req_logs"))
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_pyft_004_an_unavailable_opening_is_retried_then_unavailable_error(self) -> None:
        self.fake.on("GET", APP_LOGS, unavailable())
        with fast_backoff():
            with self.assertRaises(nca.UnavailableError):
                self.client.apps.logs("web")
        self.assertEqual(len(self.fake.api_requests()), 5)
        self.fake.on("GET", APP_LOGS, unavailable(), Stream([line(1)]))
        with fast_backoff():
            self.assertEqual([log.message for log in self.client.apps.logs("web")], ["line 1"])

    def test_pycor_025_bad_arguments_are_refused_locally(self) -> None:
        bad = [{"tail": -1}, {"tail": True}, {"tail": "3"}, {"tail": 1.5}, {"stream": "both"}, {"stream": None}, {"stream": "STDOUT"},
               {"follow": "yes"}, {"follow": 1}, {"pod_id": ""}, {"pod_id": 7}]
        for kwargs in bad:
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError):
                    self.client.apps.logs("web", **kwargs)  # type: ignore[arg-type]
        for app_id in ("", "Web", "a/b", None):
            with self.subTest(repr(app_id)):
                with self.assertRaises(nca.ValidationError):
                    self.client.apps.logs(app_id)  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycmp_003_the_api_key_never_appears_in_a_stream_error(self) -> None:
        from support import exception_text

        self.fake.on("GET", APP_LOGS, Stream([line(1), {"error": {"code": "internal", "message": f"leak {self.fake.api_key.text}"}}], end="close"))
        with self.assertRaises(nca.ContainerAppsError) as caught:
            list(self.client.apps.logs("web", follow=True))
        self.assertNotIn(self.fake.api_key.text, exception_text(caught.exception))


class RunLogsTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_016_run_logs_use_the_run_path_and_its_arguments(self) -> None:
        self.fake.on("GET", RUN_LOGS, Stream([line(1), line(2)]))
        logs = list(self.client.crons.runs.logs("r-0001f3", follow=True, tail=10))
        self.assertEqual([log.message for log in logs], ["line 1", "line 2"])
        request = self.fake.api_requests(path=RUN_LOGS)[0]
        self.assertEqual(request.query, {"follow": ["true"], "tail": ["10"]})

    def test_pyft_008_a_follow_that_ends_when_the_run_finishes_is_a_clean_end(self) -> None:
        """PYFT-008*: ``crons.runs.logs(follow=True)`` ends with ``StopIteration`` and no exception when the run finishes."""
        gate = Gate()
        self.fake.on("GET", RUN_LOGS, Stream([line(1), gate, line(2)], end="close"))
        stream = self.client.crons.runs.logs("r-0001f3", follow=True)
        self.assertEqual(collect(stream, 1)[0].message, "line 1")
        gate.open()
        self.assertEqual([log.message for log in stream], ["line 2"])
        self.assertEqual(list(stream), [])

    def test_pyft_008_a_cut_run_log_is_transport_error(self) -> None:
        self.fake.on("GET", RUN_LOGS, Stream([line(1)], end="cut"))
        with self.assertRaises(nca.TransportError):
            list(self.client.crons.runs.logs("r-0001f3", follow=True))

    def test_pycor_025_bad_arguments_are_refused_locally(self) -> None:
        for kwargs in ({"tail": -1}, {"tail": True}, {"follow": "no"}):
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError):
                    self.client.crons.runs.logs("r-0001f3", **kwargs)  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.crons.runs.logs("")
        self.assertEqual(self.fake.api_requests(), [])

    def test_pyft_008_leaving_a_run_log_with_block_releases_the_connection(self) -> None:
        self.fake.on("GET", RUN_LOGS, Stream([line(1)], end="hold"))
        base = self.fake.open_connections
        with self.client.crons.runs.logs("r-0001f3", follow=True) as stream:
            next(stream)
        self.assertTrue(self.fake.wait_open_connections(base, 2.0))


if __name__ == "__main__":
    unittest.main()
