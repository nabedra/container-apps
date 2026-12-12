"""The app state ``degraded`` through the public SDK (decisions 47 and 61; v2.md 9, 10.2).

Records covered: PYCOR-034* (``Deployment.wait_ready`` follows the deployment's own state, never the state of its app entries), PYCOR-017
(result objects carry the answer's values: an ``AppStatus`` with ``degraded`` and its message), PYCMP-007 (the shipped annotations: the type of
``AppStatus.state`` admits the six states), PYFT-007 (the other waits, ``crons.runs.wait`` and ``machines.drain``, are not changed by it).

What the documents say, and what every test here relies on:

- ``AppStatus.state`` is one of ``pending rolling_out ready failed stopped degraded`` (v2.md 9). ``degraded``: a generation that has rolled
  out has fewer ready pods on reachable machines than desired; ``message`` says how many are ready and why the others are not.
- A state the SDK does not know is kept as the string the server sent (``AppStatus`` docstring): a later daemon may add one, and an older SDK
  must neither raise nor change it.
- ``DeploymentStatus.state`` is a deployment's own state (``pending rolling_out ready failed superseded stopped``) and is never ``degraded``.
  ``wait_ready`` maps ``ready`` to the return, ``failed``, ``superseded`` and ``stopped`` to their errors and the deadline to
  ``TimeoutError``; every other state keeps it polling (v2.md 10.2, ``Deployment.wait_ready``). The state of an app entry inside
  ``DeploymentStatus.apps`` decides nothing: "a deployment that reached ready does not turn back to rolling_out because a machine stopped
  answering".
"""

from __future__ import annotations

import support  # noqa: F401  (makes the package importable and must come first)

import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
import warnings
from pathlib import Path
from typing import Any

import nabedra_container_apps as nca
from support import FakeCase, Reply, fast_backoff, ok, unavailable, virtual_time
from support import fixtures as fx

DEP = "d-1042"
MID = "00000000000000a1"
RUN = "r-0001f3"
SIX = ("pending", "rolling_out", "ready", "failed", "stopped", "degraded")
DEGRADED_MESSAGE = "1 of 2 pods ready; machine 00000000000000a2 is unreachable"


def app_doc(state: str, message: str | None = None, **counts: Any) -> dict[str, Any]:
    return dict(fx.APP_STATUS, app_id="web", state=state, message=message, **counts)


def deployment_doc(state: str, *apps: dict[str, Any], message: str | None = None) -> dict[str, Any]:
    return dict(fx.DEPLOYMENT_STATUS, deployment_id=DEP, state=state, apps=list(apps), message=message)


class StateCase(FakeCase):
    def setUp(self) -> None:
        super().setUp()
        self.client = self.cluster()

    def deployment(self) -> Any:
        self.fake.on("PUT", "/v2/apps/web", Reply(200, dict(fx.DEPLOYMENT, id=DEP)))
        return self.client.apps.deploy(nca.App("web", pod_spec=nca.PodSpec("nginx:1", memory="64Mi")))

    def script_deployment(self, *steps: Any) -> Any:
        deployment = self.deployment()
        self.fake.requests.clear()
        self.fake.on("GET", f"/v2/deployments/{DEP}", *steps)
        return deployment

    def polls(self) -> int:
        return len(self.fake.api_requests(method="GET", path=f"/v2/deployments/{DEP}"))


# ══ the state is returned as the daemon said it ═══════════════════════════════════════════════════════════════════════


class AppStateReadTests(StateCase):
    def test_apps_status_returns_each_of_the_six_states_with_its_message_and_counts(self) -> None:
        """v2.md 9: the six app states, each with its ``message`` (or ``None``) and the counts of the answer."""
        for state in SIX:
            for message in (None, f"why it is {state}"):
                with self.subTest(state=state, message=message):
                    self.fake.on("GET", "/v2/apps/web/status", ok(app_doc(state, message, desired_pods=2, ready_pods=1, running_pods=2)))
                    status = self.client.apps.status("web")
                    self.assertIs(type(status), nca.AppStatus)
                    self.assertEqual((status.state, status.message), (state, message))
                    self.assertEqual((status.desired_pods, status.ready_pods, status.running_pods), (2, 1, 2))

    def test_apps_status_degraded_carries_the_documented_message_and_leaves_the_other_fields_alone(self) -> None:
        wire = app_doc("degraded", DEGRADED_MESSAGE, revision=17, generation=4, desired_pods=2, ready_pods=1, running_pods=1, pending_pods=0)
        self.fake.on("GET", "/v2/apps/web/status", ok(wire))
        status = self.client.apps.status("web")
        self.assertEqual(
            status,
            nca.AppStatus(app_id="web", revision=17, generation=4, desired_pods=2, ready_pods=1, running_pods=1, pending_pods=0,
                          stopped=False, state="degraded", message=DEGRADED_MESSAGE),
        )
        self.assertEqual(len(self.fake.api_requests()), 1)

    def test_an_unknown_future_state_is_returned_as_given_and_is_never_an_error_or_a_warning(self) -> None:
        for state in ("paused", "migrating", "DEGRADED", "Degraded", "degraded ", "ready-ish", "superseded", "x" * 200):
            with self.subTest(state=state[:30]):
                self.fake.on("GET", "/v2/apps/web/status", ok(app_doc(state, "a message the SDK does not interpret")))
                with warnings.catch_warnings():
                    warnings.simplefilter("error")
                    status = self.client.apps.status("web")
                self.assertEqual(status.state, state)
                self.assertIs(type(status.state), str)
                self.assertEqual(status.message, "a message the SDK does not interpret")

    def test_a_deployments_app_entries_carry_degraded_and_its_message_beside_a_ready_deployment(self) -> None:
        deployment = self.script_deployment(ok(deployment_doc("ready", app_doc("degraded", DEGRADED_MESSAGE, desired_pods=2, ready_pods=1))))
        status = deployment.status()
        self.assertEqual(status.state, "ready")
        (entry,) = status.apps
        self.assertEqual((entry.app_id, entry.state, entry.message), ("web", "degraded", DEGRADED_MESSAGE))
        self.assertEqual((entry.desired_pods, entry.ready_pods), (2, 1))

    def test_a_batch_status_keeps_every_entrys_own_state_including_degraded_and_an_unknown_one(self) -> None:
        entries = [app_doc("degraded", DEGRADED_MESSAGE), dict(app_doc("ready"), app_id="api"), dict(app_doc("future_state", "?"), app_id="db")]
        deployment = self.script_deployment(ok(deployment_doc("rolling_out", *entries)))
        status = deployment.status()
        self.assertEqual([(a.app_id, a.state, a.message) for a in status.apps],
                         [("web", "degraded", DEGRADED_MESSAGE), ("api", "ready", None), ("db", "future_state", "?")])

    def test_status_returns_a_deployment_state_it_does_not_know_as_given(self) -> None:
        deployment = self.script_deployment(ok(deployment_doc("degraded", app_doc("degraded"))))
        self.assertEqual(deployment.status().state, "degraded")


# ══ wait_ready follows the deployment's own state ═════════════════════════════════════════════════════════════════════


class WaitReadyAndDegradedTests(StateCase):
    def test_a_deployment_that_finished_ready_returns_while_its_app_entry_reads_degraded(self) -> None:
        """The deployment reached ``ready``; an app of it later turned ``degraded`` (a machine stopped answering). One poll, the status
        returned as the daemon gave it, no error."""
        wire = deployment_doc("ready", app_doc("degraded", DEGRADED_MESSAGE, desired_pods=2, ready_pods=1))
        with virtual_time() as clock:
            deployment = self.script_deployment(ok(wire))
            status = deployment.wait_ready(timeout="30s")
        self.assertEqual(status.state, "ready")
        self.assertEqual([(a.state, a.message) for a in status.apps], [("degraded", DEGRADED_MESSAGE)])
        self.assertEqual(self.polls(), 1)
        self.assertLess(clock.elapsed, 1.0, "returned at the first poll, no sleep")

    def test_wait_ready_never_asks_for_the_apps_own_status_so_degraded_there_decides_nothing(self) -> None:
        self.fake.on("GET", "/v2/apps/web/status", ok(app_doc("degraded", DEGRADED_MESSAGE)))
        with virtual_time():
            deployment = self.script_deployment(ok(deployment_doc("ready", app_doc("ready"))))
            deployment.wait_ready(timeout="30s")
        self.assertEqual([r.path for r in self.fake.api_requests()], [f"/v2/deployments/{DEP}"])

    def test_every_state_of_an_app_entry_beside_a_ready_deployment_still_returns_at_the_first_poll(self) -> None:
        for entry_state in SIX + ("future_state",):
            with self.subTest(entry=entry_state), virtual_time():
                deployment = self.script_deployment(ok(deployment_doc("ready", app_doc(entry_state, "m"))))
                status = deployment.wait_ready(timeout="30s")
                self.assertEqual((status.state, status.apps[0].state), ("ready", entry_state))
                self.assertEqual(self.polls(), 1)

    def test_degraded_entries_of_a_deployment_still_rolling_out_neither_end_the_wait_nor_fail_it(self) -> None:
        """Polls 1 and 2: the rollout runs and one app entry reads ``degraded``; poll 3: the deployment is ``ready``. The wait returns
        at poll 3, two seconds in."""
        degraded = app_doc("degraded", DEGRADED_MESSAGE)
        with virtual_time() as clock:
            deployment = self.script_deployment(
                ok(deployment_doc("rolling_out", degraded)), ok(deployment_doc("rolling_out", degraded)), ok(deployment_doc("ready", app_doc("ready")))
            )
            status = deployment.wait_ready(timeout="30s")
        self.assertEqual(status.state, "ready")
        self.assertEqual(self.polls(), 3)
        self.assertAlmostEqual(clock.elapsed, 2.0, delta=0.5)

    def test_an_app_entry_that_reads_failed_or_stopped_beside_a_rolling_out_deployment_does_not_end_the_wait(self) -> None:
        """Only the deployment's own state raises ``DeploymentFailedError`` and ``DeploymentStoppedError``."""
        for entry_state in ("failed", "stopped", "degraded"):
            with self.subTest(entry=entry_state), virtual_time():
                deployment = self.script_deployment(
                    ok(deployment_doc("rolling_out", app_doc(entry_state, "m"))), ok(deployment_doc("ready", app_doc("ready")))
                )
                self.assertEqual(deployment.wait_ready(timeout="30s").state, "ready")
                self.assertEqual(self.polls(), 2)

    def test_an_unknown_deployment_state_keeps_the_wait_polling_to_its_timeout_and_the_timeout_names_it(self) -> None:
        for state in ("paused", "degraded", "DEGRADED", "Ready", "ready ", "migrating", "x" * 40):
            with self.subTest(state=state[:20]), virtual_time() as clock:
                deployment = self.script_deployment(ok(deployment_doc("rolling_out", app_doc("degraded"))), ok(deployment_doc(state, app_doc("degraded", "m"))))
                with self.assertRaises(nca.ContainerAppsError) as caught:
                    deployment.wait_ready(timeout="20s")
                error = caught.exception
                self.assertIs(type(error), nca.TimeoutError, f"{error!r}")
                self.assertIn(state, str(error), "the TimeoutError names the state it was still in")
                self.assertIn("20s", str(error))
                self.assertNotIsInstance(error, (nca.DeploymentFailedError, nca.SupersededError, nca.DeploymentStoppedError))
                self.assertGreaterEqual(self.polls(), 19, "it kept polling once a second until the deadline")
                self.assertLessEqual(self.polls(), 22)
                self.assertAlmostEqual(clock.elapsed, 20.0, delta=1.5)

    def test_a_deployment_state_degraded_is_neither_success_nor_failure_even_with_every_pod_reported_ready(self) -> None:
        """``degraded`` is an app state (decision 47). A deployment answered with it is a state the SDK does not know: not ``ready`` (no
        return), not ``failed`` (no ``DeploymentFailedError``)."""
        ready_entry = app_doc("ready", None, desired_pods=2, ready_pods=2, running_pods=2)
        with virtual_time():
            deployment = self.script_deployment(ok(deployment_doc("degraded", ready_entry)))
            with self.assertRaises(nca.TimeoutError) as caught:
                deployment.wait_ready(timeout="5s")
        self.assertIn("degraded", str(caught.exception))

    def test_an_unknown_state_then_ready_returns_at_the_poll_that_says_ready(self) -> None:
        with virtual_time() as clock:
            deployment = self.script_deployment(ok(deployment_doc("future", app_doc("degraded"))), ok(deployment_doc("future", app_doc("degraded"))),
                                                ok(deployment_doc("ready", app_doc("degraded"))))
            self.assertEqual(deployment.wait_ready(timeout="30s").state, "ready")
        self.assertEqual(self.polls(), 3)
        self.assertAlmostEqual(clock.elapsed, 2.0, delta=0.5)

    def test_the_three_verdicts_are_the_deployments_own_whatever_its_app_entries_read(self) -> None:
        cases = [("failed", nca.DeploymentFailedError, "crash loop"), ("superseded", nca.SupersededError, None), ("stopped", nca.DeploymentStoppedError, None)]
        for state, cls, message in cases:
            for entry_state in ("degraded", "ready", "future_state"):
                with self.subTest(deployment=state, entry=entry_state), virtual_time():
                    deployment = self.script_deployment(ok(deployment_doc(state, app_doc(entry_state, "m"), message=message)))
                    with self.assertRaises(Exception) as caught:
                        deployment.wait_ready(timeout="30s")
                    self.assertIs(type(caught.exception), cls, f"{caught.exception!r}")
                    self.assertEqual(self.polls(), 1)

    def test_degraded_with_no_deadline_keeps_polling_and_a_later_ready_ends_it(self) -> None:
        """``timeout=None`` waits without a deadline: seventy polls of an unknown state, then ``ready``."""
        with virtual_time() as clock:
            deployment = self.script_deployment(*([ok(deployment_doc("degraded", app_doc("degraded")))] * 70), ok(deployment_doc("ready", app_doc("degraded"))))
            self.assertEqual(deployment.wait_ready(timeout=None).state, "ready")
        self.assertEqual(self.polls(), 71)
        self.assertAlmostEqual(clock.elapsed, 70.0, delta=2.0)

    def test_negative_control_a_wait_that_returns_when_the_entry_is_ready_returns_for_the_wrong_deployment_state(self) -> None:
        """A build that decides from the app entries instead of the deployment would return at the first poll here: the deployment is
        still ``rolling_out`` (an old pod is not retired) while its entry already reads ``ready``. The real wait does not."""
        with virtual_time() as clock:
            deployment = self.script_deployment(ok(deployment_doc("rolling_out", app_doc("ready", None, ready_pods=3, desired_pods=3))),
                                                ok(deployment_doc("rolling_out", app_doc("ready", None, ready_pods=3, desired_pods=3))),
                                                ok(deployment_doc("ready", app_doc("ready", None, ready_pods=3, desired_pods=3))))
            deployment.wait_ready(timeout="30s")
        self.assertEqual(self.polls(), 3)
        self.assertGreaterEqual(clock.elapsed, 1.5)


# ══ the other waits are not touched ═══════════════════════════════════════════════════════════════════════════════════


class OtherWaitsTests(StateCase):
    def run_doc(self, state: str, **kw: Any) -> dict[str, Any]:
        doc = dict(fx.CRON_RUN, id=RUN, state=state)
        if state in ("pending", "running"):
            doc.update(finished_at=None, exit_code=None, started_at=None if state == "pending" else 1765275244000)
        doc.update(kw)
        return doc

    def test_runs_wait_polls_pending_and_running_and_returns_each_terminal_state_it_asks_nothing_about_apps(self) -> None:
        self.fake.on("GET", "/v2/apps/web/status", ok(app_doc("degraded", DEGRADED_MESSAGE)))
        for terminal in ("succeeded", "failed", "cancelled"):
            with self.subTest(terminal=terminal), virtual_time() as clock:
                self.fake.requests.clear()
                self.fake.on("GET", f"/v2/runs/{RUN}", ok(self.run_doc("pending")), ok(self.run_doc("running")), ok(self.run_doc(terminal, exit_code=0)))
                run = self.client.crons.runs.wait(RUN, timeout="30s")
                self.assertEqual((run.id, run.state), (RUN, terminal))
                self.assertEqual([r.path for r in self.fake.api_requests()], [f"/v2/runs/{RUN}"] * 3)
                self.assertAlmostEqual(clock.elapsed, 2.0, delta=0.5)

    def test_runs_wait_still_times_out_on_a_run_that_stays_running(self) -> None:
        self.fake.on("GET", f"/v2/runs/{RUN}", ok(self.run_doc("running")))
        with virtual_time() as clock:
            with self.assertRaises(nca.TimeoutError) as caught:
                self.client.crons.runs.wait(RUN, timeout="10s")
        self.assertIn("running", str(caught.exception))
        self.assertAlmostEqual(clock.elapsed, 10.0, delta=1.5)

    def drain_doc(self, state: str, message: str | None = None) -> dict[str, Any]:
        return {"machine_id": MID, "state": state, "deadline": 1765275843000, "message": message}

    def test_the_drain_wait_polls_its_own_endpoint_and_returns_when_completed_whatever_apps_read(self) -> None:
        self.fake.on("GET", "/v2/apps/web/status", ok(app_doc("degraded", DEGRADED_MESSAGE)))
        self.fake.on("POST", f"/v2/machines/{MID}:drain", Reply(202, self.drain_doc("running")))
        self.fake.on("GET", f"/v2/machines/{MID}/drain", ok(self.drain_doc("running")), ok(self.drain_doc("running")), ok(self.drain_doc("completed")))
        with virtual_time() as clock:
            self.assertIsNone(self.client.machines.drain(MID, timeout="5m"))
        self.assertEqual([(r.method, r.path) for r in self.fake.api_requests()],
                         [("POST", f"/v2/machines/{MID}:drain")] + [("GET", f"/v2/machines/{MID}/drain")] * 3)
        self.assertAlmostEqual(clock.elapsed, 6.0, delta=0.5)

    def test_the_drain_wait_still_ends_a_failed_drain_with_its_error_and_keeps_polling_a_state_it_does_not_know(self) -> None:
        self.fake.on("POST", f"/v2/machines/{MID}:drain", Reply(202, self.drain_doc("running")))
        self.fake.on("GET", f"/v2/machines/{MID}/drain", ok(self.drain_doc("degraded")), ok(self.drain_doc("failed", "unsafe: pod pg-0 holds a volume")))
        with virtual_time():
            with self.assertRaises(nca.ConflictError):
                self.client.machines.drain(MID, timeout="5m")
        self.assertEqual(len(self.fake.api_requests(method="GET", path=f"/v2/machines/{MID}/drain")), 2)

    def test_a_transient_failure_of_a_poll_is_still_absorbed_by_wait_ready_beside_a_degraded_entry(self) -> None:
        """The change did not touch the retry rules of the wait: a poll that exhausts its retries is absorbed, the next one answers."""
        with virtual_time(), fast_backoff():
            deployment = self.script_deployment(*([unavailable()] * 5),
                                                ok(deployment_doc("ready", app_doc("degraded", DEGRADED_MESSAGE))))
            status = deployment.wait_ready(timeout="5m")
        self.assertEqual(status.apps[0].state, "degraded")


# ══ the type of AppStatus.state ═══════════════════════════════════════════════════════════════════════════════════════

MYPY = os.environ.get("NCA_MYPY") or shutil.which("mypy")
SRC = Path(nca.__file__).resolve().parent.parent

SNIPPET_GOOD = textwrap.dedent(
    '''
    from typing import assert_never

    import nabedra_container_apps as nca


    def build(state: str) -> None:
        pending = nca.AppStatus(app_id="a", revision=1, generation=1, desired_pods=1, ready_pods=0, running_pods=0,
                                pending_pods=1, stopped=False, state="pending", message=None)
        rolling = nca.AppStatus(app_id="a", revision=1, generation=1, desired_pods=1, ready_pods=0, running_pods=1,
                                pending_pods=0, stopped=False, state="rolling_out", message=None)
        ready = nca.AppStatus(app_id="a", revision=1, generation=1, desired_pods=1, ready_pods=1, running_pods=1,
                              pending_pods=0, stopped=False, state="ready", message=None)
        failed = nca.AppStatus(app_id="a", revision=1, generation=1, desired_pods=1, ready_pods=0, running_pods=0,
                               pending_pods=0, stopped=False, state="failed", message="why")
        stopped = nca.AppStatus(app_id="a", revision=1, generation=1, desired_pods=1, ready_pods=0, running_pods=0,
                                pending_pods=0, stopped=True, state="stopped", message="app is stopped")
        degraded = nca.AppStatus(app_id="a", revision=1, generation=1, desired_pods=2, ready_pods=1, running_pods=1,
                                 pending_pods=0, stopped=False, state="degraded", message="1 of 2 pods ready")
        for status in (pending, rolling, ready, failed, stopped, degraded):
            text: str = status.state
            print(text, describe(status))


    def describe(status: nca.AppStatus) -> int:
        """Exhaustive over the six states: the type admits exactly these six."""
        if status.state == "pending":
            return 1
        elif status.state == "rolling_out":
            return 2
        elif status.state == "ready":
            return 3
        elif status.state == "failed":
            return 4
        elif status.state == "stopped":
            return 5
        elif status.state == "degraded":
            return 6
        else:
            assert_never(status.state)
    '''
)


@unittest.skipUnless(MYPY, "set NCA_MYPY to a mypy executable (or have mypy on PATH)")
class AppStateTypeTests(unittest.TestCase):
    """PYCMP-007: ``mypy --strict`` on a small typed snippet. The snippet builds an ``AppStatus`` with each of the six literals, and an
    ``if`` chain over the six ends in ``assert_never``: that fails to type-check if the type admits a seventh state or lacks one."""

    def check(self, source: str, version: str) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "snippet.py").write_text(source)
            return subprocess.run([str(MYPY), "--strict", "--python-version", version, "--no-incremental", "--cache-dir", os.devnull, "snippet.py"],
                                  capture_output=True, text=True, cwd=tmp, timeout=300, env={**os.environ, "MYPYPATH": str(SRC)})

    def test_the_type_of_appstatus_state_admits_the_six_states_and_exactly_those(self) -> None:
        for version in ("3.11", "3.14"):
            with self.subTest(version=version):
                done = self.check(SNIPPET_GOOD, version)
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)

    def test_negative_control_a_state_outside_the_six_and_a_missing_branch_are_both_caught(self) -> None:
        wrong_literal = SNIPPET_GOOD.replace('state="degraded", message="1 of 2 pods ready"', 'state="superseded", message="1 of 2 pods ready"')
        missing_branch = SNIPPET_GOOD.replace('    elif status.state == "degraded":\n        return 6\n', "")
        self.assertNotEqual(wrong_literal, SNIPPET_GOOD)
        self.assertNotEqual(missing_branch, SNIPPET_GOOD)
        for label, source, needle in (("a seventh literal", wrong_literal, "superseded"), ("a branch left out", missing_branch, "degraded")):
            with self.subTest(label):
                done = self.check(source, "3.11")
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn(needle, done.stdout)


if __name__ == "__main__":
    unittest.main()
