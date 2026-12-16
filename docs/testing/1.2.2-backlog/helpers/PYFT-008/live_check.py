#!/usr/bin/env python3
"""PYFT-008, live part: python3 live_check.py setup | follow | leave | teardown [--out DIR]   (WSL host, SDK of this clone or $NCA_SDK_SRC)

Run by live.sh against the fixture cluster (3 controllers m1, m2, m4 and a worker m3, binary nca-99c364ed): the SDK runs on the WSL
host and connects to m2, https://172.31.235.12:7400 (NCA_ENDPOINT), with the admin key in NCA_API_KEY; `ss` on the host sees its
sockets (the peer is that address, which is unique to this cluster). The key is never printed.

Reading table: `crons.runs.logs(run_id, follow=True)` is `cluster.jobs.runs.logs(run_id, follow=True)`; a cron run is a manual
`Job` run.

Expectations, fixed before the first run.

  follow  A manual Job `pyft008-run` (busybox, `sh -c`) prints the numbers 1 to 200, one every 0.1 s (about 20 s), and exits 0. Right
          after `jobs.run` the stream `jobs.runs.logs(run.id, follow=True)` is opened and read to its end in this thread. It yields
          exactly "1" ... "200" in order and ends with StopIteration, no exception; the run is `succeeded` with exit code 0;
          the stream ended at most 10 s after the run's `finished_at` (the daemon's own stamp; the host and the machines share
          one clock), and I also record when a poll every 0.2 s first saw the run finished; the last number of the stream, "200",
          equals the last line of the run's output as `jobs.runs.logs(run.id)` (no follow) returns it after the end, and that is
          the last number the program prints; 0 sockets are held within 2 s of the end. Recorded, not judged: the time of the
          first and last line at the client (the stream is live, not a dump after the end).
  leave   (lib.Leave, same cases as S3 and S4 of check.py, on this cluster): `pyft008-app` (an app printing a number every 0.1 s
          forever) and a run of `pyft008-long` (a number every 0.1 s for 300 s) are the sources. After 10 lines a `break` over a
          temporary iterator of apps.logs and of jobs.runs.logs: 1 socket held before, 0 held within 2 s after; an iterator the
          caller keeps: held 1 s after the plain break recorded (expected 1), close() frees it within 2 s, close() twice and next()
          after are quiet; a `with` block: 0 within 2 s; close() from a second thread: the loop ends within 2 s with no exception and 0
          held; a Watch (`for`, `async for`) closed from a second thread: the loop ends within 2 s without exception, 0 held
          within 2 s; leaving the Watch's `with` block, close() in the iterating thread, close() three times: as in S4.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import lib  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
ENDPOINT = os.environ["NCA_ENDPOINT"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
PEER = urlsplit(ENDPOINT)
HOST, PORT = PEER.hostname, PEER.port
RUN_JOB, LONG_JOB, APP = "pyft008-run", "pyft008-long", "pyft008-app"
SMALL = dict(reserved_cpu=0.1, reserved_memory="32Mi")
FAILURES: list[str] = []
STATE_FILE = Path(os.environ.get("PYFT008_STATE", "/tmp/pyft008-state.json"))


def fail(where, why):
    FAILURES.append(f"{where}: {why}")
    print(f"FAIL {where}: {why}", flush=True)


def say(text):
    print(text, flush=True)


def counting(n, every="0.1"):
    return f"i=1; while [ $i -le {n} ]; do echo $i; i=$((i+1)); sleep {every}; done"


def setup():
    with nca.Cluster.from_env() as c:
        say(f"cluster status: {c.status().machine_count} machines")
        d = c.deploy(
            nca.Job(RUN_JOB, image=IMAGE, command=["sh", "-c", counting(200)], **SMALL),
            nca.Job(LONG_JOB, image=IMAGE, command=["sh", "-c", counting(3000)], **SMALL),
            nca.App(APP, image=IMAGE, port=None, command=["sh", "-c", "i=0; while true; do echo $i; i=$((i+1)); sleep 0.1; done"], **SMALL),
        )
        d.wait_ready(timeout="240s")
        say("deployed: " + ", ".join((RUN_JOB, LONG_JOB, APP)))
        run = c.jobs.run(LONG_JOB)
        deadline = time.monotonic() + 120
        while time.monotonic() < deadline:
            r = c.jobs.runs.get(run.id)
            if r.state == "running":
                break
            time.sleep(0.5)
        say(f"long run {run.id}: {r.state}")
        STATE_FILE.write_text(json.dumps({"long_run": run.id}))


def teardown():
    with nca.Cluster.from_env() as c:
        try:
            state = json.loads(STATE_FILE.read_text())
            c.jobs.runs.cancel(state["long_run"])
        except Exception as exc:  # noqa: BLE001
            say(f"cancel: {type(exc).__name__}")
        for what, fn in (("app", lambda: c.apps.remove(APP)), ("jobs", lambda: [c.jobs.remove(j) for j in (RUN_JOB, LONG_JOB)])):
            try:
                fn()
            except Exception as exc:  # noqa: BLE001
                say(f"remove {what}: {type(exc).__name__}: {exc}")


def follow(out):
    say("== follow: a run that prints a number every 0.1 s for 20 s ==")
    with nca.Cluster.from_env() as admin, nca.Cluster.from_env() as streamer, nca.Cluster.from_env() as poller:
        t_trigger = time.time()
        run = admin.jobs.run(RUN_JOB)
        say(f"run {run.id} started, state {run.state}; uptime {os.getloadavg()}")
        poller.jobs.runs.get(run.id)  # the poller's own connection exists before the stream's
        before = {local for _, local in lib.sockets(HOST, PORT)}
        mine: set = set()
        seen = {"t_terminal": None, "run": None}
        stop = threading.Event()

        def poll():
            while not stop.is_set():
                try:
                    r = poller.jobs.runs.get(run.id)
                except Exception:  # noqa: BLE001
                    time.sleep(0.2)
                    continue
                if r.state in ("succeeded", "failed", "cancelled", "skipped") and seen["t_terminal"] is None:
                    seen["t_terminal"], seen["run"] = time.time(), r
                    return
                time.sleep(0.2)

        th = threading.Thread(target=poll)
        th.start()
        arrivals, exc = [], None
        it = streamer.jobs.runs.logs(run.id, follow=True)
        try:
            for log in it:
                if not arrivals:
                    mine = {local for _, local in lib.sockets(HOST, PORT)} - before
                arrivals.append((time.time(), log.message))
        except BaseException as error:  # noqa: BLE001
            exc = error
        t_end = time.time()
        t0 = time.monotonic()
        rel, rows = lib.release_time(HOST, PORT, t0, only=mine)  # right after the end, before anything else
        th.join(15)
        stop.set()
        final = admin.jobs.runs.get(run.id)
        msgs = [m for _, m in arrivals]
        want = [str(i) for i in range(1, 201)]
        if exc is not None:
            fail("follow", f"the stream raised {type(exc).__name__}: {exc}")
        if msgs != want:
            fail("follow", f"the stream yielded {len(msgs)} lines, first {msgs[:3]}, last {msgs[-3:]}; equal to 1..200: {msgs == want}")
        try:
            next(it)
            fail("follow", "next() after the end returned a line")
        except StopIteration:
            pass
        if final.state != "succeeded" or final.exit_code != 0:
            fail("follow", f"the run ended {final.state}, exit code {final.exit_code}")
        finished = final.finished_at.timestamp() if final.finished_at else None
        if finished is None:
            fail("follow", "the run has no finished_at")
        else:
            lag = t_end - finished
            if lag > 10.0:
                fail("follow", f"the stream ended {lag:.2f} s after the run finished (bound 10 s)")
        # The run's output, read without follow right after the end. The first read can be refused by the daemon while the container is
        # being removed (409 conflict, see the note); that is recorded as it is, and the same read is repeated every second for 30 s.
        output, first_error, output_after = [], None, None
        t_read = time.monotonic()
        while True:
            try:
                output = [log.message for log in admin.jobs.runs.logs(run.id)]
                output_after = round(time.monotonic() - t_read, 2)
                break
            except nca.errors.ContainerAppsError as error:
                first_error = first_error or f"{type(error).__name__}: {error}"
                say(f"read of the run's output refused {time.monotonic() - t_read:.2f} s after the end: {type(error).__name__}: {error}")
                if time.monotonic() - t_read > 30:
                    break
                time.sleep(1.0)
        if not output or output[-1] != "200" or (msgs and msgs[-1] != output[-1]):
            fail("follow", f"last number of the stream {msgs[-1:]} vs last line of the run's output {output[-1:]}")
        if output != want:
            fail("follow", f"the run's output read after the end has {len(output)} lines, not 1..200")
        # the admin and the poller clusters hold their own idle connections: only the stream's own socket is looked at
        if len(mine) != 1:
            fail("follow", f"expected 1 new socket while the stream is open, saw {sorted(mine)}")
        if rel is None or rel > lib.RELEASE_BOUND:
            fail("follow", f"the stream's socket is still held after the end: {rows}")
        say(f"the stream's socket {sorted(mine)}: released {rel} s after the end ({rows})")
        row = {
            "run": run.id, "trigger_to_first_line_s": round(arrivals[0][0] - t_trigger, 3) if arrivals else None,
            "first_to_last_line_s": round(arrivals[-1][0] - arrivals[0][0], 3) if arrivals else None,
            "stream_socket": sorted(mine), "stream_socket_released_after_end_s": None if rel is None else round(rel, 3),
            "output_read_first_error": first_error, "output_read_succeeded_after_s": output_after, "output_lines": len(output),
            "lines": len(msgs), "last_line_of_stream": msgs[-1] if msgs else None, "last_line_of_output": output[-1] if output else None,
            "state": final.state, "exit_code": final.exit_code,
            "stream_end_minus_finished_at_s": None if finished is None else round(t_end - finished, 3),
            "stream_end_minus_poll_saw_finished_s": None if seen["t_terminal"] is None else round(t_end - seen["t_terminal"], 3),
            "finished_at_minus_started_at_s": None if not final.started_at or not final.finished_at else round((final.finished_at - final.started_at).total_seconds(), 3),
            "attempt_machine": [a.get("machine_id") for a in final.attempts],
            "stream_error": None if exc is None else f"{type(exc).__name__}: {exc}",
        }
        gaps = sorted(b[0] - a[0] for a, b in zip(arrivals, arrivals[1:]))
        if gaps:
            row.update(gap_median_s=round(gaps[len(gaps) // 2], 3), gap_max_s=round(gaps[-1], 3))
        say(json.dumps(row))
        out.append(row)


def leave(out):
    say(f"== leave: sockets of this process to {HOST}:{PORT}; sdk {nca.__file__} ==")
    state = json.loads(STATE_FILE.read_text())
    run_id = state["long_run"]
    apps = lambda c: c.apps.logs(APP, follow=True)  # noqa: E731
    runs = lambda c: c.jobs.runs.logs(run_id, follow=True)  # noqa: E731
    mk = lambda: (nca.Cluster.from_env(), PORT)  # noqa: E731
    L = lib.Leave(HOST, say, fail, "live", mk)
    L.break_temporary("apps.logs break over a temporary", apps)
    L.break_temporary("jobs.runs.logs break over a temporary", runs)
    L.break_kept_then_close("apps.logs break, iterator kept, close()", apps)
    L.break_kept_then_close("jobs.runs.logs break, iterator kept, close()", runs)
    L.with_exit("apps.logs leaving a with block", apps)
    L.with_exit("jobs.runs.logs leaving a with block", runs)
    L.close_from_other_thread("apps.logs close() from a second thread", apps)
    L.close_from_other_thread("jobs.runs.logs close() from a second thread", runs)
    L.watch_thread("sync loop, close() from a second thread", "sync")
    L.watch_thread("async loop, close() from a second thread", "async")
    L.watch_with_exit("leaving the with block")
    L.watch_same_thread("close() in the iterating thread, sync", "sync")
    L.watch_same_thread("close() in the iterating thread, async", "async")
    L.watch_close_twice("close() three times")
    out.extend(L.rows)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=["setup", "follow", "leave", "teardown"])
    ap.add_argument("--out")
    args = ap.parse_args()
    rows: list = []
    {"setup": lambda: setup(), "teardown": lambda: teardown(), "follow": lambda: follow(rows), "leave": lambda: leave(rows)}[args.what]()
    if args.out:
        Path(args.out).write_text(json.dumps(rows, indent=1, default=str) + "\n", encoding="utf-8")
    if FAILURES:
        print(f"FAILED: {len(FAILURES)} expectation(s) not met")
        return 1
    print(f"{args.what}: every expectation met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
