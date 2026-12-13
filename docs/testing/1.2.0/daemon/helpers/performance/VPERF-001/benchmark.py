"""Run one release arm and write one JSON object per observation to stdout."""

import argparse
import datetime as dt
import hashlib
import http.client
import ipaddress
import json
import platform
import queue
import re
import subprocess
import threading
import time
import uuid
from contextlib import closing
from pathlib import Path

import nabedra_container_apps as sdk
from nabedra_container_apps._key import ApiKey

HERE = Path(__file__).parent
PREFIX = "nca-v3batch"
SUBNET = "172.31.237"
MACHINES = ("m1", "m2", "m3", "m4")
HTTP = ["sh", "-ec", "mkdir -p /www; printf 'ok\\n' >/www/index.html; "
        "httpd -f -p 8080 -h /www & child=$!; trap 'kill $child; exit 0' TERM; wait $child"]
NGINX = ["sh", "-ec", "exec nginx -g 'daemon off;'"]
DNS_HTTP = ["sh", "-ec", "python -m http.server 8080 >/dev/null 2>&1 & "
            "child=$!; trap 'kill $child; exit 0' TERM; wait $child"]
RUN = ["sh", "-ec", "exit 0"]


def emit(kind, **values):
    print(json.dumps({"kind": kind, **values}, sort_keys=True), flush=True)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait(read, message, seconds=100):
    deadline = time.monotonic() + seconds
    while True:
        result = read()
        if result:
            return result
        if time.monotonic() >= deadline:
            raise TimeoutError(message)
        time.sleep(0.10)


def docker(machine, *args, data=None, timeout=15):
    arguments = ["docker", "exec", "-i", f"{PREFIX}-{machine}", "docker", *args]
    return subprocess.run(arguments, text=True, input=data, capture_output=True, check=True, timeout=timeout).stdout


def machine_exec(machine, *args):
    return subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", *args], text=True,
                          capture_output=True, check=True, timeout=15).stdout.strip()


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def docker_time_ns(timestamp):
    whole, _, fraction = timestamp.rstrip("Z").partition(".")
    moment = dt.datetime.fromisoformat(whole).replace(tzinfo=dt.timezone.utc)
    return int(moment.timestamp()) * 1_000_000_000 + int(fraction.ljust(9, "0"))


class Runtime:
    def __init__(self):
        self.lock = threading.Lock()
        self.rows = []
        self.errors = []
        self.streams = []
        since = dt.datetime.now(dt.timezone.utc).isoformat()
        for machine in MACHINES:
            args = ["docker", "exec", f"{PREFIX}-{machine}", "docker", "events", "--since", since,
                    "--filter", "type=container", "--filter", "type=image",
                    "--format", "{{json .}}"]
            process = subprocess.Popen(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            thread = threading.Thread(target=self.read, args=(machine, process), daemon=True)
            self.streams.append((process, thread))
            thread.start()

    def read(self, machine, process):
        try:
            for line in process.stdout:
                event = json.loads(line)
                action = event["Action"]
                attrs = event["Actor"]["Attributes"]
                alloc = attrs.get("nca.alloc", "")
                pull = event["Type"] == "image" and action == "pull"
                if not pull and (not alloc or action not in ("start", "die", "destroy")):
                    continue
                row = {"action": action, "alloc": alloc, "machine": machine,
                       "container": event["Actor"]["ID"], "event_ns": event["timeNano"],
                       "image": attrs.get("image", attrs.get("name"))}
                if action == "die":
                    row["exit_code"] = int(attrs["exitCode"])
                if action == "start" and re.search(r"\.r-[a-zA-Z0-9-]+/", alloc):
                    started = docker(machine, "inspect", "-f", "{{.State.StartedAt}}", row["container"]).strip()
                    row["started_ns"] = docker_time_ns(started)
                with self.lock:
                    self.rows.append(row)
        except Exception as error:
            with self.lock:
                self.errors.append(f"{machine}: {error}")

    def select(self, predicate):
        with self.lock:
            check(not self.errors, "; ".join(self.errors))
            check(all(process.poll() is None for process, _ in self.streams), "Docker event stream ended early")
            return [row for row in self.rows if predicate(row)]

    def run(self, identifier):
        rows = self.select(lambda row: f".{identifier}/" in row["alloc"])
        starts = [row for row in rows if row["action"] == "start"]
        exits = [row for row in rows if row["action"] == "die"]
        check(len(starts) <= 1 and len(exits) <= 1, f"multiple runtime attempts for {identifier}")
        if not starts or not exits:
            return None
        check(starts[0]["container"] == exits[0]["container"] and exits[0]["exit_code"] == 0,
              f"run {identifier} did not exit zero in its first container")
        return starts[0], exits[0]

    def assert_no_pulls(self, begin, end, images):
        repositories = {image.split("@", 1)[0] for image in images}
        matching = self.select(lambda row: row["action"] == "pull" and begin <= row["event_ns"] <= end
                               and any((row["image"] or "").startswith(repo + sep)
                                       for repo in repositories for sep in (":", "@")))
        check(not matching, "workload image pull occurred in the cache-only window")

    def close(self):
        for process, _ in self.streams:
            if process.poll() is None:
                process.terminate()
        for process, thread in self.streams:
            thread.join(5)
            process.wait(timeout=5)
        for row in sorted(self.rows, key=lambda row: row["event_ns"]):
            emit("runtime", **row)
        check(not self.errors, "; ".join(self.errors))


class Events:
    def __init__(self, cluster):
        self.watch = cluster.watch(events=["pod.ready", "pod.failed", "pod.stopped"], cursor=0)
        self.items = queue.Queue()
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        try:
            for event in self.watch:
                self.items.put((time.time_ns(), event))
        except Exception as error:
            self.items.put(error)

    def next(self, timeout):
        item = self.items.get(timeout=timeout)
        if isinstance(item, Exception):
            raise item
        return item

    def close(self):
        self.watch.close()
        self.thread.join(5)


class Benchmark:
    def __init__(self, version, root):
        self.version = version
        self.legacy = version == "1.1"
        self.images = dict(row.split() for row in (root / "images.txt").read_text().splitlines())
        self.key = (root / "api_key").read_text().strip()
        self.auth = ApiKey.parse(self.key)
        self.clients = {machine: sdk.Cluster(f"https://{SUBNET}.{10 + int(machine[1])}:7400",
                                            api_key=self.key, timeout="10s")
                        for machine in ("m1", "m2", "m4")}
        context = self.clients["m1"].status()
        check(context.machine_count == 4 and len(context.voter_ids) == 3 and context.quorum_available,
              "cluster does not have four machines and three voters")
        self.leader = f"m{int(context.leader_id, 16)}"
        self.follower = next(machine for machine in self.clients if machine != self.leader)
        self.leader_id = context.leader_id
        self.cluster = self.clients[self.leader]
        self.runtime = Runtime()
        self.events = Events(self.cluster)
        self.failed = False

    def measure(self, series, sample, warmup, action):
        try:
            elapsed, fields = action()
            emit("sample", series=series, sample=sample, warmup=warmup, elapsed_ns=elapsed, **fields)
            return True
        except Exception as error:
            self.failed = True
            emit("sample", series=series, sample=sample, warmup=warmup,
                 error_type=type(error).__name__, error=self.auth.redact(str(error)))
            return False

    def stage(self, series, action):
        emit("stage_start", stage=series, utc_ns=time.time_ns(),
             host_loadavg=Path("/proc/loadavg").read_text().split()[:3])
        try:
            action()
        except Exception as error:
            self.failed = True
            emit("stage_error", stage=series, error_type=type(error).__name__, error=self.auth.redact(str(error)))
        emit("stage_end", stage=series, utc_ns=time.time_ns(),
             host_loadavg=Path("/proc/loadavg").read_text().split()[:3])

    def close(self):
        self.events.close()
        self.runtime.close()
        for client in self.clients.values():
            client.close()

    def app(self, name, image, *, command=HTTP, scale=1, health=None, env=None, routes=None,
            port=8080, connects_to=None):
        values = dict(image=image, port=port, command=command, env=env, health=health)
        if self.legacy:
            return sdk.App(name, pod_spec=sdk.PodSpec(**values, cpu=0.05, memory="32Mi"),
                           scale=scale, routes=routes)
        return sdk.App(name, **values, reserved_cpu=0.05, reserved_memory="32Mi",
                       scale=scale, routes=routes, connects_to=connects_to)

    def job(self, name, schedule=None):
        values = dict(image=self.images["busybox:stable"], command=RUN)
        if self.legacy:
            return sdk.Cron(name, pod_spec=sdk.PodSpec(**values, cpu=0.05, memory="32Mi"),
                            schedule=schedule, timeout="30s")
        return sdk.Job(name, **values, reserved_cpu=0.05, reserved_memory="32Mi", schedule=schedule,
                       timeout="30s", overlap="allow" if schedule else None)

    @property
    def admin(self):
        return "/v2" if self.legacy else "/v3"

    def check_roles(self):
        status = self.cluster.status()
        check(status.leader_id == self.leader_id and status.quorum_available
              and len(status.voter_ids) == 3 and status.machine_count == 4,
              "fixture leadership, quorum or membership changed")

    def provenance(self, binary):
        limits = {}
        for machine in MACHINES:
            quota = machine_exec(machine, "cat", "/sys/fs/cgroup/cpu.max")
            memory = int(machine_exec(machine, "cat", "/sys/fs/cgroup/memory.max"))
            check(quota == "400000 100000" and memory == 4 * 1024**3, f"unexpected limits on {machine}")
            limits[machine] = {"cpu_max": quota, "memory_bytes": memory,
                               "docker": docker(machine, "version", "--format", "{{.Server.Version}}").strip(),
                               "nca": machine_exec(machine, "nca", "--version"),
                               "nca_sha256": machine_exec(machine, "sha256sum", "/usr/local/bin/nca").split()[0]}
            check(limits[machine]["nca_sha256"] == digest(binary), f"unexpected binary on {machine}")
            self.cached(machine, *self.images.values())
        emit("fixture", version=self.version, binary_sha256=digest(binary), python=platform.python_version(),
             sdk=getattr(sdk, "__version__", "unknown"), kernel=platform.release(), arch=platform.machine(),
             clocksource=Path("/sys/devices/system/clocksource/clocksource0/current_clocksource").read_text().strip(),
             limits=limits, images=self.images, leader=self.leader, follower=self.follower,
             clock=time.get_clock_info("time").implementation)

    @staticmethod
    def cached(machine, *images):
        docker(machine, "image", "inspect", *images, "--format", "{{.Id}}")

    def admin_api(self, preflight):
        name = "bench-admin"
        image = self.images["busybox:stable"]
        declarations = [self.app(name, image, scale=0, env={"FIXTURE_MARK": marker})
                        for marker in ("initial", "a", "b")]
        revision = self.cluster.deploy(declarations[0]).revision
        if self.legacy:
            method, write_path = "PUT", f"{self.admin}/apps/{name}"
            bodies = [app.to_dict() for app in declarations[1:]]
        else:
            method, write_path = "POST", f"{self.admin}/deploy"
            bodies = [{"resources": [{"kind": "app", "spec": app.to_dict()}]} for app in declarations[1:]]
        bodies = [json.dumps(body, separators=(",", ":")).encode() for body in bodies]
        headers = {"Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                   "X-NCA-API-Version": self.admin[-1], "Accept": "application/json"}
        cases = (("status", "GET", self.admin + "/cluster/status"),
                 ("app", "GET", self.admin + f"/apps/{name}"), ("write", method, write_path))
        for role, machine in (("leader", self.leader), ("follower", self.follower)):
            host = f"{SUBNET}.{10 + int(machine[1])}"
            for item, verb, path in cases:
                with closing(http.client.HTTPSConnection(host, 7400, context=self.auth.tls_context(),
                                                         timeout=10)) as conn:
                    conn.connect()
                    origin = time.monotonic_ns()
                    for i in range(4 if preflight else 120):
                        scheduled = origin + i * 50_000_000
                        time.sleep(max(0, scheduled - time.monotonic_ns()) / 1e9)

                        def request():
                            nonlocal revision
                            writing = item == "write"
                            body = bodies[i % 2] if writing else None
                            fields = headers | ({"Idempotency-Key": str(uuid.uuid4())} if writing else {})
                            sent = time.monotonic_ns()
                            conn.request(verb, path, body=body, headers=fields)
                            result = conn.getresponse()
                            data = result.read()
                            elapsed = time.monotonic_ns() - sent
                            check(result.status == 200 or (writing and result.status == 201),
                                  f"unexpected HTTP {result.status}")
                            decoded = json.loads(data)
                            if writing:
                                observed = decoded["revision"]
                                check(observed == revision + 1, f"expected revision {revision + 1}, got {observed}")
                                revision = observed
                            if item == "app":
                                check(decoded["id"] == name, "wrong app declaration returned")
                            if item == "status":
                                check(decoded["leader_id"] == self.leader_id, "leadership moved")
                            return elapsed, {"status": result.status, "revision": decoded.get("revision"),
                                             "send_lateness_ns": sent - scheduled}

                        self.measure(f"admin_{item}_{role}", i + 1, i < 20, request)
                self.check_roles()

    def sdk_deploy(self, preflight):
        cluster = self.clients[self.follower]
        image = self.images["busybox:stable"]
        revision = cluster.status().revision

        def cases(marker, padding):
            return [self.app(f"bench-sdk-{i}", image, scale=0,
                             env={"PADDING": "x" * padding, **({"CHANGE": marker} if i == 0 else {})},
                             routes=[sdk.Route(f"bench-sdk-{i}.example.test", https=False)])
                    for i in range(10)]

        def size(apps):
            values = [app.to_dict() for app in apps]
            body = ({"apps": values} if self.legacy else
                    {"resources": [{"kind": "app", "spec": value} for value in values],
                     "refresh_images": False, "dry_run": False, "adopt": []})
            return len(json.dumps(body, separators=(",", ":"), allow_nan=False).encode())

        padding = (20 * 1024 - size(cases("a", 0))) // 10
        variants = [cases(marker, padding) for marker in ("a", "b")]
        wire_bytes = size(variants[0])
        check(20 * 1024 - 9 <= wire_bytes <= 20 * 1024, "SDK ten-app payload is outside the 20 KiB window")
        for i in range(4 if preflight else 40):
            def deploy():
                nonlocal revision
                begin = time.monotonic_ns()
                result = cluster.deploy(*variants[i % 2])
                elapsed = time.monotonic_ns() - begin
                check(result.revision == revision + 1, f"SDK deployment revision {result.revision} after {revision}")
                revision = result.revision
                return elapsed, {"revision": revision, "wire_bytes": wire_bytes, "target": self.follower}

            self.measure("sdk_deploy_10", i + 1, i < 20, deploy)
        self.check_roles()

    def app_containers(self, name):
        result = {}
        for machine in MACHINES:
            rows = docker(machine, "ps", "-a", "--no-trunc", "--filter", "label=nca.alloc",
                          "--format", '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}')
            for line in rows.splitlines():
                container, alloc, generation = line.split()
                if alloc.startswith(name + "/"):
                    result[container] = (machine, alloc, int(generation))
        return result

    def ready_pods(self, name, count):
        pods = self.cluster.apps.pods(name)
        if len(pods) == count and all(pod.ready for pod in pods):
            return pods
        return None

    def pod_start(self, preflight):
        image = self.images["busybox:stable"]
        for i in range(2 if preflight else 12):
            name = f"bench-start-{i}"
            try:
                for machine in MACHINES:
                    self.cached(machine, image)
                check(not self.app_containers(name), "startup app already has containers")
                pre = time.time_ns()
                result = self.cluster.deploy(self.app(name, image, scale=3))
                anchor = time.time_ns()
                arrivals = {}
                deadline = time.monotonic() + 90
                while len(arrivals) < 3:
                    received, event = self.events.next(max(0.001, deadline - time.monotonic()))
                    if event.app_id != name:
                        continue
                    check(event.type != "pod.failed", "cached startup pod reported failure")
                    if event.type != "pod.ready":
                        continue
                    pod = event.data["pod_id"]
                    if pod in arrivals:
                        continue
                    arrivals[pod] = event.machine_id
                    emit("sample", series="cached_start", sample=f"{i + 1}.{len(arrivals)}", warmup=i < 5,
                         elapsed_ns=received - anchor, deploy_answer_ns=anchor, ready_received_ns=received,
                         machine=event.machine_id, pod=pod, revision=result.revision)
                check(len(set(arrivals.values())) == 3, "cached startup did not spread across three machines")
                self.runtime.assert_no_pulls(pre, time.time_ns(), [image])
            except Exception as error:
                self.failed = True
                emit("sample", series="cached_start", sample=f"{i + 1}.error", warmup=i < 5,
                     error_type=type(error).__name__, error=self.auth.redact(str(error)))
            finally:
                self.cluster.apps.remove(name)
                wait(lambda: not self.app_containers(name), "deleted startup workload still has a Docker container")

    def rollout(self, preflight):
        name = "bench-rollout"
        images = [f"{SUBNET}.29:5000/live/nginx:{tag}" for tag in ("stable-alpine", "mainline-alpine")]
        pins = [self.images[f"nginx:{tag}"] for tag in ("stable-alpine", "mainline-alpine")]
        specs = [self.app(name, tag, command=NGINX, scale=6, port=80, health="/") for tag in images]
        self.cluster.deploy(specs[0])
        wait(lambda: self.ready_pods(name, 6), "six initial rollout pods not Ready")
        for i in range(1 if preflight else 5):
            def advance():
                for machine in MACHINES:
                    self.cached(machine, *images)
                previous = wait(lambda: self.ready_pods(name, 6), "six previous generation pods not Ready")
                generation = previous[0].generation
                check({pod.generation for pod in previous} == {generation}
                      and {pod.image for pod in previous} == {pins[i % 2]}, "previous pods have wrong generation or image")
                old = set(self.app_containers(name))
                check(len(old) == 6, "previous rollout generation does not have six Docker containers")
                deploy = self.cluster.deploy(specs[(i + 1) % 2])
                anchor = time.time_ns()
                arrivals = {}
                deadline = time.monotonic() + 130
                while len(arrivals) < 6:
                    received, event = self.events.next(max(0.001, deadline - time.monotonic()))
                    if event.app_id != name or event.data.get("generation") != generation + 1:
                        continue
                    check(event.type != "pod.failed", "new rollout generation reported a pod failure")
                    if event.type == "pod.ready":
                        arrivals.setdefault(event.data["pod_id"], received)

                def removed():
                    rows = self.runtime.select(lambda row: row["action"] == "destroy" and row["container"] in old)
                    return rows if len(rows) == 6 else None

                expired = wait(removed, "old Docker containers were not removed",
                               seconds=max(1, deadline - time.monotonic()))
                observed = max(max(arrivals.values()), max(row["event_ns"] for row in expired))
                pods = wait(lambda: self.ready_pods(name, 6), "six replacement pods did not remain Ready")
                check({pod.generation for pod in pods} == {generation + 1}
                      and {pod.image for pod in pods} == {pins[(i + 1) % 2]}, "wrong final rollout generation or image")
                check(not old.intersection(self.app_containers(name)), "old runtime container still exists")
                return observed - anchor, {"revision": deploy.revision, "old_generation": generation,
                                           "new_generation": generation + 1, "deploy_answer_ns": anchor,
                                           "ready_received_ns": sorted(arrivals.values()),
                                           "old_destroy_ns": sorted(row["event_ns"] for row in expired)}

            self.measure("rollout_6", i + 1, preflight, advance)
            self.check_roles()
        self.cluster.apps.remove(name)
        wait(lambda: not self.app_containers(name), "deleted rollout still has Docker containers")

    def dns(self):
        backend = "bench-dns"
        image = self.images["python:3.11"]
        for machine in MACHINES:
            self.cached(machine, image)
        self.cluster.deploy(self.app(backend, image, scale=3, command=DNS_HTTP))
        pods = wait(lambda: self.ready_pods(backend, 3), "DNS backend pods did not become Ready")
        expected = [address for pod in pods for address in pod.addresses
                    if ipaddress.ip_address(address).version == 4]
        check(len(set(expected)) == 3 and len({pod.machine_id for pod in pods}) == 3,
              "DNS backend must be three Ready IPv4 pods across three machines")
        machine = "m3"
        container, = [identifier for identifier, (owner, _, _) in self.app_containers(backend).items()
                      if owner == machine]
        configured, = json.loads(docker(machine, "inspect", "-f", "{{json .HostConfig.Dns}}", container))
        bridge, = json.loads(machine_exec(machine, "ip", "-j", "-4", "addr", "show", "dev", "nca0"))
        gateway, = [address["local"] for address in bridge["addr_info"]]
        check(gateway == configured, "runtime DNS configuration differs from the local nca0 gateway")
        emit("dns_fixture", querying_machine=machine, expected_addresses=expected, resolver=gateway)
        source = (HERE / "dns_probe.py").read_text()
        try:
            output = docker(machine, "exec", "-i", container, "python", "-", backend + ".internal",
                            gateway, *expected, data=source, timeout=90)
        except subprocess.CalledProcessError as error:
            for line in error.stdout.splitlines():
                emit("dns_precondition", **json.loads(line))
            raise RuntimeError(error.stderr.strip()) from error
        for line in output.splitlines():
            row = json.loads(line)
            if row.pop("precondition", False):
                emit("dns_precondition", **row)
                continue
            self.failed |= "error" in row
            emit("sample", series="dns_a", **row)
        self.cluster.apps.remove(backend)
        wait(lambda: not self.app_containers(backend), "deleted DNS fixture still has Docker containers")

    def deploy_jobs(self, jobs):
        if self.legacy:
            for job in jobs:
                self.cluster.crons.deploy(job)
        else:
            self.cluster.deploy(*jobs)

    def job_cache(self):
        image = self.images["busybox:stable"]
        for machine in MACHINES:
            self.cached(machine, image)
        return image

    def manual(self, preflight):
        image = self.job_cache()
        name = "bench-manual"
        self.deploy_jobs([self.job(name)])
        begin = time.time_ns()
        pending = []
        origin = time.monotonic()
        for i in range(3 if preflight else 30):
            time.sleep(max(0, origin + i - time.monotonic()))
            try:
                run = self.cluster.crons.runs.trigger(name) if self.legacy else self.cluster.jobs.run(name)
                pending.append((i, run.id, time.time_ns()))
            except Exception as error:
                self.failed = True
                emit("sample", series="manual_run_start", sample=i + 1, warmup=i < 10,
                     error_type=type(error).__name__, error=self.auth.redact(str(error)))
        check(len({run for _, run, _ in pending}) == len(pending), "manual trigger reused a run ID")
        for i, identifier, anchor in pending:
            def started():
                start, exit = wait(lambda: self.runtime.run(identifier), f"run {identifier} had no zero-exit start",
                                   seconds=30)
                return start["started_ns"] - anchor, {"run_id": identifier, "machine": start["machine"],
                                                       "trigger_answer_ns": anchor, "exit_ns": exit["event_ns"],
                                                       "started_ns": start["started_ns"]}

            self.measure("manual_run_start", i + 1, i < 10, started)
        self.runtime.assert_no_pulls(begin, time.time_ns(), [image])

    def scheduled(self, preflight):
        image = self.job_cache()
        names = [f"bench-minute-{i:02}" for i in range(20)]
        minute = 60_000
        now = time.time_ns() // 1_000_000
        if minute - now % minute < 10_000:
            time.sleep((minute - now % minute) / 1000 + 1)
        self.deploy_jobs([self.job(name, "* * * * *") for name in names])
        warm = (time.time_ns() // 1_000_000 // minute + 1) * minute
        target = warm if preflight else warm + minute
        emit("schedule_window", warm_ms=warm, measured_ms=target, schedules=len(names))
        time.sleep(max(0, warm / 1000 - time.time()))
        for tick in sorted({warm, target}):
            time.sleep(max(0, tick / 1000 - time.time()))
            for i, name in enumerate(names):
                def fired():
                    def lookup():
                        sql = ("SELECT r.id,c.state,c.attempt FROM run r JOIN cron_run c USING(id) "
                               f"WHERE r.scheduled_at = {tick} AND c.cron_id = '{name}'")
                        result = machine_exec(self.leader, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql)
                        rows = [row.split("|") for row in result.splitlines()]
                        check(len(rows) <= 1, f"duplicate runs for {name} at {tick}")
                        if not rows or rows[0][1] in ("running", "pending"):
                            return None
                        identifier, state, attempt = rows[0]
                        check(state == "succeeded" and attempt == "1", f"{name} terminal state {state}/{attempt}")
                        evidence = self.runtime.run(identifier)
                        return (identifier, evidence[0]) if evidence else None

                    identifier, start = wait(lookup, f"missing successful run for {name} at {tick}",
                                             seconds=max(1, tick / 1000 + 45 - time.time()))
                    elapsed = start["started_ns"] - tick * 1_000_000
                    check(elapsed >= 0, f"{name} started before its scheduled minute")
                    return elapsed, {"run_id": identifier, "job": name, "scheduled_ms": tick,
                                     "machine": start["machine"], "started_ns": start["started_ns"]}

                self.measure("schedule_fire_20", i + 1, tick == warm, fired)
        self.runtime.assert_no_pulls(warm * 1_000_000, time.time_ns(), [image])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("version", choices=("1.1", "1.2"))
    parser.add_argument("root", type=Path)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--stages", nargs="+", choices=("admin", "sdk", "startup", "rollout", "dns", "manual", "schedule"))
    parser.add_argument("--preflight", action="store_true", help="exercise drivers before collecting paired arms")
    opts = parser.parse_args()
    bench = Benchmark(opts.version, opts.root)
    try:
        bench.provenance(opts.binary)
        stages = {"admin": lambda: bench.admin_api(opts.preflight), "sdk": lambda: bench.sdk_deploy(opts.preflight),
                  "startup": lambda: bench.pod_start(opts.preflight),
                  "rollout": lambda: bench.rollout(opts.preflight), "dns": bench.dns,
                  "manual": lambda: bench.manual(opts.preflight), "schedule": lambda: bench.scheduled(opts.preflight)}
        for stage in opts.stages or stages:
            bench.stage(stage, stages[stage])
        bench.check_roles()
    finally:
        bench.close()
    emit("arm_end", failed=bench.failed)
    return int(bench.failed)


if __name__ == "__main__":
    raise SystemExit(main())
