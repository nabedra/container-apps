#!/usr/bin/env python3
"""Temporarily control wall time for the fixture's nca services."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile
import time
from uuid import uuid4

from attempts import WORKER, create, event_at, intervals, poll, run_read, selector, started, wait_state
from replay import clear, invoke, leader, rows
from v3_fixture import FIXTURE, Http, VOTERS, emit, local, sdk, start_fixture


DROP_IN = "/etc/systemd/system/nca.service.d/90-vrun-clock.conf"
INTERPOSER = "/usr/local/lib/vrun-clock.so"
CLOCK = "/var/lib/nca/vrun-clock-ms"
MACHINES = VOTERS + (WORKER,)


def healthy(machine):
    try:
        status = Http(machine).ok("GET", "cluster/status")
        return status["quorum_available"] and status["machine_count"] == 4 and len(status["voter_ids"]) == 3
    except (OSError, AssertionError):
        return False


def write_offset(machine, offset):
    local(machine, "sh", "-ec",
          f"cat > {CLOCK}.tmp; mv {CLOCK}.tmp {CLOCK}", data=f"{offset}\n".encode())


@contextmanager
def virtual_clock(*, restart_delay=None):
    with tempfile.TemporaryDirectory(prefix="vrun-clock-") as directory:
        shim = Path(directory) / "clock.so"
        subprocess.run(["cc", "-Wall", "-Wextra", "-Werror", "-fPIC", "-shared",
                        "-o", str(shim), str(Path(__file__).with_name("realtime.c"))], check=True)
        changed = []
        offset = 0

        def set_offset(new_offset):
            nonlocal offset
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(lambda machine: write_offset(machine, new_offset), MACHINES))
            offset = new_offset
            emit("controlled clock", offset_ms=offset, machines=MACHINES, real_epoch_ms=round(time.time() * 1000))

        def now():
            return round(time.time() * 1000) + offset

        try:
            config = f"[Service]\nEnvironment=LD_PRELOAD={INTERPOSER}\n"
            if restart_delay is not None:
                config += f"RestartSec={restart_delay}s\n"
            initial_leader = leader()
            ordered = [machine for machine in MACHINES if machine != initial_leader] + [initial_leader]
            for machine in ordered:
                local(machine, "test", "!", "-e", DROP_IN)
                local(machine, "test", "!", "-e", INTERPOSER)
                local(machine, "test", "!", "-e", CLOCK)
                subprocess.run(["docker", "cp", str(shim), f"{FIXTURE}-{machine}:{INTERPOSER}"], check=True,
                               capture_output=True)
                changed.append(machine)
                local(machine, "sh", "-ec",
                      f"mkdir -p $(dirname {DROP_IN}); cat > {DROP_IN}; systemctl daemon-reload;"
                      " systemctl restart nca", data=config.encode())
                if machine in VOTERS:
                    poll(lambda: healthy(machine))
            yield set_offset, now
        finally:
            errors = []
            for machine in changed:
                try:
                    local(machine, "sh", "-ec",
                          f"rm -f {DROP_IN} {INTERPOSER} {CLOCK}; systemctl daemon-reload; systemctl restart nca")
                    if machine in VOTERS:
                        poll(lambda: healthy(machine))
                except Exception as error:
                    errors.append(error)
            if errors:
                raise ExceptionGroup("failed to restore one or more fixture services", errors)
            emit("restored fixture clocks", machines=changed)


def queue_and_deadline():
    job = f"manual-{uuid4().hex[:8]}-clock"
    label = f"{job}-owner"
    since = int(time.time()) - 1
    with virtual_clock() as (advance, now), sdk() as cluster:
        try:
            advance(-7_500_000)
            # Omit options on the wire, so the daemon supplies both defaults.
            deployment = create(cluster, job, "trap 'exit 0' TERM; while :; do sleep 0.1; done",
                                requires={label: "closed"}, stop_timeout="4s", daemon_defaults=True)
            request_at = now()
            admitted, request = invoke("m4", job, f"{job}-run")
            run = admitted["id"]
            assert abs(admitted["created_at"] - request_at) < 4000, (admitted, request_at)
            assert admitted["state"] == "pending" and admitted["attempts"][0]["started_at"] is None
            advance(-3_800_000)
            still_queued = run_read(run)
            passed_ms = now() - still_queued["created_at"]
            assert passed_ms >= 3_600_000 and still_queued["state"] == "pending"
            assert still_queued["attempts"][0]["pod_id"] is None
            selector(label, "closed")
            active = poll(lambda: run_read(run, started))
            attempt, = active["attempts"]
            assert attempt["pending_ms"] >= 3_600_000, active
            assert abs(attempt["started_at"] - now()) < 4000, (active, now())
            pinned, = rows("m2", f"SELECT json_extract(spec,'$.job.timeout') AS timeout,"
                           f"json_extract(spec,'$.job.retries') AS retries FROM run WHERE id='{run}'")
            assert pinned == {"timeout": "3600000ms", "retries": 0}
            deadline = attempt["started_at"] + 3_600_000
            offset_before_deadline = deadline - round(time.time() * 1000) - 4500
            assert offset_before_deadline < 0
            advance(offset_before_deadline)
            assert now() < deadline and run_read(run)["state"] == "running"
            terminal = wait_state(run, "failed", seconds=10)
            observed, = intervals(terminal, since)
            signal = event_at(observed, "kill", "15")
            actual_at = signal["at_ns"] / 1_000_000 + offset_before_deadline
            assert deadline <= actual_at <= deadline + 3000, (deadline, actual_at, terminal)
            assert len(terminal["attempts"]) == 1 and terminal["revision"] == deployment.revision
            assert terminal["reason"] == "the run timed out after 3600000 ms"
            emit("controlled default timeout", request_id=request, queue_ms=passed_ms,
                 queued=still_queued, started=active, terminal=terminal, deadline_ms=deadline,
                 pin=pinned, deadline_to_sigterm_ms=actual_at - deadline, runtime=observed)
        finally:
            clear(cluster, job)
            selector(label, None)


if __name__ == "__main__":
    start_fixture()
    queue_and_deadline()
