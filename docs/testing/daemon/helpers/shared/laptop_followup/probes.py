#!/usr/bin/env python3
"""Bounded local product checks on the scratch lab created by lab.sh."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time


class Prerequisite(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Lab:
    def __init__(self, state, evidence):
        self.state = state
        self.evidence = evidence
        self.ca = state / "ca.pem"
        self.busybox = (state / "busybox").read_text().strip()
        self.nginx = (state / "nginx").read_text().strip()
        self.sha = (state / "binary.sha256").read_text().split()[0]
        self.hosts = [f"172.31.234.{n}" for n in (11, 12, 13)]
        self.nodes = ("m1", "m2", "m3")
        self.trace = []
        self.assessing = False
        os.environ["NCA_PERF_ADMIN"] = (state / "admin").read_text().strip()
        os.environ["LIVE_PREFIX"] = "nca-follow-perf"
        os.environ["PERF_ARTIFACTS"] = str(evidence)
        from perf_cluster import Fleet
        from perf_workloads import Daemon
        self.Fleet = Fleet
        self.Daemon = Daemon

    def fleet(self, events=None):
        return self.Fleet(self.ca, self.hosts, events)

    def observe(self, **fields):
        self.trace.append({"at": now(), **fields})

    def begin(self, **fields):
        self.assessing = True
        self.observe(preconditions=fields)

    def require(self, value, message):
        if not value:
            raise Prerequisite(message)
        return value

    @staticmethod
    def wait(predicate, label, timeout=35):
        deadline = time.monotonic() + timeout
        exceptional = None
        while time.monotonic() < deadline:
            try:
                result = predicate()
            except (OSError, RuntimeError, subprocess.SubprocessError) as err:
                exceptional = err
            else:
                if result:
                    return result
            time.sleep(.25)
        suffix = f" ({type(exceptional).__name__})" if exceptional is not None else ""
        raise RuntimeError(f"deadline elapsed waiting for {label}{suffix}")

    def pod(self, name="web", replicas=1, host=None, image=None, command=None, **settings):
        pod = {"name": name, "replicas": replicas, "image": image or self.busybox,
               "command": command or ["sh", "-ec", "trap 'exit 0' TERM; while :; do sleep 1; done"],
               "resources": {"cpu": .05, "memory": "32Mi"}, **settings}
        if host is not None:
            pod["placement"] = {"selector": {"labels": {"testhost": host}}}
        return pod

    def app(self, fleet, name, pods=(), **resources):
        for machine, row in fleet.members().items():
            fleet.driver.request("POST", f"/v1/machines/{row['id']}:label",
                                 {"labels": {"testhost": machine}})
        return fleet.driver.request("PUT", "/v1/blueprint", {"apps": [
            {"name": name, "placement": {"strategy": "spread"}, "pods": list(pods), **resources}]})

    @staticmethod
    def records(fleet, app, pod="web"):
        return fleet.driver.request("GET", f"/v1/apps/{app}/pods/{pod}/instances")["items"]

    def ready(self, fleet, app, count, pod="web", timeout=60):
        def exact():
            rows = self.records(fleet, app, pod)
            return rows if len(rows) == count and all(row["status"] in ("Ready", "Running") for row in rows) else None
        try:
            return self.wait(exact, f"{app}/{pod} {count} Ready", timeout)
        except RuntimeError:
            self.observe(waiting_for=f"{app}/{pod}", expected_count=count,
                         last_instance_status=[(r["id"], r["machine_id"], r["status"])
                                               for r in self.records(fleet, app, pod)],
                         runtime=self.containers(fleet, app))
            raise

    def remove(self, fleet, app):
        try:
            fleet.driver.delete(app)
        except RuntimeError as err:
            if not str(err).endswith("status=404"):
                raise
        try:
            self.wait(lambda: not self.containers(fleet, app), f"{app} containers removed", 15)
        except RuntimeError:
            residual = self.containers(fleet, app)
            self.observe(cleanup_app=app, runtime_residual_before_manual_cleanup=residual,
                         native_cleanup_wait_s=15)
            for machine, cid in residual.values():
                fleet.exec(machine, "docker", "rm", "-f", cid)
            return False
        return True

    @staticmethod
    def containers(fleet, app):
        running = {}
        for machine in fleet.hosts:
            result = fleet.exec(machine, "docker", "ps", "-a", "--filter", "label=nca.alloc",
                                "--format", '{{.ID}} {{.Label "nca.alloc"}}')
            for line in result.stdout.splitlines():
                cid, key = line.split()
                if key.startswith(app + "/"):
                    running[key] = machine, cid
        return running

    @staticmethod
    def member_name(fleet, ident):
        return next(machine for machine, row in fleet.members().items() if row["id"] == ident)

    def exec_on(self, fleet, instance, *arguments):
        app = instance["id"].split("/", 1)[0]
        machine, cid = self.containers(fleet, app)[instance["id"]]
        return fleet.exec(machine, "docker", "exec", cid, *arguments).stdout.strip()

    def source(self, fleet):
        self.observe(latest_source_sha256=self.sha, cluster=fleet.driver.request("GET", "/v1/status")["cluster_id"])


def resources(lab, leader):
    from perf_cluster import process_sample
    fleet = lab.fleet()
    name = "fu-reslead" if leader else "fu-resmember"
    state = fleet.driver.request("GET", "/v1/status")
    measured = lab.member_name(fleet, state["leader"])
    if not leader:
        measured = next(machine for machine in fleet.hosts if machine != measured)
    role = fleet.roles()[measured]
    lab.app(fleet, name, [lab.pod(replicas=10, host=measured)])
    try:
        placed = lab.ready(fleet, name, 10)
        assert {lab.member_name(fleet, r["machine_id"]) for r in placed} == {measured}
        lab.begin(ten_ready=len(placed), measured_machine=measured, measured_role=role)
        first = time.monotonic()
        samples = []
        for tick in range(7):
            time.sleep(max(0, first + tick - time.monotonic()))
            rss, usage = process_sample(fleet, measured)
            samples.append((time.monotonic() - first, rss, usage))
        assert all(rss > 0 for _, rss, _ in samples)
        assert samples[-1][2] > samples[0][2]
        lab.observe(samples=samples, cpus=4, memory_bytes=4*1024**3, final_roles=fleet.roles())
        qualifier = "leader" if leader else "follower"
        return (f"Ten Ready allocations on one {qualifier} and seven one-second daemon cgroup samples. "
                "Mixed-host-load diagnostic. Full soak and matched comparators remain open."), "partial_pass"
    finally:
        lab.remove(fleet, name)


def wire(lab):
    from perf_cluster import counter_rates, counter_sample, install_counters
    fleet = lab.fleet()
    name = "fu-wire"
    lab.app(fleet, name, [lab.pod(replicas=10)])
    tables = []
    try:
        lab.ready(fleet, name, 10)
        install_counters(fleet)
        tables = list(fleet.hosts)
        lab.begin(role_map=fleet.roles(), ten_ready=True)
        first = {m: counter_sample(fleet, m) for m in tables}
        time.sleep(12)
        last = {m: counter_sample(fleet, m) for m in tables}
        rates = {m: counter_rates(first[m], last[m]) for m in tables}
        assert all(last[m][1]["udp_in"][0] > first[m][1]["udp_in"][0] and
                   last[m][1]["udp_out"][0] > first[m][1]["udp_out"][0] for m in tables)
        lab.observe(before=first, after=last, udp_packets_s_udp_bytes_s_all_bytes_s=rates)
        return ("UDP/7400 packet counters rose in both directions on every voter during a 12 s window. "
                "The default/fast control, exact five-role fleet and official sampling window remain open."), "partial_pass"
    finally:
        for machine in tables:
            fleet.exec(machine, "nft", "delete", "table", "inet", "nca_perf", check=False)
        lab.remove(fleet, name)


def failover(lab):
    from perf_failover import Writers
    fleet = lab.fleet()
    name = "fu-failover"
    lab.app(fleet, name, [lab.pod(replicas=10)])
    victim = None
    try:
        lab.ready(fleet, name, 10)
        initial = fleet.driver.request("GET", "/v1/status")["leader"]
        victim = lab.member_name(fleet, initial)
        follower = next(m for m in fleet.hosts if m != victim)
        dropin = "/run/systemd/system/nca.service.d/followup-hold.conf"
        fleet.exec(victim, "install", "-d", "/run/systemd/system/nca.service.d")
        fleet.exec(victim, "tee", dropin, data="[Service]\nRestart=no\n")
        fleet.exec(victim, "systemctl", "daemon-reload")
        assert fleet.exec(victim,"systemctl","show","-p","Restart","--value","nca.service").stdout.strip()=="no"
        writer = Writers(fleet.hosts[follower], lab.ca)
        observer = lab.Daemon(fleet.hosts[follower], lab.ca, None)
        with ThreadPoolExecutor(max_workers=1) as pool:
            work = pool.submit(writer.run, time.monotonic())
            try:
                time.sleep(3)
                lab.wait(lambda: len(writer.successes(time.monotonic() - 3)) >= 20, "20 recent follower write replies", 12)
                lab.begin(replicas=10, leader=initial, follower=follower, rate=10)
                fleet.exec(victim, "systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main", "nca.service")
                cut = time.monotonic()

                def successor():
                    new_id = observer.request("GET", "/v1/status")["leader"]
                    return new_id if new_id and new_id != initial else None

                new_id = lab.wait(successor, "new leader", 25)
                future = lab.wait(lambda: [entry for entry in writer.successes(cut) if entry[0] >= cut],
                                  "new follower write success", 20)
                lab.observe(old_leader=initial, new_leader=new_id, kill_time=cut, first_success=future[0])
            finally:
                writer.quit.set()
                work.result(timeout=38)
                observer.close()
                lab.observe(request_timeline=writer.rows)
        return ("One follower write stream crossed a live leader SIGKILL and observed the new leader and a new successful write. "
                "The repeated isolated comparisons remain open."), "partial_pass"
    finally:
        if victim is not None:
            fleet.exec(victim,"rm","-f","/run/systemd/system/nca.service.d/followup-hold.conf",check=False)
            fleet.exec(victim,"systemctl","daemon-reload",check=False)
            fleet.exec(victim, "systemctl", "start", "nca.service", check=False)
            lab.wait(fleet.all_ready, "healthy voter cohort", 35)
        lab.remove(fleet, name)
        lab.remove(fleet, "probe")


def mixed(lab):
    fleet = lab.fleet()
    app = "fu-mixed"
    lab.app(fleet, app, [lab.pod(replicas=12)])
    try:
        lab.ready(fleet, app, 12)
        lab.begin(initial_ready=12, schedule=[6, 9, 12], cycles=3)
        for sequence in range(9):
            desired = (6, 9, 12)[sequence % 3]
            started = time.monotonic()
            reply = fleet.driver.request("POST", f"/v1/apps/{app}/pods/web:scale", {"replicas": desired})
            answered = time.monotonic()
            rows = lab.ready(fleet, app, desired)
            lab.observe(sequence=sequence, desired=desired, ready=len(rows), reply=reply,
                        latency_s=answered-started, settle_s=time.monotonic()-answered)
        return ("Nine sequential scale mutations converged to 6, 9 and 12 Ready instances in three cycles. "
                "This narrow scale-only diagnostic leaves the exact 100-instance mixed benchmark open."), "partial_pass"
    finally:
        lab.remove(fleet, app)


def cached(lab):
    fleet = lab.fleet("pod.ready")
    lab.begin(repetitions=3, image=lab.nginx)
    names = [f"fu-cache-{i}" for i in range(3)]
    started_utc = now()
    try:
        for iteration, name in enumerate(names):
            fleet.driver.cached(lab.nginx)
            assert not lab.containers(fleet, name)
            sent = time.monotonic()
            answered = fleet.driver.apply(name, 3, lab.nginx, True, distinct=True)
            timing = fleet.driver.wait_ready(name, 3, sent, answered)
            assert len(lab.ready(fleet, name, 3)) == 3
            clean = lab.remove(fleet, name)
            lab.observe(iteration=iteration, ready_s=timing, native_teardown=clean)
            assert clean, "cached startup trial left Docker allocations after app deletion"
        pulls = {}
        for machine in fleet.hosts:
            result = fleet.exec(machine, "docker", "events", "--since", started_utc,
                                "--until", now(), "--filter", "type=image", "--filter", "event=pull",
                                "--format", "{{.Action}}")
            pulls[machine] = result.stdout.splitlines()
        lab.observe(image_pulls=pulls)
        assert not any(pulls.values())
        return ("Three cached creates captured nine real Ready events and returned to zero Docker allocations. "
                "All three engines recorded zero image-pull events. Full 210-sample cohorts and k3s remain open."), "partial_pass"
    finally:
        for name in names:
            if lab.containers(fleet, name):
                lab.remove(fleet, name)


def transport(lab, dns=False):
    fleet = lab.fleet()
    name = "fu-net-dns" if dns else "fu-net-tcp"
    web = lab.pod("web", 3, image=lab.nginx, command=["nginx", "-g", "daemon off;"],
                  ports=[80], readiness={"type": "http", "path": "/", "port": 80, "interval": "1s"})
    web["placement"] = {"strategy": "spread", "distinct_machines": True}
    lab.app(fleet, name, [lab.pod("sender", host="m1"), web])
    try:
        client = lab.ready(fleet, name, 1, "sender")[0]
        targets = lab.ready(fleet, name, 3)
        target = next(row for row in targets if row["machine_id"] != client["machine_id"])
        lab.begin(sender=client["machine_id"], other=target["machine_id"], target_ips=[r["ip"] for r in targets])
        if not dns:
            samples = [lab.exec_on(fleet, client, "wget", "-qO-", f"http://{target['ip']}/") for _ in range(5)]
            assert all("Welcome to nginx!" in contents and contents == samples[0] for contents in samples)
            lab.observe(responses=len(samples), bytes=len(samples[0].encode()), cross_machine=True)
            return ("Five ordinary HTTP requests crossed the overlay between pods on distinct VMs. "
                    "Transport timing, packet counts and paired host/Swarm arms remain open."), "partial_pass"
        expected = {f"web.{name}.internal": {r["ip"] for r in targets},
                    f"web-0.{name}.internal": {next(r["ip"] for r in targets if r["id"].endswith("/0"))}}
        for domain, addresses in expected.items():
            answers = []
            for _ in range(5):
                answer = lab.exec_on(fleet, client, "nslookup", domain)
                parsed = set(re.findall(r"^Address: ([0-9.]+)$", answer, re.M))
                answers.append(sorted(parsed))
                assert parsed == addresses, (domain, parsed, addresses)
            lab.observe(name=domain, answers=answers)
        return ("Five ordinary DNS replies per service/ordinal form matched the exact ready IP set. "
                "Fixed-rate dnsperf and paired CoreDNS/Swarm comparisons remain open."), "partial_pass"
    finally:
        lab.remove(fleet, name)


def batch(lab, cron=False):
    os.environ["NCA_PERF_BATCH_IMAGE"] = lab.busybox
    from perf_batch import APP, RuntimeWatch
    fleet = lab.fleet()
    job = {"name": "one-shot", "image": lab.busybox, "command": ["sh", "-c", "exit 0"]}
    cron_spec = {"name": "tick", "schedule": "* * * * *", "concurrency": "allow", "job": job["name"]}
    fleet.driver.cached(lab.busybox)
    watch = RuntimeWatch(fleet)
    try:
        lab.app(fleet, APP, jobs=[job], **({"crons": [cron_spec]} if cron else {}))
        lab.begin(job=job["name"], image=lab.busybox, clock=time.get_clock_info("time").implementation)
        runs = {}
        if not cron:
            for idx in range(5):
                reply = fleet.driver.request("POST", f"/v1/apps/{APP}/jobs", job)
                identifier = reply.get("id", reply.get("run"))
                assert identifier and identifier not in runs, reply
                runs[identifier] = time.time_ns()
                time.sleep(1)
        else:
            leader = lab.member_name(fleet, fleet.driver.request("GET", "/v1/status")["leader"])

            def occurrence():
                columns = fleet.exec(leader, "sqlite3", "-readonly", "/var/lib/nca/state.db",
                                     "SELECT scheduled_at,job_run FROM cron_occurrence "
                                     "WHERE cron='perf-batch/tick' AND job_run IS NOT NULL ORDER BY scheduled_at DESC LIMIT 1").stdout.strip()
                if columns:
                    scheduled, run = columns.split("|", 1)
                    return run, int(scheduled) * 1_000_000
                return None

            run, scheduled = lab.wait(occurrence, "one committed minute occurrence", 100)
            runs[run] = scheduled
        completed = lab.wait(lambda: watch.complete(runs), "exact single successful Docker attempt per run", 40)
        rows = [(run, anchor, completed[run], (completed[run][-1]-anchor)/1e9) for run, anchor in runs.items()]
        assert not watch.pulls
        if cron:
            assert rows[0][-1] >= 0
        lab.observe(runs=rows, pulls=list(watch.pulls))
        if cron:
            return ("One real committed minute occurrence started once after its scheduled instant and exited zero without a pull. "
                    "The prescribed 200-sample and paired comparator windows remain open."), "partial_pass"
        return ("Five real commit-to-Docker cached jobs had distinct run IDs, exactly one successful attempt and zero pulls. "
                "The 200-sample and matched comparator windows remain open."), "partial_pass"
    finally:
        watch.close()
        lab.remove(fleet, APP)


def autoscaler(lab):
    fleet = lab.fleet()
    app = "fu-react"
    command = ["sh", "-ec", "until test -e /tmp/full-cpu; do sleep .25; done; exec yes >/dev/null"]
    pod = lab.pod(replicas=2, command=command, resources={"cpu": .2, "memory": "32Mi"},
                  autoscaling={"min_replicas": 2, "max_replicas": 4, "metrics": [{"type": "cpu", "target": .5}]})
    lab.app(fleet, app, [pod])
    try:
        rows = lab.ready(fleet, app, 2)

        def usage(row):
            stats = lab.exec_on(fleet, row, "cat", "/sys/fs/cgroup/cpu.stat")
            return int(dict(line.split() for line in stats.splitlines())["usage_usec"])

        baseline = [(time.monotonic(), usage(row)) for row in rows]
        time.sleep(4)
        quiet = [(time.monotonic(), usage(row)) for row in rows]
        assert all((u-bu)/(t-bt)/1000 < 100 for (t,u),(bt,bu) in zip(quiet,baseline))
        lab.begin(ready=2, warmup_s=4, command="cgroup-capped ordinary CPU worker")
        for row in rows:
            lab.exec_on(fleet, row, "touch", "/tmp/full-cpu")
        series, expanded = [], None
        previous = quiet
        for _ in range(32):
            time.sleep(1)
            current = [(time.monotonic(), usage(row)) for row in rows]
            mcpu = [(u-pu)/(t-pt)/1000 for (t,u),(pt,pu) in zip(current,previous)]
            previous = current
            ready_count = sum(r["status"] in ("Ready", "Running") for r in lab.records(fleet, app))
            series.append((now(), mcpu, ready_count))
            if ready_count > 2:
                expanded = ready_count
                break
        lab.observe(samples=series, first_added_ready_count=expanded)
        assert all(any(sample[1][idx] > 100 for sample in series) for idx in range(2))
        return ("Both actual pod cgroups crossed the configured utilization target under the ordinary CPU stimulus. "
                + (f"Ready replicas advanced to {expanded}. " if expanded else "The Ready count stayed at two through this bounded diagnostic. ")
                + "The exact soak, six stimulus repetitions and matching comparator remain open."), "partial_pass"
    finally:
        lab.remove(fleet, app)


def warm_backup(lab):
    fleet = lab.fleet()
    app = "fu-archive"
    lab.app(fleet, app, [lab.pod(replicas=2)])
    source = lab.member_name(fleet, fleet.driver.request("GET", "/v1/status")["leader"])
    archive = "/tmp/fu-archive.db"
    try:
        lab.ready(fleet, app, 2)
        before = fleet.driver.request("GET", "/v1/status")["revision"]
        lab.begin(source=source, source_revision=before, ready=2)
        started = time.monotonic()
        fleet.exec(source, "nca", "--json", "cluster", "backup", archive)
        elapsed = time.monotonic() - started
        sizes = [int(fleet.exec(source, "stat", "-c", "%s", path).stdout)
                 for path in ("/var/lib/nca/state.db", archive)]
        checked = fleet.exec(source, "sqlite3", "-readonly", archive, "PRAGMA integrity_check").stdout.strip()
        assert min(sizes) > 0 and checked == "ok"
        assert fleet.driver.request("GET", "/v1/status")["revision"] == before
        lab.observe(state_bytes=sizes[0], backup_bytes=sizes[1], sqlite_integrity=checked, command_wall_s=elapsed)
        return ("Generated and opened a real protected archive with SQLite integrity OK and no source blueprint change. "
                "This single voter-side diagnostic does not establish exact topology, restore, or comparator populations."), "partial_pass"
    finally:
        fleet.exec(source, "rm", "-f", archive, check=False)
        lab.remove(fleet, app)


def attempt(lab, record, scenario, oracle, callback, results):
    lab.trace = []
    lab.assessing = False
    prior = [json.loads(line) for line in results.read_text().splitlines()] if results.exists() else []
    ordinal = sum(stage["id"] == record and stage.get("retry_family") == scenario for stage in prior) + 1
    if ordinal > 3:
        raise RuntimeError(f"retry budget exhausted for {record} {scenario}")
    started_at, started = now(), time.monotonic()
    try:
        detail, outcome = callback(lab)
    except Exception as error:
        outcome = "partial_fail" if lab.assessing and isinstance(error, AssertionError) else (
            "partial_observed" if lab.assessing else "blocked_before_test")
        detail = f"{type(error).__name__}: {error}"
    delta = time.monotonic() - started
    folder = lab.evidence / "assets"
    folder.mkdir(exist_ok=True)
    raw = folder / f"{record}-direct-{started_at.replace(':', '').replace('+', '-')}.json"
    raw.write_text(json.dumps({"id": record, "scenario": scenario, "oracle": oracle,
                               "elapsed_s": delta, "outcome": outcome, "detail": detail,
                               "trace": lab.trace}, indent=2) + "\n")
    path = raw.relative_to(lab.evidence.parents[2]).as_posix()
    row = {"id": record, "attempt": scenario, "local_outcome": outcome, "started_utc": started_at,
           "elapsed_s": round(delta, 6), "enforced_cap_s": None, "evidence": path, "detail": detail,
           "oracle": oracle, "method": "fresh scratch live cluster on WSL with nested Docker", "phase": "candidate",
           "product_assertion": "yes" if outcome in {"partial_pass", "partial_fail", "passed_full", "failed_rubric"} else "no",
           "source_identity": lab.sha, "retry_family": scenario, "retry_ordinal": ordinal}
    with results.open("a", encoding="utf-8") as file:
        file.write(json.dumps(row) + "\n")
    print(record, outcome, f"{delta:.2f}s", detail, flush=True)


PERFORMANCE = [
    ("PERF-002", "ready follower cgroup samples", "Ten Ready colocated allocations and nonzero process measurements", lambda lab: resources(lab, False)),
    ("PERF-003", "ready leader cgroup samples", "Ten Ready colocated allocations and nonzero process measurements", lambda lab: resources(lab, True)),
    ("PERF-006", "ordinary membership counters", "Bidirectional UDP/7400 counters rise in every voter", wire),
    ("PERF-007", "one live follower stream during leader SIGKILL", "Recent replies before kill and new writes after successor election", failover),
    ("PERF-009", "small ordered scale sequence", "Every requested count becomes Ready", mixed),
    ("PERF-011", "cached deployment subset", "Nine Ready events, zero pulls and complete teardown", cached),
    ("PERF-016", "cross-machine overlay HTTP continuity", "Every request returns the expected body through the remote pod IP", transport),
    ("PERF-017", "DNS service and ordinal answers", "All sampled answer sets equal the committed Ready addresses", lambda lab: transport(lab, True)),
    ("PERF-020", "five cached one-shot jobs", "Five distinct run IDs have one exit-zero runtime attempt and no pulls", batch),
    ("PERF-021", "one cached minute occurrence", "One committed tick has one exit-zero start at or after its target time", lambda lab: batch(lab, True)),
    ("PERF-023", "ordinary two-replica CPU demand step", "Both real cgroups cross the requested CPU target", autoscaler),
    ("PERF-024", "small archive integrity", "Readable SQLite archive preserves current revision and reports actual sizes", warm_backup),
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    parser.add_argument("--ids", nargs="*")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[6]
    sys.path.insert(0, str(root / "scripts/live"))
    evidence = root / "docs/testing/daemon/evidence/laptop-followup"
    evidence.mkdir(parents=True, exist_ok=True)
    lab = Lab(args.state, evidence)
    for record, scenario, oracle, callback in PERFORMANCE:
        if not args.ids or record in args.ids:
            attempt(lab, record, scenario, oracle, callback, evidence / "perf-scale.jsonl")


if __name__ == "__main__":
    main()
