"""Time a real follower mutation stream across leader process SIGKILLs."""

import csv
import http.client
import json
import os
import ssl
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from perf_cluster import Fleet, summarize
from perf_workloads import Daemon, ready, wait_for


RATE = 10
ARTIFACTS = Path(os.environ["PERF_ARTIFACTS"])


class Writers:
    def __init__(self, host, ca):
        self.host = host
        self.context = ssl.create_default_context(cafile=ca)
        self.token = os.environ["NCA_PERF_ADMIN"]
        self.local = threading.local()
        self.quit = threading.Event()
        self.rows = []
        self.lock = threading.Lock()

    def connection(self):
        if not hasattr(self.local, "conn"):
            self.local.conn = http.client.HTTPSConnection(self.host, 7400, context=self.context, timeout=14)
        return self.local.conn

    def write(self, sequence):
        body = json.dumps({"apps": [{"name": "probe", "pods": [{
            "name": "idle", "image": "busybox:stable", "replicas": 0, "env": {"FIXTURE_MARK": str(sequence)},
        }]}]})
        headers = {"Authorization": f"Bearer {self.token}", "Idempotency-Key": str(uuid.uuid4()),
                   "Content-Type": "application/json"}
        first_sent = time.monotonic()
        for retry in range(4):
            conn = self.connection()
            sent_at = time.monotonic()
            try:
                conn.request("PUT", "/v1/blueprint", body, headers)
                reply = conn.getresponse()
                response = json.loads(reply.read())
                status = reply.status
                code = response.get("error", {}).get("code", "")
            except (OSError, EOFError, http.client.HTTPException):
                conn.close()
                status, code = 0, "connection_error"
            answered = time.monotonic()
            with self.lock:
                self.rows.append((sequence, retry, first_sent, sent_at, answered, status, code))
            if 200 <= status < 300 or code not in ("unavailable", "unknown_outcome"):
                return
            time.sleep(.1)

    def run(self, start):
        with ThreadPoolExecutor(max_workers=48) as pool:
            tasks = []
            index = 0
            while not self.quit.is_set():
                scheduled = start + index / RATE
                if self.quit.wait(max(0, scheduled - time.monotonic())):
                    break
                tasks.append(pool.submit(self.write, index))
                index += 1
            for task in tasks:
                task.result()

    def successes(self, when):
        with self.lock:
            return sorted((sent_at, answer) for _, _, _, sent_at, answer, status, _ in self.rows
                          if 200 <= status < 300 and answer >= when)


def main():
    ca, *hosts = sys.argv[1:]
    fleet = Fleet(ca, hosts)
    waits = []
    journal_since = time.time_ns() // 1_000_000_000
    try:
        fleet.start_pods(10)
        # Keep the process dead until the successor replies. The service and Raft timing
        # configuration is unchanged apart from supervisor auto-restart during the fault.
        for machine in fleet.hosts:
            fleet.exec(machine, "install", "-d", "/run/systemd/system/nca.service.d")
            fleet.exec(machine, "tee", "/run/systemd/system/nca.service.d/perf-no-restart.conf",
                       data="[Service]\nRestart=no\n")
            fleet.exec(machine, "systemctl", "daemon-reload")
            assert fleet.exec(machine, "systemctl", "show", "-p", "Restart", "--value",
                              "nca.service").stdout.strip() == "no"
        with (ARTIFACTS / "perf007-requests.csv").open("w") as file:
            table = csv.writer(file)
            table.writerow(("run", "leader", "follower", "request", "retry", "first_sent_s",
                            "sent_s", "answered_s", "kill_return_s", "status", "code"))
            for repetition in range(8):
                assert fleet.all_ready()
                def leader_known():
                    state = fleet.driver.request("GET", "/v1/status")
                    return state if state["leader"] in state["voters"] else None
                start_state = wait_for(leader_known, "restored local leader observation")
                assert len(start_state["voters"]) == 3 and ready(fleet.driver, "perf", 10)
                roster = fleet.members()
                leader_id = start_state["leader"]
                leader = next(m for m, r in roster.items() if r["id"] == leader_id)
                follower = next(m for m, r in roster.items() if r["id"] != leader_id and r["voter"])
                workload = Writers(fleet.hosts[follower], ca)
                observer = Daemon(fleet.hosts[follower], ca, None)
                start = time.monotonic()
                with ThreadPoolExecutor(max_workers=1) as scheduler:
                    control = scheduler.submit(workload.run, start)
                    try:
                        time.sleep(3)
                        wait_for(lambda: len(workload.successes(time.monotonic() - 3)) >= 20,
                                 "twenty replies in three seconds before the kill", timeout=10)
                        assert observer.request("GET", "/v1/status")["leader"] == leader_id
                        fleet.exec(leader, "systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main",
                                   "nca.service")
                        killed = time.monotonic()
                        killed_wall_ns = time.time_ns()
                        before = [answer for _, answer in workload.successes(killed - 3) if answer <= killed]
                        assert len(before) >= 20
                        first = wait_for(lambda: min((answer for _, answer in workload.successes(killed)),
                                                     default=None), "a successful follower write", timeout=16)
                        submitted = wait_for(lambda: min((answer for sent, answer in workload.successes(killed)
                                                         if sent >= killed), default=None),
                                             "a successful newly submitted follower write", timeout=16)
                        after = observer.request("GET", "/v1/status")["leader"]
                        assert after and after != leader_id
                    finally:
                        workload.quit.set()
                        observer.close()
                        control.result()
                gap = first - max(before)
                safe_gap = submitted - max(before)
                print(f"PERF-007 run={repetition} killed={leader} follower={follower} "
                      f"prior_successes={len(before)} gap_s={gap:.6f} new_write_gap_s={safe_gap:.6f} "
                      f"kill_wall_ns={killed_wall_ns} first_success_wall_ns="
                      f"{killed_wall_ns + round(1e9 * (first - killed))}", flush=True)
                if repetition:
                    waits.append(gap)
                for seq, retry, first_sent, sent, answered, status, code in workload.rows:
                    table.writerow((repetition, leader, follower, seq, retry, first_sent - start,
                                    sent - start, answered - start, killed - start, status, code))
                file.flush()
                fleet.exec(leader, "systemctl", "start", "nca.service")
                if leader == "m1":
                    fleet.driver.conn.close()
                wait_for(lambda: all(fleet.all_ready(host) for host in fleet.hosts),
                         "all three endpoints serve after leader restart")
                wait_for(lambda: ready(fleet.driver, "perf", 10), "ten Ready after leader restart")
        summarize("PERF-007", waits, comparator="pending", absolute_pass=sorted(waits)[3] <= 3 and max(waits) <= 6)
    finally:
        for machine in fleet.hosts:
            entries = fleet.exec(machine, "journalctl", "-u", "nca.service", "--no-pager",
                                 "-o", "short-unix", "--since", f"@{journal_since}", "-g",
                                 "became leader; starting leader tasks|leader term ended; leader tasks stopped",
                                 check=False)
            with (ARTIFACTS / f"{machine}-leader-terms.log").open("w") as log:
                for line in entries.stdout.splitlines():
                    # Scope artifacts to timestamp and term, without retaining journal context.
                    fields = line.split()
                    term = next((field for field in fields if field.startswith("term=")), "")
                    if fields and fields[0].replace(".", "", 1).isdigit() and term[5:].isdigit():
                        phase = "leader_started" if "became leader;" in line else "leader_ended"
                        print(fields[0], phase, term, file=log)
        fleet.driver.close()


if __name__ == "__main__":
    main()
