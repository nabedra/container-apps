"""Quiet hosted measurements of membership, reachability and daemon resources."""

import csv
import http.client
import json
import os
import queue
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from bench import pct
from perf_workloads import Daemon, ready, wait_for


FIXTURE = Path(os.environ["PERF_ARTIFACTS"])
COUNTERS = ("udp_in", "udp_out", "tcp_in", "tcp_out")


def docker(*args, data=None, check=True, timeout=120):
    return subprocess.run(
        ["docker", *args], input=data, capture_output=True, text=True, timeout=timeout, check=check,
    )


class Fleet:
    def __init__(self, ca_file, machines, events=None):
        self.ca_file = ca_file
        self.hosts = dict(zip((f"m{i}" for i in range(1, len(machines) + 1)), machines))
        self.driver = Daemon(machines[0], ca_file, events)

    @staticmethod
    def container(machine):
        return f"{os.environ['LIVE_PREFIX']}-{machine}"

    def exec(self, machine, *args, data=None, check=True):
        return docker("exec", "-i", self.container(machine), *args, data=data, check=check)

    def members(self, driver=None):
        return {r["info"]["hostname"]: r for r in (driver or self.driver).request(
            "GET", "/v1/machines",
        )["items"] if r["joined"]}

    def all_ready(self, host=None):
        conn = Daemon(self.hosts[host], self.ca_file, None) if host else self.driver
        try:
            members = self.members(conn)
            return members.keys() == self.hosts.keys() and all(
                row["reachable"] and row["state"].lower() == "active"
                for row in members.values()
            )
        except (OSError, RuntimeError, http.client.HTTPException):
            conn.conn.close()
            return False
        finally:
            if host:
                conn.close()

    def start_pods(self, count, on=None):
        pod = {"name": "web", "image": os.environ.get("NCA_PERF_RESOURCE_IMAGE", "busybox:stable"), "replicas": count,
               "command": ["sh", "-c", "trap 'exit 0' TERM; while :; do sleep 1; done"],
               "resources": {"cpu": .05, "memory": "32Mi"}}
        app = {"name": "perf", "pods": [pod], "placement": {"strategy": "spread"}}
        if on:
            member = self.members()[on]["id"]
            self.driver.request("POST", f"/v1/machines/{member}:label", {"labels": {"probe": "yes"}})
            app["placement"]["selector"] = {"labels": {"probe": "yes"}}
        self.driver.request("PUT", "/v1/blueprint", {"apps": [app]})
        return wait_for(lambda: ready(self.driver, "perf", count), f"{count} Ready fixture pods")

    def runtime(self, machine):
        result = self.exec(machine, "docker", "ps", "--filter", "label=nca.alloc",
                           "--format", '{{.ID}} {{.Label "nca.alloc"}}')
        return {instance: identifier for identifier, instance in (
            line.split() for line in result.stdout.splitlines()) if instance.startswith("perf/web/")}

    def roles(self):
        """Local status reports group participation for both voters and standbys."""
        members = self.members()
        roles = {}
        for machine, row in members.items():
            local = json.loads(self.exec(machine, "curl", "--fail", "--silent", "--unix-socket",
                               "/run/nca/nca.sock", "http://localhost/v1/local/status").stdout)
            assert local["initialised"] and local["machine"] == row["id"]
            roles[machine] = "voter" if row["voter"] else "standby" if local["voter"] else "plain"
        return roles

    def killed(self, machine):
        docker("kill", "-s", "KILL", self.container(machine))
        return time.monotonic()

    def restart(self, machine):
        docker("start", self.container(machine))
        wait_for(lambda: self.all_ready(), f"{machine} rejoined", timeout=135)


def summarize(record, samples, **fields):
    print(record, f"n={len(samples)} min_s={min(samples):.6f} "
          f"median_s={pct(samples, .50):.6f} max_s={max(samples):.6f}",
          " ".join(f"{key}={value}" for key, value in fields.items()), flush=True)


def boundary_event(driver, kinds, after, identities, timeout):
    found = {}
    deadline = after + timeout
    while time.monotonic() < deadline and found.keys() != kinds:
        try:
            item = driver.events.get(timeout=.25)
        except queue.Empty:
            continue
        if isinstance(item, Exception):
            raise item
        arrival, event = item
        kind = event["type"]
        details = event.get("data") or {}
        identity = details.get("machine") if kind.startswith("machine.") else details.get("instance")
        if arrival >= after and kind in kinds and identity in identities:
            found.setdefault(kind, arrival - after)
    return found


def measure_suspicion(fleet):
    roles = fleet.roles()
    target = "m5" if len(fleet.hosts) == 5 else next(
        machine for machine, role in roles.items() if role == "plain")
    machine_id = fleet.members()[target]["id"]
    role = roles[target]
    samples, losses = [], []
    with (FIXTURE / "perf005.csv").open("w") as file:
        writer = csv.writer(file)
        writer.writerow(("run", "target_role", "suspected_delivery_s", "lost_delivery_s"))
        for repetition in range(8):
            assert all(fleet.all_ready(host) for host in fleet.hosts)
            killed = fleet.killed(target)
            observations = boundary_event(fleet.driver, {"machine.suspected", "machine.lost"},
                                          killed, {machine_id}, 90)
            suspected = observations.get("machine.suspected")
            lost = observations.get("machine.lost")
            if repetition:
                samples.append(suspected)
                losses.append(lost)
                writer.writerow((repetition, role, suspected, lost))
                file.flush()
            print(f"PERF-005 diagnostic nodes={len(fleet.hosts)} run={repetition} target={target} "
                  f"role={role} suspected_s={suspected} lost_s={lost}", flush=True)
            fleet.restart(target)
    print(f"PERF-005 diagnostic missing_suspected={samples.count(None)} missing_lost={losses.count(None)}")
    if samples.count(None) == 0:
        summarize("PERF-005", samples, diagnostic=True,
                  absolute_pass=pct(samples, .50) <= 3 and max(samples) <= 5)


def measure_reschedule(fleet):
    count = len(fleet.hosts) * 4
    fleet.start_pods(count)
    roles = fleet.roles()
    target = "m4" if len(fleet.hosts) == 4 else next(
        machine for machine, role in roles.items() if role == "plain")
    machine_id = fleet.members()[target]["id"]
    samples = []
    with (FIXTURE / "perf015.csv").open("w") as file:
        writer = csv.writer(file)
        writer.writerow(("run", "target", "role", "lost_ready", "unaffected", "seconds"))
        for repetition in range(6):
            current = ready(fleet.driver, "perf", count)
            assert current
            old = fleet.runtime(target)
            assert len(old) >= 2
            unaffected = {m: fleet.runtime(m) for m in fleet.hosts if m != target}
            lost = {r["id"] for r in current if r["machine_id"] == machine_id}
            assert lost == old.keys()
            killed = fleet.killed(target)
            replacements = {}
            deadline = killed + 110
            while replacements.keys() != lost and time.monotonic() < deadline:
                try:
                    item = fleet.driver.events.get(timeout=.25)
                except queue.Empty:
                    continue
                if isinstance(item, Exception):
                    raise item
                at, event = item
                data = event.get("data") or {}
                if at >= killed and data.get("instance") in lost and data.get("machine") != machine_id:
                    replacements.setdefault(data["instance"], at - killed)
            assert replacements.keys() == lost, f"Ready replacement set={sorted(replacements)}"
            elapsed = max(replacements.values())
            final = wait_for(lambda: ready(fleet.driver, "perf", count), "all replacement allocations")
            assert all(r["machine_id"] != machine_id for r in final)
            for m, original in unaffected.items():
                remaining = fleet.runtime(m)
                assert all(remaining.get(key) == value for key, value in original.items())
            if repetition:
                samples.append(elapsed)
                writer.writerow((repetition, target, roles[target], len(lost),
                                 sum(map(len, unaffected.values())), elapsed))
                file.flush()
            print(f"PERF-015 nodes={len(fleet.hosts)} target={target} role={roles[target]} "
                  f"run={repetition} replacements={len(lost)} elapsed_s={elapsed:.6f}", flush=True)
            fleet.restart(target)
            wait_for(lambda: set(old.values()).isdisjoint(fleet.runtime(target).values()),
                     "old target containers removed")
            # Recreate the workload so the next run starts with a fresh spread.
            if repetition < 5:
                fleet.driver.delete("perf")
                wait_for(lambda: all(not fleet.runtime(m) for m in fleet.hosts), "old fixture gone")
                fleet.start_pods(count)
    summarize("PERF-015", samples, diagnostic=True,
              absolute_pass=pct(samples, .50) <= 72 and max(samples) <= 95)


def install_counters(fleet):
    lines = ["table inet nca_perf {"]
    lines.extend(f" counter {name} {{}}" for name in COUNTERS)
    for direction, hook in (("in", "input"), ("out", "output")):
        lines += [f" chain traffic_{direction} {{",
                  f"  type filter hook {hook} priority -300; policy accept;"]
        for proto in ("udp", "tcp"):
            for field in ("sport", "dport"):
                lines.append(f"  {proto} {field} 7400 counter name {proto}_{direction} return")
        lines.append(" }")
    lines.append("}")
    for machine in fleet.hosts:
        fleet.exec(machine, "nft", "delete", "table", "inet", "nca_perf", check=False)
        fleet.exec(machine, "nft", "-f", "-", data="\n".join(lines))


def counter_sample(fleet, machine):
    before = time.monotonic()
    raw = fleet.exec(machine, "nft", "-j", "list", "table", "inet", "nca_perf")
    after = time.monotonic()
    counters = {c["name"]: (c["packets"], c["bytes"]) for item in json.loads(raw.stdout)["nftables"]
                if (c := item.get("counter")) is not None}
    assert counters.keys() == set(COUNTERS)
    return (before + after) / 2, counters


def counter_rates(first, last):
    start, prev = first
    end, new = last
    elapsed = end - start
    udp_packets = new["udp_out"][0] - prev["udp_out"][0]
    udp_bytes = new["udp_out"][1] - prev["udp_out"][1]
    total_bytes = sum(new[c][1] - prev[c][1] for c in COUNTERS)
    return udp_packets / elapsed, udp_bytes / elapsed, total_bytes / elapsed


def measure_wire(fleet, fast):
    fleet.start_pods(10)
    if fast:
        for machine in fleet.hosts:
            config = fleet.exec(machine, "cat", "/etc/nca/config.json", check=False)
            values = json.loads(config.stdout) if config.returncode == 0 else {}
            values["swim_period"] = {"secs": 0, "nanos": 250_000_000}
            fleet.exec(machine, "sh", "-c", "umask 077; cat >/etc/nca/config.json",
                       data=json.dumps(values))
        for machine in fleet.hosts:
            fleet.exec(machine, "systemctl", "restart", "nca.service")
        # The previous TLS connection may still be open to the daemon that restarted.
        fleet.driver.conn.close()
        wait_for(fleet.all_ready, "all members Ready after period change")
    install_counters(fleet)
    time.sleep(120)
    assert fleet.all_ready()
    period = 250 if fast else 1000
    role = fleet.roles()
    ticks = {m: [] for m in fleet.hosts}
    with (FIXTURE / f"perf006-{period}.csv").open("w") as file, ThreadPoolExecutor() as pool:
        writer = csv.writer(file)
        writer.writerow(("tick", "machine", "role", "seconds", *(f"{c}_{metric}"
                        for c in COUNTERS for metric in ("packets", "bytes"))))
        start = time.monotonic()
        for index in range(301):  # Initial counters and 300 one-second samples.
            time.sleep(max(0, start + index - time.monotonic()))
            snapshots = pool.map(lambda m: counter_sample(fleet, m), fleet.hosts)
            for machine, sample in zip(fleet.hosts, snapshots):
                ticks[machine].append(sample)
                timestamp, counters = sample
                writer.writerow((index, machine, role[machine], timestamp - start,
                                 *(v for c in COUNTERS for v in counters[c])))
    passed, exceeds = True, False
    bounds = (14, 8 * 1024, 32 * 1024)
    for machine, series in ticks.items():
        assert all(series[-1][1][c][0] > series[0][1][c][0] for c in ("udp_in", "udp_out"))
        span = counter_rates(series[0], series[-1])
        windows = [counter_rates(series[i], series[i + 10]) for i in range(291)]
        largest = tuple(max(x[k] for x in windows) for k in range(3))
        accepted = all(a <= b and c <= 2 * b for a, b, c in zip(span, bounds, largest))
        passed &= accepted
        exceeds |= span[0] > bounds[0]
        print(f"PERF-006 nodes={len(fleet.hosts)} machine={machine} role={role[machine]} "
              f"period_ms={period} rate_udp_pkts_s={span[0]:.4f} sent_udp_B_s={span[1]:.4f} "
              f"all_B_s={span[2]:.4f} max10={','.join(f'{v:.4f}' for v in largest)}")
    print(f"PERF-006 diagnostic period_ms={period} pass_default_bounds={passed} "
          f"exceeds_udp_messages={exceeds}")
    return exceeds if fast else passed


def process_sample(fleet, machine):
    result = fleet.exec(machine, "sh", "-eu", "-c", r'''
group=$(systemctl show -p ControlGroup --value nca.service)
test -n "$group"
dir="/sys/fs/cgroup$group"
find "$dir" -name cgroup.procs -exec cat {} + | sort -un |
while read -r pid; do
    awk '/^VmRSS:/ { print $2 }' "/proc/$pid/status" 2>/dev/null || true
done | awk '{sum += $1; seen++} END {if (!seen) exit 1; print sum}'
awk '$1 == "usage_usec" {print $2}' "$dir/cpu.stat"
''')
    return tuple(map(int, result.stdout.split()))


def measure_resources(fleet, role):
    leader = fleet.driver.request("GET", "/v1/status")["leader"]
    members = fleet.members()
    roles = fleet.roles()
    machine = next(m for m, r in members.items() if r["id"] == leader) if role == "leader" else (
        "m4" if len(fleet.hosts) == 4 else next(m for m, r in roles.items() if r == "plain")
    )
    assert not members[machine]["info"]["ingress"] or role == "leader"
    placed = fleet.start_pods(10, on=machine)
    assert all(r["machine_id"] == members[machine]["id"] for r in placed)
    record = "PERF-003" if role == "leader" else "PERF-002"
    if role == "leader":
        initial = fleet.driver.request("GET", "/v1/status")["revision"]
        for seq in range(1_000):
            fleet.driver.request("PUT", "/v1/blueprint", {"apps": [{
                "name": "resource-marker", "pods": [{"name": "idle", "image": "busybox:stable",
                "replicas": 0, "env": {"FIXTURE_MARK": str(seq)}}],
            }]})
        assert fleet.driver.request("GET", "/v1/status")["revision"] == initial + 1_000
    assert ready(fleet.driver, "perf", 10)
    time.sleep(120)
    assert ready(fleet.driver, "perf", 10)
    start = time.monotonic()
    epoch = int(time.time())
    series = []
    with (FIXTURE / f"{record.lower()}.csv").open("w") as file:
        writer = csv.writer(file)
        writer.writerow(("tick", "elapsed_s", "rss_kib", "cpu_usage_usec"))
        for index in range(301):
            time.sleep(max(0, start + index - time.monotonic()))
            rss, usage = process_sample(fleet, machine)
            elapsed = time.monotonic() - start
            series.append((elapsed, rss, usage))
            writer.writerow((index, elapsed, rss, usage))
    assert ready(fleet.driver, "perf", 10)
    assert len(fleet.runtime(machine)) == 10
    if role == "leader":
        assert fleet.driver.request("GET", "/v1/status")["leader"] == leader
        changes = fleet.exec(machine, "journalctl", "--since", f"@{epoch}", "-u", "nca",
                             "--no-pager", "-g", "leader term ended|became leader", check=False)
        assert changes.returncode in (0, 1)
        assert not any(word in changes.stdout for word in ("leader term ended", "became leader"))
    _, _, initial_cpu = series[0]
    elapsed, _, final_cpu = series[-1]
    elapsed -= series[0][0]
    cpu_pct = (final_cpu - initial_cpu) / elapsed / 10_000
    rss95 = pct([rss for _, rss, _ in series[1:]], .95)
    bounds = (112 * 1024, 2) if role == "leader" else (80 * 1024, 1)
    print(f"{record} nodes={len(fleet.hosts)} machine={machine} role={roles[machine]} "
          f"samples=300 elapsed_s={elapsed:.3f} rss_p95_kib={rss95} cpu_pct={cpu_pct:.5f} "
          f"absolute_pass={rss95 <= bounds[0] and cpu_pct <= bounds[1]}")


def main():
    mode, ca_file, *machines = sys.argv[1:]
    events = {"suspicion": "machine.suspected,machine.lost", "reschedule": "pod.ready"}.get(mode)
    fleet = Fleet(ca_file, machines, events)
    try:
        wait_for(fleet.all_ready, "healthy initial machine roster")
        wait_for(lambda: list(fleet.roles().values()).count("standby") == min(2, len(machines) - 3),
                 "stock standby topology")
        if mode == "suspicion":
            measure_suspicion(fleet)
        elif mode == "reschedule":
            measure_reschedule(fleet)
        elif mode in ("wire", "wire-fast"):
            sys.exit(not measure_wire(fleet, mode == "wire-fast"))
        else:
            measure_resources(fleet, mode.removeprefix("resources-"))
    finally:
        fleet.driver.close()


if __name__ == "__main__":
    main()
