"""``crons.runs.wait`` (a helper that polls) and the run calls.

Records covered (launch blockers marked *): PYCOR-021* (run snapshots: ``get`` sends a request each call,
``wait`` returns a terminal run and does not raise for a failed one), PYFT-007* (waits end at their timeout),
PYCOR-013 (list of runs follows pages, state sent as given), PYCOR-017; plan acceptance SDK-13.
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import threading
import unittest
from typing import Any

import nabedra_container_apps as nca
from support import Drop, FakeCase, Reply, error, fast_backoff, unavailable, virtual_time
from support import fixtures as fx

RUN = "r-0001f3"
PATH = f"/v2/runs/{RUN}"


def run_doc(state: str, **kw: Any) -> dict[str, Any]:
    doc = dict(fx.CRON_RUN, id=RUN, state=state)
    if state in ("pending", "running"):
        doc.update(finished_at=None, exit_code=None, started_at=None if state == "pending" else 1765275244000)
    doc.update(kw)
    return doc


class RunWaitTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def polls(self) -> int:
        return len(self.fake.api_requests(method="GET", path=PATH))

    def test_pycor_021_wait_polls_every_second_and_returns_the_terminal_run(self) -> None:
        """PYCOR-021*, SDK-13: pending, pending, running, running, then ``succeeded``: returned, 4 seconds of waiting."""
        self.fake.on("GET", PATH, run_doc("pending"), run_doc("pending"), run_doc("running"), run_doc("running"), run_doc("succeeded"))
        with virtual_time() as clock:
            run = self.client.crons.runs.wait(RUN)
        self.assertIsInstance(run, nca.CronRun)
        self.assertEqual((run.id, run.state, run.exit_code), (RUN, "succeeded", 0))
        self.assertEqual(self.polls(), 5)
        self.assertAlmostEqual(sum(clock.sleeps), 4.0, places=3)

    def test_pycor_021_a_failed_or_cancelled_run_is_returned_and_not_raised(self) -> None:
        for state, code in [("failed", 3), ("cancelled", None)]:
            with self.subTest(state):
                self.fake.on("GET", PATH, run_doc("running"), run_doc(state, exit_code=code, message="boom"))
                with virtual_time():
                    run = self.client.crons.runs.wait(RUN)
                self.assertEqual((run.state, run.exit_code), (state, code))

    def test_pycor_021_get_sends_a_new_request_on_every_call(self) -> None:
        self.fake.on("GET", PATH, run_doc("running"), run_doc("succeeded"))
        self.assertEqual(self.client.crons.runs.get(RUN).state, "running")
        self.assertEqual(self.client.crons.runs.get(RUN).state, "succeeded")
        self.assertEqual(self.polls(), 2)

    def test_pyft_007_a_run_that_never_finishes_ends_with_timeout_error_naming_the_run_and_its_state(self) -> None:
        """PYFT-007*: the class itself, within a second of the deadline, the message names run, cron and state."""
        self.fake.on("GET", PATH, run_doc("running"))
        for timeout in ("20s", 20, 20.0):
            with self.subTest(repr(timeout)), virtual_time() as clock:
                with self.assertRaises(nca.TimeoutError) as caught:
                    self.client.crons.runs.wait(RUN, timeout=timeout)
                self.assertIs(type(caught.exception), nca.TimeoutError)
                text = str(caught.exception)
                self.assertIn(RUN, text)
                self.assertIn("running", text)
                self.assertIn(fx.CRON_RUN["cron_id"], text)
                self.assertTrue(20.0 <= clock.elapsed <= 21.5, clock.elapsed)

    def test_pyft_007_a_pending_run_names_pending(self) -> None:
        self.fake.on("GET", PATH, run_doc("pending"))
        with virtual_time():
            with self.assertRaises(nca.TimeoutError) as caught:
                self.client.crons.runs.wait(RUN, timeout=3)
        self.assertIn("pending", str(caught.exception))

    def test_pyft_007_timeout_none_has_no_deadline(self) -> None:
        self.fake.on("GET", PATH, *([run_doc("running")] * 500), run_doc("succeeded"))
        with virtual_time() as clock:
            run = self.client.crons.runs.wait(RUN, timeout=None)
        self.assertEqual(run.state, "succeeded")
        self.assertGreater(clock.elapsed, 400.0)

    def test_pyft_007_the_default_is_five_minutes(self) -> None:
        self.fake.on("GET", PATH, run_doc("running"))
        with virtual_time() as clock:
            with self.assertRaises(nca.TimeoutError):
                self.client.crons.runs.wait(RUN)
        self.assertTrue(300.0 <= clock.elapsed <= 301.5, clock.elapsed)

    def test_pyft_007_a_wait_does_not_busy_loop(self) -> None:
        self.fake.on("GET", PATH, run_doc("running"))
        with virtual_time():
            with self.assertRaises(nca.TimeoutError):
                self.client.crons.runs.wait(RUN, timeout=10)
        self.assertTrue(10 <= self.polls() <= 11, self.polls())
        self.fake.requests.clear()
        with self.assertRaises(nca.TimeoutError):
            self.client.crons.runs.wait(RUN, timeout=1.5)  # real clock
        self.assertTrue(2 <= self.polls() <= 3, self.polls())

    def test_pyft_007_answers_waiting_cannot_change_end_the_wait_at_once(self) -> None:
        for status, code, cls in [(404, "not_found", nca.NotFoundError), (403, "forbidden", nca.ForbiddenError)]:
            with self.subTest(code):
                self.fake.requests.clear()
                self.fake.on("GET", PATH, run_doc("running"), error(status, code, "no"))
                with virtual_time():
                    with self.assertRaises(cls):
                        self.client.crons.runs.wait(RUN)
                self.assertEqual(self.polls(), 2)

    def test_pyft_007_a_dropped_connection_between_polls_is_repaired(self) -> None:
        self.fake.on("GET", PATH, run_doc("running"), Drop(), run_doc("succeeded"))
        with fast_backoff(), virtual_time():
            self.assertEqual(self.client.crons.runs.wait(RUN).state, "succeeded")

    def test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_wait(self) -> None:
        """PYFT-007*: five unavailable answers to one poll are not an answer "that waiting cannot change"."""
        self.fake.on("GET", PATH, run_doc("running"), *([unavailable()] * 5), run_doc("succeeded"))
        with fast_backoff(), virtual_time():
            self.assertEqual(self.client.crons.runs.wait(RUN, timeout="5m").state, "succeeded")
    # PRODUCT: runs.wait propagates the UnavailableError/TransportError of one exhausted poll instead of continuing to the deadline (_crons.py wait)
    test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_wait = unittest.expectedFailure(
        test_pyft_007_a_poll_that_exhausts_its_retries_does_not_end_the_wait
    )

    def test_pyft_007_a_bad_timeout_or_run_id_is_refused_before_any_request(self) -> None:
        for bad in ("soon", -1, 0, True):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.crons.runs.wait(RUN, timeout=bad)  # type: ignore[arg-type]
        for bad in ("", None, 3):
            with self.subTest(repr(bad)):
                with self.assertRaises(nca.ValidationError):
                    self.client.crons.runs.wait(bad)  # type: ignore[arg-type]
        self.assertEqual(self.fake.api_requests(), [])

    def test_pyft_012_closing_the_client_ends_a_wait_in_another_thread(self) -> None:
        self.fake.on("GET", PATH, run_doc("running"))
        client = self.cluster()
        outcome: list[BaseException | None] = []

        def waiter() -> None:
            try:
                client.crons.runs.wait(RUN, timeout="5m")
                outcome.append(None)
            except BaseException as caught:  # noqa: BLE001
                outcome.append(caught)

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        for _ in range(100):
            if self.polls() >= 2:
                break
            thread.join(0.05)
        client.close()
        thread.join(5.0)
        self.assertFalse(thread.is_alive())
        self.assertIsInstance(outcome[0], nca.ContainerAppsError)


class RunListTests(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def test_pycor_021_list_sends_state_as_given_and_returns_each_run_once_across_pages(self) -> None:
        pages = [fx.page(run_doc("running", id="r-1"), run_doc("running", id="r-2"), token="t2"), fx.page(run_doc("running", id="r-3"))]
        self.fake.on("GET", "/v2/runs", *pages)
        runs = self.client.crons.runs.list("nightly-report", state="running")
        self.assertEqual([r.id for r in runs], ["r-1", "r-2", "r-3"])
        requests = self.fake.api_requests()
        self.assertEqual([r.query.get("state") for r in requests], [["running"], ["running"]])
        self.assertEqual(requests[1].query.get("page_token"), ["t2"])
        self.assertEqual(requests[0].query.get("cron_id"), ["nightly-report"])

    def test_pycor_021_a_bad_state_or_cron_id_is_refused_locally(self) -> None:
        for kwargs in ({"state": "done"}, {"state": "RUNNING"}, {"limit": 0}, {"limit": True}):
            with self.subTest(kwargs):
                with self.assertRaises(nca.ValidationError):
                    self.client.crons.runs.list(**kwargs)  # type: ignore[arg-type]
        with self.assertRaises(nca.ValidationError):
            self.client.crons.runs.list("Bad_Id")
        self.assertEqual(self.fake.api_requests(), [])

    def test_pycor_021_every_run_state_is_accepted(self) -> None:
        self.fake.on("GET", "/v2/runs", fx.page())
        for state in ("pending", "running", "succeeded", "failed", "cancelled"):
            with self.subTest(state):
                self.assertEqual(self.client.crons.runs.list(state=state), [])  # type: ignore[arg-type]
        self.assertEqual(len(self.fake.api_requests()), 5)

    def test_pycor_021_pause_resume_and_cancel_return_none(self) -> None:
        self.fake.on("POST", "/v2/crons/nightly-report:pause", {})
        self.fake.on("POST", "/v2/crons/nightly-report:resume", {})
        self.fake.on("POST", f"/v2/runs/{RUN}:cancel", run_doc("cancelled"))
        self.assertIsNone(self.client.crons.pause("nightly-report"))
        self.assertIsNone(self.client.crons.resume("nightly-report"))
        self.assertIsNone(self.client.crons.runs.cancel(RUN))


if __name__ == "__main__":
    unittest.main()
