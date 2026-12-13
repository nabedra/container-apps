#!/usr/bin/env python3
"""Verify service and slot DNS across live transitions on the local fixture."""

from bisect import bisect_right
from copy import deepcopy
import gzip
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
from uuid import uuid4

from nabedra_container_apps import App, Cluster, Route


FIXTURE = os.getenv("LIVE_PREFIX", "nca-v3check")
SUBNET = os.getenv("LIVE_SUBNET_PREFIX", "172.31.238")
WORK = Path(os.getenv("LIVE_WORK", f"/tmp/{FIXTURE}"))
WORKER_HOSTS = tuple(os.environ["VNET_DNS_WORKER_HOSTS"].split(",")) if "VNET_DNS_WORKER_HOSTS" in os.environ else ()
HOSTS = WORKER_HOSTS or ("m1", "m2", "m3", "m4")
CONTROL_HOST = os.getenv("VNET_DNS_CONTROL_HOST", "m2")
SAMPLER_IMAGE = f"{SUBNET}.29:5000/live/python:3.11"
SAMPLER_MODE = "worker-host-network"
MAX_SAMPLE_GAP_NS = 150_000_000
HERE = Path(__file__).resolve().parent


def command(*args, check=True):
    return subprocess.run(args, check=check, capture_output=True, text=True, timeout=30).stdout


def machine(host, *args, check=True):
    return command("docker", "exec", f"{FIXTURE}-{host}", *args, check=check)


def emit(event, **details):
    now = time.time_ns()
    print(json.dumps({"event": event, "time_ns": now, **details}), flush=True)
    return now


def wait(predicate, description, timeout=60):
    stop = time.monotonic() + timeout
    while time.monotonic() < stop:
        result = predicate()
        if result:
            return result
        time.sleep(0.15)
    raise AssertionError(f"timed out waiting for {description}")


def query(app):
    # One read transaction records serving eligibility, view acknowledgement and pod IDs.
    return f"""
        SELECT json_object('index', (SELECT log_idx FROM applied),
            'loaded', (SELECT json_group_object(machine, idx) FROM machine_view_loaded),
            'pods', (SELECT json_group_array(json_array(
                a.instance, a.machine, a.generation, a.allocated_at, a.ip, a.state, a.status,
                m.reachable, h.instance IS NOT NULL))
              FROM allocation a JOIN machine m ON m.id=a.machine
              LEFT JOIN rollout_traffic_hold h USING (instance, generation, allocated_at)
              WHERE substr(a.instance,1,{len(app)+1})='{app}/')
        );
    """.replace("\n", " ")


def record_database(app, finished, output):
    args = ["docker", "exec", "-i", f"{FIXTURE}-{CONTROL_HOST}",
            "sqlite3", "-readonly", "-batch", "/var/lib/nca/state.db"]
    with subprocess.Popen(args, text=True, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as db:
        tick = time.monotonic()
        while not finished.is_set():
            before = time.time_ns()
            db.stdin.write(query(app) + "\n")
            db.stdin.flush()
            snapshot = json.loads(db.stdout.readline())
            output.write(json.dumps([before, time.time_ns(), snapshot], separators=(",", ":")) + "\n")
            tick += 0.1
            finished.wait(max(0, tick - time.monotonic()))
        db.stdin.close()


def serving(snapshot):
    owners = {}
    for instance, _, generation, allocated, ip, state, status, reachable, held in snapshot["pods"]:
        if state == "active" and status == "ready" and reachable and not held:
            slot = int(instance.rsplit("/", 1)[1])
            candidate = (generation, allocated, ip)
            owners[slot] = min(owners.get(slot, candidate), candidate)
    return {slot: owner[2] for slot, owner in owners.items()}


def slot_answers(answers):
    for offset, result in enumerate(answers):
        if result is None:
            continue
        flags, ips = result
        assert flags & 0x8600 == 0x8400 and flags & 15 in (0, 3), result
        assert len(ips) == len(set(ips)), result
        assert offset == 0 or len(ips) < 2, ("multiple slot owners", offset - 1, ips)


def compare_dns(snapshots, dns, outage, ids, app_stopped_at, sampling_started_at=None):
    """Use loaded-view receipts as a lower bound and allow in-flight updates between queries."""
    completed = [finish for _, finish, _ in snapshots]
    began = [start for start, _, _ in snapshots]
    indices = [snapshot["index"] for _, _, snapshot in snapshots]
    states = [serving(snapshot) for _, _, snapshot in snapshots]
    rebooted_host, stopped_at, joined_at = outage
    recovered_index = indices[min(bisect_right(began, joined_at), len(indices) - 1)]
    for host, rows in dns.items():
        checks = missed = exact = before_recovery = empty_after_stop = applied_empty_after_stop = 0
        max_gap = 0
        previous = rows[0][0]
        for start, end, answers in rows:
            max_gap = max(max_gap, start - previous)
            previous = start
            slot_answers(answers)
            stopped_and_empty = start >= app_stopped_at and all(
                answer is not None and not answer[1] for answer in answers)
            empty_after_stop += stopped_and_empty
            prior = bisect_right(completed, start) - 1
            high = min(len(states) - 1, bisect_right(began, end))
            if prior < 0:
                continue
            receipt = snapshots[prior][2]["loaded"].get(ids[host], 0)
            # The affected machine can answer with its empty boot-time table. Wait for a
            # view receipt from after it is active again before comparing its answer set.
            if host == rebooted_host and start >= stopped_at and receipt < recovered_index:
                before_recovery += sum(result is not None for result in answers)
                missed += sum(result is None for result in answers)
                continue
            low = min(prior, max(0, bisect_right(indices, receipt) - 1))
            candidates = states[low:high+1]
            applied_empty_after_stop += stopped_and_empty and not any(candidates)
            for offset, result in enumerate(answers):
                if result is None:
                    missed += 1
                    continue
                valid = {tuple(sorted(state.values())) if not offset
                         else ((state[offset-1],) if offset-1 in state else ()) for state in candidates}
                assert tuple(result[1]) in valid, (host, start, offset, result[1], sorted(valid), receipt)
                checks += 1
                exact += len(valid) == 1
        assert empty_after_stop, (host, "no complete empty answer set after app stop")
        emit("DNS oracle comparisons", host=host, rounds=len(rows), checked=checks,
             unique_expected_set=exact, timeouts=missed, before_recovery=before_recovery,
             empty_rounds_after_stop=empty_after_stop,
             applied_empty_rounds_after_stop=applied_empty_after_stop,
             max_gap_ms=round(max_gap / 1e6, 3))
        if sampling_started_at is not None:
            assert rows[0][0] <= sampling_started_at, (host, "sampler missed rollout start")
            assert rows[-1][0] >= app_stopped_at + 3_500_000_000, (host, "sampler stopped early")
            assert max_gap <= MAX_SAMPLE_GAP_NS, (host, "sampler missed scheduled rounds", max_gap)
            assert applied_empty_after_stop, (host, "stop view was never observed with an empty answer set")


def container_data(app):
    result = []
    for host in HOSTS:
        rows = machine(host, "docker", "ps", "--filter", "label=nca.alloc",
                       "--format", '{{.ID}} {{.Label "nca.alloc"}}').splitlines()
        for line in rows:
            cid, allocation = line.split()
            if not allocation.startswith(f"{app}/"):
                continue
            data, = json.loads(machine(host, "docker", "inspect", cid))
            slot = int(allocation.rsplit("/", 1)[1])
            nca_slot, = [value for value in data["Config"]["Env"] if value.startswith("NCA_SLOT=")]
            assert nca_slot == f"NCA_SLOT={slot}"
            result.append({"host": host, "container": data["Id"], "slot": slot,
                           "nca_slot": nca_slot,
                           "allocated_at": int(data["Config"]["Labels"]["nca.allocated_at"]),
                           "generation": int(data["Config"]["Labels"]["nca.generation"])})
    return result


def pods(cluster, app):
    return [{"id": pod.id, "slot": pod.slot, "generation": pod.generation,
             "machine": pod.machine_id, "ready": pod.ready, "addresses": pod.addresses}
            for pod in cluster.apps.pods(app)]


def campaign(cluster, app, begin_sampling, ids):
    version = 0

    def deploy(replicas):
        web = App(app, image=f"{SUBNET}.29:5000/live/busybox:stable",
                  env={"FIXTURE_RELEASE": str(version)}, scale=replicas, requires={app: "yes"},
                  routes=[Route(f"{app}.invalid", https=False)], health="/health",
                  reserved_cpu=0.1 if WORKER_HOSTS else 0.9,
                  reserved_memory="32Mi", stop_timeout="1s",
                  command=["sh", "-ec", "mkdir /tmp/www; echo ok >/tmp/www/health; "
                           "exec httpd -f -p \"$PORT\" -h /tmp/www"])
        change = cluster.deploy(web)
        emit("deployed", release=version, replicas=replicas, revision=change.revision)
        change.wait_ready(timeout="120s")
        def settled():
            records = container_data(app)
            if len(records) == replicas and {record["slot"] for record in records} == set(range(replicas)):
                return records
            return None

        records = wait(settled, f"physical containers for slots 0 through {replicas - 1}")
        emit("deployment settled", release=version, replicas=replicas,
             pods=pods(cluster, app), containers=records)
        assert {record["slot"] for record in records} == set(range(replicas)), records
        if not WORKER_HOSTS or version == 0:
            assert len({record["host"] for record in records}) == replicas, records
        return records

    deploy(3)
    sampling_started_at = begin_sampling()
    for version in (1, 2, 3):
        deploy(3)

    fault, = [record for record in container_data(app) if record["slot"] == 2]
    machine(fault["host"], "docker", "exec", fault["container"], "rm", "/tmp/www/health")
    emit("probe failure started", container=fault)
    wait(lambda: any(pod["slot"] == 2 and not pod["ready"] for pod in pods(cluster, app)),
         "slot 2 probe failure")
    emit("probe failure committed", pods=pods(cluster, app))
    time.sleep(1.0)
    machine(fault["host"], "docker", "exec", fault["container"], "sh", "-c",
            "echo ok >/tmp/www/health")
    wait(lambda: sum(pod["ready"] for pod in pods(cluster, app)) == 3, "readiness recovery")
    emit("probe failure recovered", pods=pods(cluster, app), containers=container_data(app))

    deploy(2)
    time.sleep(2)
    deploy(3)
    records = container_data(app)
    loss = next(record for host in (WORKER_HOSTS or ("m3", "m4")) for record in records
                if record["host"] == host)
    lossy = loss["host"]
    lost_id = ids[lossy]
    try:
        machine(lossy, "systemctl", "stop", "nca")
        stopped_at = emit("worker daemon stopped", lost_slot=loss)
        wait(lambda: any(m.id == lost_id and m.state == "unreachable"
                         for m in cluster.machines.list()), "unreachable worker", 120)
        emit("worker marked unreachable", pods=pods(cluster, app))
        time.sleep(4)
    finally:
        emit("worker daemon start requested", host=lossy)
        machine(lossy, "systemctl", "start", "nca")
    wait(lambda: any(m.id == lost_id and m.state == "active"
                     for m in cluster.machines.list()), "recovered worker", 100)
    joined_at = emit("worker recovered", pods=pods(cluster, app), containers=container_data(app))

    cluster.apps.stop(app)
    wait(lambda: cluster.apps.status(app).running_pods == 0, "all app pods stopped")
    app_stopped_at = emit("app stopped", pods=pods(cluster, app))
    time.sleep(4)
    return (lossy, stopped_at, joined_at), app_stopped_at, sampling_started_at


def start_sampler(host, app, path):
    # Keep answering rounds while an NCA-managed observer is being replaced.
    interface, = json.loads(machine(host, "ip", "-j", "-4", "addr", "show", "dev", "nca0"))
    gateway, = [address["local"] for address in interface["addr_info"]]
    name = f"{app}-sampler"
    with (HERE / "sample.py").open("rb") as code, (path / host).open("wb") as samples:
        process = subprocess.Popen(
            ["docker", "exec", "-i", f"{FIXTURE}-{host}", "docker", "run", "--rm", "-i",
             "--pull=never", "--network=host", "--name", name, SAMPLER_IMAGE,
             "python3", "-", app, gateway], stdin=code, stdout=samples)
    emit("worker sampler started", host=host, gateway=gateway, container=name)
    return name, process


def sampler_has_baseline(path, process, expected):
    status = process.poll()
    assert status is None, ("sampler exited", path.name, status)
    with path.open("rb") as samples:
        size = samples.seek(0, os.SEEK_END)
        offset = max(0, size - 4096)
        samples.seek(offset)
        rows = samples.read().split(b"\n")
    if offset:
        rows = rows[1:]
    for row in rows[:-1]:
        _, _, answers = json.loads(row)
        slot_answers(answers)
        if all(answer is not None and answer[1] == addresses
               for answer, addresses in zip(answers, expected, strict=True)):
            return True
    return False


def main(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    app = f"vnet-dns-{uuid4().hex[:6]}"
    finished = threading.Event()
    with tempfile.TemporaryDirectory() as temporary, Cluster(
        f"https://{SUBNET}.{10+int(CONTROL_HOST[1:])}:7400",
        api_key=(WORK / "api_key").read_text().strip(),
    ) as cluster:
        inventory = {machine.address: machine for machine in cluster.machines.list()}
        controller = inventory[f"{SUBNET}.{10+int(CONTROL_HOST[1:])}:7400"]
        assert controller.role == "controller" and controller.state == "active"
        selected = {host: inventory[f"{SUBNET}.{10+int(host[1:])}:7400"] for host in HOSTS}
        assert all(machine.state == "active" for machine in selected.values())
        if WORKER_HOSTS:
            assert len(selected) == 3 and all(machine.role == "worker" for machine in selected.values())
        ids = {host: machine.id for host, machine in selected.items()}
        digests = {host: machine(host, "sha256sum", "/usr/local/bin/nca").split()[0]
                   for host in (CONTROL_HOST, *HOSTS)}
        assert len(set(digests.values())) == 1, digests
        emit("fixture", app=app, controller=CONTROL_HOST, hosts=HOSTS, ids=ids,
             roles={host: node.role for host, node in selected.items()},
             binary_sha256=digests[CONTROL_HOST], sampler_mode=SAMPLER_MODE)
        path = Path(temporary)
        with (path / "database").open("w") as database:
            samplers = {}
            observers = {}
            thread = threading.Thread(target=record_database, args=(app, finished, database))
            thread.start()

            def begin_sampling():
                deployments = []
                for host in HOSTS:
                    observer = App(
                        f"{app}-observe-{host}", image=SAMPLER_IMAGE, port=None,
                        connects_to=[app], requires={f"{app}-observe": host}, reserved_cpu=0.05,
                        reserved_memory="32Mi", stop_timeout="1s",
                        command=["sleep", "1800"],
                    )
                    observers[host] = observer.id
                    deployments.append((host, cluster.deploy(observer)))
                for host, deployment in deployments:
                    deployment.wait_ready(timeout="60s")
                    records = pods(cluster, observers[host])
                    assert len(records) == 1 and records[0]["ready"], records
                    assert records[0]["machine"] == ids[host], records
                    emit("observer grant ready", host=host, observer=observers[host], pod=records[0]["id"])
                    samplers[host] = start_sampler(host, app, path)
                records = pods(cluster, app)
                by_slot = {record["slot"]: record["addresses"] for record in records if record["ready"]}
                assert set(by_slot) == {0, 1, 2}, records
                expected = [sorted(address for addresses in by_slot.values() for address in addresses)]
                expected.extend(by_slot[slot] for slot in range(3))
                expected.append([])
                for host, (_, process) in samplers.items():
                    wait(lambda: sampler_has_baseline(path / host, process, expected),
                         f"{host} authoritative initial service and slot answers")
                return emit("sampling ready", expected=expected)

            try:
                for host in HOSTS:
                    machine(CONTROL_HOST, "nca", "machine", "label", ids[host],
                            f"{app}=yes", f"{app}-observe={host}")
                outage, app_stopped_at, sampling_started_at = campaign(cluster, app, begin_sampling, ids)
            finally:
                finished.set()
                thread.join(timeout=10)
                database.flush()
                for host, (name, process) in samplers.items():
                    machine(host, "docker", "rm", "-f", name, check=False)
                    process.wait(timeout=10)
                for observer in observers.values():
                    cluster.apps.remove(observer)
                cluster.apps.remove(app)
                for host in HOSTS:
                    machine(CONTROL_HOST, "nca", "machine", "label", ids[host],
                            f"{app}-", f"{app}-observe-", check=False)
                for file in path.iterdir():
                    with gzip.open(output / f"{file.name}.jsonl.gz", "wb") as compressed:
                        compressed.write(file.read_bytes())
    replay(output, outage, ids, app_stopped_at, sampling_started_at)


def replay(output, outage=None, ids=None, app_stopped_at=None, sampling_started_at=None):
    def load(name):
        with gzip.open(output / f"{name}.jsonl.gz", "rt") as file:
            return [json.loads(line) for line in file]

    if outage is None:
        stages = {row["event"]: row for line in (output / "stages.jsonl").read_text(encoding="utf-8-sig").splitlines()
                  if line.startswith("{") and (row := json.loads(line))}
        stopped, joined = stages["worker daemon stopped"], stages["worker recovered"]
        outage = stopped["lost_slot"]["host"], stopped["time_ns"], joined["time_ns"]
        ids = stages["fixture"].get("ids") or {host: f"{int(host[1:]):016d}" for host in stages["fixture"]["hosts"]}
        app_stopped_at = stages["app stopped"]["time_ns"]
        if stages["fixture"].get("sampler_mode") == SAMPLER_MODE:
            sampling_started_at = stages["sampling ready"]["time_ns"]
    snapshots = load("database")
    dns = {host: load(host) for host in ids}
    control_host = next(iter(ids))
    forged = deepcopy(next(answers for _, _, answers in dns[control_host] if answers[1] and answers[1][1]))
    forged[1][1].append("100.127.255.254")
    try:
        slot_answers(forged)
    except AssertionError as error:
        emit("two-owner control rejected", forged=forged, error=str(error))
    else:
        raise AssertionError("checker accepted the forged two-owner answer")
    compare_dns(snapshots, dns, outage, ids, app_stopped_at, sampling_started_at)


if __name__ == "__main__":
    if sys.argv[1] == "replay":
        replay(Path(sys.argv[2]))
    else:
        main(sys.argv[1])
