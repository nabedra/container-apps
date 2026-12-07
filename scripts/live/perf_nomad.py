"""Hosted Nomad measurements with matching fleet and workload preconditions."""

import csv
import http.client
import json
import os
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_cluster import docker, summarize
from perf_workloads import wait_for


ARTIFACTS = Path(os.environ["PERF_ARTIFACTS"])
SERVICE = "nomad-review.service"
ALLOC_LABEL = "com.hashicorp.nomad.alloc_id"
JOB_LABEL = "review.nomad.job"
IDLE_COMMAND = ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"]


class Api:
    def __init__(self, host):
        self.connection = http.client.HTTPConnection(host, 4646, timeout=2)

    def request(self, method, path, body=None):
        try:
            self.connection.request(method, path, json.dumps(body) if body is not None else None,
                                    {"Content-Type": "application/json"} if body is not None else {})
            response = self.connection.getresponse()
            wire = response.read()
            return response.status, json.loads(wire) if response.status < 300 else None
        except (OSError, http.client.HTTPException):
            self.close()
            return 0, None

    def get(self, path):
        status, response = self.request("GET", path)
        return response if status == 200 else None

    def close(self):
        self.connection.close()


class Fleet:
    def __init__(self, hosts):
        self.hosts = dict(zip((f"m{i}" for i in range(1, len(hosts) + 1)), hosts))
        self.servers = int(os.environ["NOMAD_PERF_SERVERS"])
        self.clients = int(os.environ["NOMAD_PERF_CLIENTS"])
        self.api = Api(hosts[0])

    @staticmethod
    def container(machine):
        return f"{os.environ['LIVE_PREFIX']}-{machine}"

    def exec(self, machine, *args, check=True):
        return docker("exec", self.container(machine), *args, check=check).stdout.strip()

    def leader(self, api=None):
        leader = (api or self.api).get("/v1/status/leader")
        return next((name for name, addr in self.hosts.items() if leader == f"{addr}:4647"), None)

    def ready(self):
        members = self.api.get("/v1/agent/members")
        voters = self.api.get("/v1/operator/raft/configuration")
        nodes = self.api.get("/v1/nodes")
        if not (members and voters and nodes and self.leader()):
            return False
        return (sum(row["Status"] == "alive" for row in members["Members"]) == self.servers
                and sum(row["Voter"] for row in voters["Servers"]) == self.servers
                and len(nodes) == self.clients and all(row["Status"] == "ready" for row in nodes))

    def submit(self, name, image, command, replicas=1, on=None, batch=False):
        task = {"Name": "measured", "Driver": "docker", "Config": {"image": image,
                "command": command[0], "args": command[1:], "force_pull": False,
                # The driver schema wraps label maps in a list for JSON registrations.
                "labels": [{JOB_LABEL: name}]},
                "Resources": {"CPU": 50, "MemoryMB": 32}}
        group = {"Name": "measured", "Count": replicas, "Tasks": [task]}
        if on is not None:
            group["Constraints"] = [{"LTarget": "${node.unique.name}", "RTarget": on, "Operand": "="}]
        if batch:
            group["RestartPolicy"] = {"Attempts": 0, "Mode": "fail"}
            group["ReschedulePolicy"] = {"Attempts": 0, "Unlimited": False}
        spec = {"ID": name, "Name": name, "Datacenters": ["dc1"],
                "Type": "batch" if batch else "service", "TaskGroups": [group]}
        status, result = self.api.request("POST", "/v1/jobs", {"Job": spec})
        assert status == 200 and result and result["EvalID"], f"Nomad job register status={status}"
        return result

    def tasks(self, name):
        return self.api.get(f"/v1/job/{name}/allocations") or []

    def start_ready(self, image, on=None):
        self.submit("perf-idle", image, IDLE_COMMAND, replicas=10, on=on)
        try:
            wait_for(lambda: self.running("perf-idle", 10), "10 running Nomad tasks", timeout=100)
        except RuntimeError:
            self.task_diagnostics("perf-idle")
            raise
        if on:
            assert len(self.runtime(on, "perf-idle")) == 10

    def running(self, name, count):
        tasks = self.tasks(name)
        return len(tasks) == count and all(row["ClientStatus"] == "running" for row in tasks)

    def runtime(self, machine, name):
        return self.exec(machine, "docker", "ps", "-aq", "--filter", f"label={JOB_LABEL}={name}").splitlines()

    def task_diagnostics(self, name):
        tasks = self.tasks(name)
        kinds = ("cni", "network", "docker", "permission denied", "constraint", "insufficient",
                 "mount", "image", "privilege", "capability", "not found", "address", "label",
                 "invalid value", "list of map")
        counts = Counter(task["ClientStatus"] for task in tasks)
        print(f"Nomad job={name} allocations={len(tasks)} "
              f"status_counts={dict(counts)}",
              flush=True)
        for alloc in tasks[:3]:
            detail = self.api.get(f"/v1/allocation/{alloc['ID']}") or {}
            for state in (detail.get("TaskStates") or {}).values():
                for event in state.get("Events", []):
                    message = (event.get("DisplayMessage") or "").lower()
                    matched = [word for word in kinds if word in message]
                    print(f"Nomad task_event={event.get('Type')} categories={','.join(matched)}", flush=True)
        for evaluation in (self.api.get(f"/v1/job/{name}/evaluations") or [])[:3]:
            failed = evaluation.get("FailedTGAllocs") or {}
            reasons = set()
            for placement in failed.values():
                reasons.update(word for word in kinds if word in json.dumps(placement).lower())
            print(f"Nomad eval_status={evaluation.get('Status')} placement_failure={bool(failed)} "
                  f"categories={','.join(sorted(reasons))}", flush=True)


def store_variable(api, path, marker):
    body = {"Path": path, "Items": {"n": str(marker)}}
    status, item = api.request("PUT", f"/v1/var/{path}?cas=0", body)
    if status == 409:
        item = api.get(f"/v1/var/{path}")
    valid = bool(item and item.get("Items") == body["Items"] and item.get("ModifyIndex", 0) > 0)
    return status, valid


def resource_sample(fleet, machine):
    fields = fleet.exec(machine, "sh", "-eu", "-c", r'''
group=$(systemctl show -p ControlGroup --value nomad-review.service)
test -n "$group"
prefix="/sys/fs/cgroup$group"
main=$(systemctl show -p MainPID --value nomad-review.service)
find "$prefix" -name cgroup.procs -exec cat {} + | sort -un |
while read -r pid; do
    awk -v main="$main" -v pid="$pid" '/^VmRSS:/ { print $2, (pid != main) }' "/proc/$pid/status" 2>/dev/null || true
done | awk '{sum += $1; helper += $2; n++} END {if (!n) exit 1; print sum, n, helper}'
awk '$1 == "usage_usec" {print $2}' "$prefix/cpu.stat"
''').split()
    return tuple(map(int, fields))


def measure_resources(fleet, leader_case, image):
    record = "PERF-003" if leader_case else "PERF-002"
    machine = fleet.leader() if leader_case else "m4"
    assert machine
    fleet.start_ready(image, on=machine)
    if leader_case:
        for i in range(1_000):
            status, new = store_variable(fleet.api, f"review/warmup/{i}", i)
            assert status == 200 and new
    time.sleep(120)
    assert fleet.running("perf-idle", 10) and len(fleet.runtime(machine, "perf-idle")) == 10
    epoch = int(time.time())
    start = time.monotonic()
    snapshots = []
    with (ARTIFACTS / f"nomad-{record.lower()}.csv").open("w") as file:
        writer = csv.writer(file)
        writer.writerow(("tick", "seconds", "rss_kib", "nomad_processes", "helpers", "cpu_usec"))
        for i in range(301):
            time.sleep(max(0, start + i - time.monotonic()))
            rss, processes, helpers, usage = resource_sample(fleet, machine)
            row = (time.monotonic() - start, rss, processes, helpers, usage)
            snapshots.append(row)
            writer.writerow((i, *row))
    assert fleet.running("perf-idle", 10) and len(fleet.runtime(machine, "perf-idle")) == 10
    if leader_case:
        assert fleet.leader() == machine
        changed = fleet.exec(machine, "journalctl", "--since", f"@{epoch}", "-u", SERVICE,
                             "--no-pager", "-g", "entering (leader|follower) state", check=False)
        assert not changed, "Nomad leadership changed in observed interval"
    initial, final = snapshots[0], snapshots[-1]
    elapsed = final[0] - initial[0]
    cpu = (final[-1] - initial[-1]) / elapsed / 10_000
    minimum_helpers = min(row[3] for row in snapshots[1:])
    print(f"{record} engine=nomad machine={machine} samples=300 elapsed_s={elapsed:.3f} "
          f"rss_p95_kib={pct([row[1] for row in snapshots[1:]], .95)} cpu_pct={cpu:.5f} "
          f"helpers_min={minimum_helpers} helpers_max={max(row[3] for row in snapshots[1:])}", flush=True)
    assert minimum_helpers >= 10, "expected per-task helpers in the measured service cgroup"


def measure_suspicion(fleet):
    target = "m5"
    with (ARTIFACTS / "nomad-perf005.csv").open("w") as file:
        table = csv.writer(file)
        table.writerow(("repetition", "nomad_kill_to_down_s", "polls"))
        delays = []
        for repetition in range(8):
            assert fleet.ready()
            row = next(row for row in fleet.api.get("/v1/nodes") if row["Name"] == target)
            path = f"/v1/node/{row['ID']}"
            assert row["Status"] == "ready"
            docker("kill", "-s", "KILL", fleet.container(target))
            killed = time.monotonic()
            count = 0
            while time.monotonic() - killed < 120:
                row = fleet.api.get(path)
                observed = time.monotonic()
                count += 1
                if row and row["Status"] == "down":
                    break
                time.sleep(max(0, killed + count / 10 - observed))
            else:
                raise AssertionError("Nomad did not reach down in 120 seconds")
            elapsed = observed - killed
            print(f"PERF-005 engine=nomad run={repetition} elapsed_s={elapsed:.6f} polls={count}", flush=True)
            if repetition:
                delays.append(elapsed)
                table.writerow((repetition, elapsed, count))
                file.flush()
            docker("start", fleet.container(target))
            wait_for(fleet.ready, "five-node Nomad roster after killed client restart", timeout=120)
    summarize("PERF-005", delays, engine="nomad")


class VariableWriters:
    def __init__(self, host, repetition):
        self.host = host
        self.repetition = repetition
        self.finished = threading.Event()
        self.local = threading.local()
        self.lock = threading.Lock()
        self.rows = []

    def write(self, sequence):
        if not hasattr(self.local, "api"):
            self.local.api = Api(self.host)
        path = f"review/failover/{self.repetition}/{sequence}"
        for attempt in range(4):
            sent = time.monotonic()
            status, valid = store_variable(self.local.api, path, sequence)
            answered = time.monotonic()
            with self.lock:
                self.rows.append((sequence, attempt, sent, answered, status, valid))
            if valid or status not in (0, 409, 500, 502, 503, 504):
                break
            if self.finished.wait(.1):
                break

    def send(self, start):
        with ThreadPoolExecutor(max_workers=48) as writers:
            jobs = []
            index = 0
            while not self.finished.wait(max(0, start + index / 10 - time.monotonic())):
                jobs.append(writers.submit(self.write, index))
                index += 1
            for job in jobs:
                job.result()

    def successes(self, lower, upper=float("inf")):
        with self.lock:
            return [answer for _, _, _, answer, _, success in self.rows if success and lower <= answer < upper]


def measure_failover(fleet, image):
    fleet.start_ready(image)
    gaps = []
    with (ARTIFACTS / "nomad-perf007-requests.csv").open("w") as file:
        table = csv.writer(file)
        table.writerow(("repetition", "leader", "follower", "sequence", "attempt", "sent_s",
                        "answer_s", "status", "valid", "kill_return_s"))
        for i in range(8):
            assert fleet.ready() and fleet.running("perf-idle", 10)
            leader = fleet.leader()
            follower = next(machine for machine in fleet.hosts if machine != leader)
            witness = Api(fleet.hosts[follower])
            stream = VariableWriters(fleet.hosts[follower], i)
            start = time.monotonic()
            with ThreadPoolExecutor(max_workers=1) as scheduler:
                work = scheduler.submit(stream.send, start)
                try:
                    time.sleep(3)
                    wait_for(lambda: len(stream.successes(time.monotonic() - 3)) >= 20,
                             "twenty successful Nomad writes in preceding three seconds", timeout=12)
                    assert fleet.leader(witness) == leader
                    fleet.exec(leader, "systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main", SERVICE)
                    killed = time.monotonic()
                    before = stream.successes(killed - 3, killed)
                    assert len(before) >= 20
                    first = wait_for(lambda: min(stream.successes(killed), default=None),
                                     "first post-kill Nomad write", timeout=20)
                    successor = fleet.leader(witness)
                    assert successor and successor != leader
                finally:
                    stream.finished.set()
                    work.result()
                    witness.close()
            gap = first - max(before)
            print(f"PERF-007 engine=nomad run={i} killed={leader} follower={follower} "
                  f"prior_successes={len(before)} gap_s={gap:.6f}", flush=True)
            if i:
                gaps.append(gap)
            for seq, attempt, sent, answer, status, success in stream.rows:
                table.writerow((i, leader, follower, seq, attempt, sent - start, answer - start,
                                status, success, killed - start))
            file.flush()
            fleet.exec(leader, "systemctl", "start", SERVICE)
            wait_for(lambda: fleet.ready() and fleet.running("perf-idle", 10),
                     "restored three Nomad voters, clients and ten workloads", timeout=120)
    summarize("PERF-007", gaps, engine="nomad")


class JobRuntime:
    # Inspect inside the VM as soon as its engine reports the start. A one-shot task can
    # exit and be collected before a second outer docker exec reaches the nested engine.
    OBSERVE = r"""
set -euo pipefail
docker events --filter type=container --filter type=image \
    --filter event=start --filter event=die --filter event=pull \
    --format '{{.Type}}|{{.Action}}|{{.Actor.ID}}|{{index .Actor.Attributes "review.nomad.job"}}|{{index .Actor.Attributes "com.hashicorp.nomad.alloc_id"}}|{{index .Actor.Attributes "exitCode"}}' |
while IFS='|' read -r type action container job alloc code; do
    if [[ $type == image && $action == pull ]]; then
        printf 'pull|||\n'
    elif [[ $job == perf-batch-* && $action == start ]]; then
        if ! stamp=$(docker inspect --format '{{.State.StartedAt}}' "$container"); then
            printf 'inspect-failed|%s|%s|%s\n' "$alloc" "$container" "$job"
            exit 3
        fi
        printf 'start|%s|%s|%s\n' "$alloc" "$container" "$stamp"
    elif [[ $job == perf-batch-* && $action == die ]]; then
        printf 'die|%s|%s|%s\n' "$alloc" "$container" "$code"
    fi
done
"""

    def __init__(self, fleet):
        self.fleet = fleet
        self.starts = {}
        self.exits = {}
        self.pulls = 0
        self.errors = []
        self.watches = []
        for machine in fleet.hosts:
            watch = subprocess.Popen(["docker", "exec", fleet.container(machine), "bash", "-c", self.OBSERVE],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            reader = threading.Thread(target=self.read, args=(machine, watch))
            self.watches.append((watch, reader))
            reader.start()

    def read(self, machine, watch):
        from perf_batch import docker_ns

        try:
            for text in watch.stdout:
                action, alloc, container, value = text.rstrip("\n").split("|")
                if action == "pull":
                    self.pulls += 1
                elif action == "start":
                    assert alloc not in self.starts, "duplicate batch task start"
                    self.starts[alloc] = (machine, docker_ns(value), container)
                elif action == "die":
                    assert alloc not in self.exits, "duplicate batch task exit"
                    self.exits[alloc] = (int(value), container)
                else:
                    raise RuntimeError(f"Nomad Docker inspect lost {value} on {machine}")
        except Exception as error:
            self.errors.append(error)

    def close(self):
        unexpected = any(watch.poll() is not None for watch, _ in self.watches)
        for watch, reader in self.watches:
            if watch.poll() is None:
                watch.terminate()
            watch.wait(timeout=5)
            reader.join(timeout=5)
            assert not reader.is_alive()
        if self.errors:
            raise self.errors[0]
        assert not unexpected, "Docker task/event watch ended early"


def measure_batch(fleet, image):
    arrival = {}
    runtime = JobRuntime(fleet)
    try:
        start = time.monotonic() + 1
        for i in range(210):
            scheduled = start + i
            time.sleep(max(0, scheduled - time.monotonic()))
            assert time.monotonic() - scheduled < .20
            name = f"perf-batch-{i:03d}"
            fleet.submit(name, image, ["sh", "-c", "exit 0"], batch=True)
            arrival[name] = time.time_ns()
            if i == 0:
                # The first warmup proves the task can start and exit before starting the timer.
                try:
                    wait_for(lambda: any(t["ClientStatus"] == "complete" for t in fleet.tasks(name)),
                             "first Nomad warm-up job completes", timeout=60)
                except RuntimeError:
                    fleet.task_diagnostics(name)
                    raise
                start = time.monotonic()

        def all_complete():
            rows = fleet.api.get("/v1/allocations") or []
            rows = [row for row in rows if row["JobID"] in arrival]
            assert len(rows) == len({row["JobID"] for row in rows}), "job used multiple allocations"
            if runtime.errors:
                raise runtime.errors[0]
            if len(rows) != len(arrival) or any(row["ClientStatus"] != "complete" for row in rows):
                return None
            if not all(row["ID"] in runtime.starts and row["ID"] in runtime.exits for row in rows):
                return None
            return {row["ID"]: row["JobID"] for row in rows}

        try:
            expected = wait_for(all_complete, "210 Nomad batch jobs each complete once", timeout=45)
        except RuntimeError:
            fleet.task_diagnostics("perf-batch-000")
            raise
    finally:
        runtime.close()
    assert runtime.starts.keys() == expected.keys() == runtime.exits.keys()
    samples = []
    with (ARTIFACTS / "nomad-perf020.csv").open("w") as file:
        table = csv.writer(file)
        table.writerow(("job", "machine", "register_answer_ns", "started_ns", "elapsed_s"))
        for alloc, (machine, started, container) in runtime.starts.items():
            assert runtime.exits[alloc] == (0, container)
            name = expected[alloc]
            if int(name.rsplit("-", 1)[1]) >= 10:
                delay = (started - arrival[name]) / 1e9
                samples.append(delay)
                table.writerow((name, machine, arrival[name], started, delay))
    assert len(samples) == 200 and not runtime.pulls
    print(f"PERF-020 engine=nomad n=200 p50_s={pct(samples, .50):.6f} p99_s={pct(samples, .99):.6f} "
          f"min_s={min(samples):.6f} max_s={max(samples):.6f} image_pulls={runtime.pulls}")


def main():
    mode, *hosts = sys.argv[1:]
    fleet = Fleet(hosts)
    image = os.environ.get("NCA_PERF_BATCH_IMAGE", "busybox:stable")
    try:
        wait_for(fleet.ready, "all pinned Nomad Raft voters and Docker clients", timeout=160)
        print(f"Nomad quorum leader={fleet.leader()} voters={fleet.servers} clients={fleet.clients}", flush=True)
        for machine in fleet.hosts:
            cache_id = fleet.exec(machine, "docker", "image", "inspect", "--format", "{{.Id}}", image)
            assert cache_id == os.environ["NOMAD_PERF_IMAGE_ID"]
        if mode.startswith("resources-"):
            measure_resources(fleet, mode == "resources-leader", image)
        elif mode == "suspicion":
            measure_suspicion(fleet)
        elif mode == "failover":
            measure_failover(fleet, image)
        else:
            assert mode == "jobs"
            measure_batch(fleet, image)
    finally:
        fleet.api.close()


if __name__ == "__main__":
    main()
