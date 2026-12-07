"""Use Docker's recorded start time for actual one-shot jobs and minute ticks."""

import calendar
import csv
import datetime as dt
import json
import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

from bench import pct
from perf_cluster import Fleet
from perf_workloads import ready, wait_for


ARTIFACTS = Path(os.environ["PERF_ARTIFACTS"])
IMAGE = os.environ["NCA_PERF_BATCH_IMAGE"]
APP = "perf-batch"


def docker_ns(timestamp):
    head, fraction = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?Z",
                                 timestamp).groups()
    seconds = calendar.timegm(dt.datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").timetuple())
    return seconds * 1_000_000_000 + int((fraction or "").ljust(9, "0"))


class RuntimeWatch:
    def __init__(self, fleet):
        self.fleet = fleet
        self.watches = []
        self.starts = {}
        self.exits = {}
        self.pulls = []
        self.errors = []
        self.lock = threading.Lock()
        since = dt.datetime.now(dt.timezone.utc).isoformat()
        for machine in fleet.hosts:
            process = subprocess.Popen(
                ["docker", "exec", fleet.container(machine), "docker", "events", "--since", since,
                 "--filter", "type=container", "--filter", "type=image",
                 "--filter", "event=start", "--filter", "event=die", "--filter", "event=pull",
                 "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            worker = threading.Thread(target=self.read, args=(machine, process), daemon=True)
            self.watches.append((process, worker))
            worker.start()

    def read(self, machine, process):
        try:
            for line in process.stdout:
                event = json.loads(line)
                action = event["Action"]
                attrs = event["Actor"]["Attributes"]
                if event["Type"] == "image" and action == "pull":
                    with self.lock:
                        self.pulls.append((machine, attrs.get("name", "")))
                    continue
                alloc = attrs.get("nca.alloc", "")
                if not alloc.startswith(APP + "/"):
                    continue
                container = event["Actor"]["ID"]
                if action == "die":
                    with self.lock:
                        self.exits[container] = int(attrs["exitCode"])
                    continue
                output = self.fleet.exec(machine, "docker", "inspect", "--format", "{{.State.StartedAt}}",
                                         container)
                started = docker_ns(output.stdout.strip())
                app, job_run, ordinal = alloc.split("/")
                job, run_id = job_run.rsplit(".", 1)
                assert app == APP and ordinal.isdigit()
                with self.lock:
                    self.starts.setdefault(run_id, []).append((container, machine, job, int(ordinal), started))
        except Exception as error:
            with self.lock:
                self.errors.append(error)

    def complete(self, identifiers):
        with self.lock:
            if self.errors:
                raise self.errors[0]
            starts = self.starts
            exits = self.exits
            if not all(run in starts and all(row[0] in exits for row in starts[run]) for run in identifiers):
                return None
            assert all(len(starts[run]) == 1 and exits[starts[run][0][0]] == 0 for run in identifiers)
            return {run: starts[run][0] for run in identifiers}

    def close(self):
        broken = False
        for process, worker in self.watches:
            broken |= process.poll() is not None
            if process.poll() is None:
                process.terminate()
            worker.join(timeout=3)
            process.wait(timeout=5)
        assert not broken, "docker events disconnected before the window closed"


def submit_jobs(fleet, monitor, spec):
    answers = {}
    start = time.monotonic() + 1
    for sequence in range(210):
        time.sleep(max(0, start + sequence - time.monotonic()))
        assert time.monotonic() - (start + sequence) < .20
        answer = fleet.driver.request("POST", f"/v1/apps/{APP}/jobs", spec)
        received = time.time_ns()
        run = answer.get("id", answer.get("run"))
        assert run and run not in answers
        answers[run] = sequence, received
    completed = wait_for(lambda: monitor.complete(answers), "all 210 successful one-attempt jobs")
    return [(seq, run, received, completed[run]) for run, (seq, received) in answers.items() if seq >= 10]


def read_crons(fleet, monitor):
    minute = 60_000
    warm = (time.time_ns() // 1_000_000 // minute + 1) * minute
    lower, upper = warm + minute, warm + 10 * minute
    last_observation = upper / 1000 + 1
    print(f"PERF-021 warm_utc_ms={warm} first_utc_ms={lower} last_utc_ms={upper}", flush=True)
    time.sleep(max(0, last_observation - time.time()))
    leader = fleet.driver.request("GET", "/v1/status")["leader"]
    machine = next(m for m, r in fleet.members().items() if r["id"] == leader)

    def result():
        rows = fleet.exec(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db",
                          f"SELECT cron,scheduled_at,coalesce(job_run,'') FROM cron_occurrence "
                          f"WHERE scheduled_at BETWEEN {lower} AND {upper} ORDER BY scheduled_at,cron"
                          ).stdout.splitlines()
        if len(rows) < 200:
            return None
        assert len(rows) == 200
        parsed = [row.split("|") for row in rows]
        assert len({(cron, scheduled) for cron, scheduled, _ in parsed}) == 200
        assert len({cron for cron, _, _ in parsed}) == 20
        assert {int(when) for _, when, _ in parsed} == set(range(lower, upper + 1, minute))
        completed = monitor.complete([run for _, _, run in parsed])
        return [(cron, run, int(when) * 1_000_000, completed[run])
                for cron, when, run in parsed] if completed else None
    return wait_for(result, "200 cron occurrences and single successful runtime starts", timeout=60)


def main():
    mode, ca, *hosts = sys.argv[1:]
    print(f"PERF batch host_clock={time.get_clock_info('time').implementation} image={IMAGE}", flush=True)
    fleet = Fleet(ca, hosts)
    try:
        fleet.driver.apply("perf-batch-cache", 3, IMAGE, False, distinct=True,
                           command=["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"])
        wait_for(lambda: ready(fleet.driver, "perf-batch-cache", 3), "image warm on the three machines")
        pod_machines = {row["machine_id"] for row in fleet.driver.instances("perf-batch-cache")}
        assert len(pod_machines) == 3
        fleet.driver.delete("perf-batch-cache")
        job = {"name": "one-shot", "image": IMAGE, "command": ["sh", "-c", "exit 0"]}
        app = {"name": APP, "jobs": [job]}
        record = "PERF-020" if mode == "jobs" else "PERF-021"
        monitor = RuntimeWatch(fleet)
        if mode == "cron":
            app["crons"] = [{"name": f"minute-{i:02}", "schedule": "* * * * *",
                             "concurrency": "allow", "job": job["name"]} for i in range(20)]
        try:
            fleet.driver.request("PUT", "/v1/blueprint", {"apps": [app]})
            rows = submit_jobs(fleet, monitor, job) if mode == "jobs" else read_crons(fleet, monitor)
        finally:
            monitor.close()
        samples = []
        with (ARTIFACTS / (record.lower() + ".csv")).open("w") as file:
            writer = csv.writer(file)
            writer.writerow(("case", "run", "from_ns", "machine", "job", "ordinal", "started_ns", "delay_s"))
            for index, run, anchor, (_, machine, job_name, ordinal, started) in rows:
                elapsed = (started - anchor) / 1_000_000_000
                writer.writerow((index, run, anchor, machine, job_name, ordinal, started, elapsed))
                samples.append(elapsed)
        assert len(samples) == 200 and not monitor.errors
        p50, p99 = pct(samples, .50), pct(samples, .99)
        low, high = (1.5, 3) if mode == "jobs" else (2, 4)
        print(f"{record} n={len(samples)} p50_s={p50:.6f} p99_s={p99:.6f} min_s={min(samples):.6f} "
              f"max_s={max(samples):.6f} image_pulls={len(monitor.pulls)} "
              f"absolute_pass={p50 <= low and p99 <= high and (mode != 'cron' or min(samples) >= 0)}")
        assert not monitor.pulls, "runtime reported image pulls in the measurement window"
    finally:
        fleet.driver.close()


if __name__ == "__main__":
    main()
