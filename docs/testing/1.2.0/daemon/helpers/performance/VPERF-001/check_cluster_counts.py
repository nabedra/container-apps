#!/usr/bin/env python3
"""Compare v3 cluster counts with stable public lists on the VPERF-001 fixture."""

import argparse
from contextlib import ExitStack
from pathlib import Path
import time

import nabedra_container_apps as sdk
from nabedra_container_apps._key import ApiKey

from benchmark import MACHINES, SUBNET, digest, docker, emit, machine_exec, wait


VOTERS = ("m1", "m2", "m4")
IDS = {machine: f"{int(machine[1:]):016x}" for machine in MACHINES}
SERVICE = """mkdir /tmp/www
httpd -f -p 8080 -h /tmp/www &
child=$!
trap 'kill "$child"; sleep 5; exit 0' TERM
if [ "${HOLD_SLOT:-}" != "$NCA_SLOT" ]; then
    printf 'ok\n' >/tmp/www/health
fi
wait "$child"
"""


def describe(pods):
    return sorted(
        (pod.id, pod.machine_id or "", pod.slot, pod.generation, pod.state, pod.ready)
        for pod in pods
    )


def read_lists(cluster):
    return {
        app.id: describe(cluster.apps.pods(app.id))
        for app in sorted(cluster.apps.list(), key=lambda app: app.id)
    }


def probe(clients, phase, predicate, *, expected_machines=4, seconds=100):
    results = {}

    def sample():
        for name, cluster in clients.items():
            if name in results:
                continue
            try:
                before = read_lists(cluster)
                status = cluster.status()
                machines = cluster.machines.list()
                after = read_lists(cluster)
            except sdk.NotFoundError:
                # The declaration changed between fetching the list of apps and its pods.
                continue
            if before != after or not predicate(after):
                continue
            if not status.quorum_available or set(status.voter_ids) != {IDS[m] for m in VOTERS}:
                continue
            reported = (status.app_count, status.pod_count, status.machine_count)
            listed = (len(after), sum(map(len, after.values())), len(machines))
            summary = {
                app: [{"machine": machine, "slot": slot, "generation": generation,
                       "state": state, "ready": ready}
                      for _, machine, slot, generation, state, ready in pods]
                for app, pods in after.items()
            }
            row = dict(phase=phase, voter=name, role="leader" if status.leader_id == IDS[name] else "follower",
                       revision=status.revision,
                       status=dict(zip(("apps", "pods", "machines"), reported)),
                       listed=dict(zip(("apps", "pods", "machines"), listed)), pods=summary)
            if reported != listed or listed[2] != expected_machines:
                emit("mismatch", **row)
                raise AssertionError(f"{phase} count mismatch on {name}: status={reported}, lists={listed}")
            emit("match", **row)
            results[name] = after
        return results if len(results) == len(clients) else None

    return wait(sample, f"{phase} did not reach its expected pod shape on {tuple(clients)}", seconds)


def ready(rows, count, generation=None):
    return (len(rows) == count and all(row[5] for row in rows)
            and (generation is None or all(row[3] == generation for row in rows)))


def running_check(clients, image):
    leader_id = clients["m1"].status().leader_id
    leader = next(name for name, machine_id in IDS.items() if leader_id == machine_id)
    cluster = clients[leader]
    resources = dict(image=image, reserved_cpu=0.05, reserved_memory="32Mi")

    def app(name, scale, *, hold=False, requires=None):
        return sdk.App(name, **resources, command=["sh", "-ec", SERVICE], scale=scale,
                       port=8080, health="/health", stop_timeout="15s", requires=requires,
                       env={"HOLD_SLOT": "0"} if hold else None)

    service, pending, zero, job = "count-service", "count-pending", "count-zero", "count-job"
    pin = {"count-node": "ok"}
    probe(clients, "empty", lambda rows: not rows)
    cluster.machines.label(IDS["m3"], pin)
    cluster.deploy(
        app(pending, 3, requires={"count-node": "unavailable"}),
        app(zero, 0), app(service, 2, requires=pin),
    )

    def base(rows):
        return (set(rows) == {pending, zero, service} and not rows[zero]
                and len(rows[pending]) == 3
                and {row[2] for row in rows[pending]} == {0, 1, 2}
                and all(row[1] == "" and row[4] == "pending" for row in rows[pending]))

    initial = probe(clients, "pending-zero-and-ready",
                    lambda rows: base(rows) and ready(rows[service], 2))[leader][service]
    original_gen = initial[0][3]

    cluster.deploy(sdk.Job(job, **resources, command=["sleep", "180"], timeout="3m", requires=pin))
    run = cluster.jobs.run(job)
    wait(lambda: cluster.jobs.runs.get(run.id).state == "running"
         and any(pod.run_id == run.id and pod.state == "running"
                 for pod in cluster.machines.pods(IDS["m3"])), "job attempt never ran on m3")
    probe(clients, "active-job-excluded", lambda rows: base(rows) and ready(rows[service], 2))
    cluster.jobs.runs.cancel(run.id)
    wait(lambda: all(pod.run_id != run.id for pod in cluster.machines.pods(IDS["m3"])),
         "job attempt did not retire")

    cluster.deploy(app(service, 2, hold=True, requires=pin))

    def held(rows):
        if not base(rows):
            return False
        pods = rows[service]
        old = [row for row in pods if row[3] == original_gen]
        new = [row for row in pods if row[3] > original_gen]
        return ready(old, 2) and len(new) == 1 and new[0][1] and new[0][4] == "running"

    surged = probe(clients, "held-rollout-surge", held)[leader][service]
    new_gen = max(row[3] for row in surged)
    label = '{{.ID}} {{.Label "nca.alloc"}} {{.Label "nca.generation"}}'
    container, = [cid for cid, allocation, gen in (
        row.split() for row in docker("m3", "ps", "--filter", "label=nca.alloc", "--format", label).splitlines()
    ) if allocation.startswith(f"{service}/") and int(gen) == new_gen]
    docker("m3", "exec", container, "sh", "-ec", "printf 'ok\n' >/tmp/www/health")
    probe(clients, "rollout-complete", lambda rows: base(rows) and ready(rows[service], 2, new_gen))

    deploy = cluster.deploy(app(service, 1, hold=True, requires=pin))
    probe(clients, "scale-down-draining", lambda rows: base(rows) and len(rows[service]) == 2
          and any(row[4] == "draining" for row in rows[service]), seconds=15)
    deploy.wait_ready(timeout="90s")
    probe(clients, "scale-down-complete", lambda rows: base(rows) and ready(rows[service], 1, new_gen))

    # Use a healthy template for the deliberate restart.
    cluster.deploy(app(service, 1, requires=pin)).wait_ready(timeout="90s")
    gen = cluster.apps.status(service).generation
    cluster.apps.restart(service).wait_ready(timeout="90s")
    restarted_gen = cluster.apps.status(service).generation
    assert restarted_gen > gen, (gen, restarted_gen)

    def settled(rows):
        return base(rows) and ready(rows[service], 1, restarted_gen)

    probe(clients, "app-restarted", settled)

    follower = next(machine for machine in VOTERS if machine != leader)
    machine_exec(follower, "systemctl", "restart", "nca")
    probe(clients, "follower-daemon-restarted", settled)

    cluster.apps.stop(service)
    probe(clients, "stopping-retained-pod", lambda rows: base(rows) and len(rows[service]) == 1
          and rows[service][0][4] == "stopped", seconds=15)
    cluster.apps.stop(pending)
    probe(clients, "stopped-ready-and-pending", lambda rows: set(rows) == {pending, zero, service}
          and all(not pods for pods in rows.values()))

    cluster.apps.start(service)
    probe(clients, "started-after-stop", lambda rows: set(rows) == {pending, zero, service}
          and not rows[pending] and not rows[zero] and ready(rows[service], 1))

    cluster.machines.label(IDS[follower], pin)
    cluster.machines.drain(IDS["m3"], timeout="90s")
    probe(clients, "worker-drained", lambda rows: set(rows) == {pending, zero, service}
          and not rows[pending] and not rows[zero] and ready(rows[service], 1)
          and rows[service][0][1] == IDS[follower])
    assert cluster.machines.get(IDS["m3"]).state == "draining"

    for name in (service, pending, zero):
        cluster.apps.remove(name)
    cluster.jobs.remove(job)
    probe(clients, "removed", lambda rows: not rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, default=Path("/tmp/nca-v3batch-vperf"))
    parser.add_argument("--sha256", required=True, help="expected release binary SHA-256")
    args = parser.parse_args()
    key = (args.work / "api_key").read_text().strip()
    auth = ApiKey.parse(key)
    try:
        installed = {name: machine_exec(name, "sha256sum", "/usr/local/bin/nca").split()[0]
                     for name in MACHINES}
        assert set(installed.values()) == {args.sha256} and digest(args.work / "nca") == args.sha256
        images = dict(row.split() for row in (args.work / "images.txt").read_text().splitlines())
        image = images["busybox:stable"]
        emit("fixture", binary_sha256=args.sha256, installed=installed, image=image,
             sdk=sdk.__version__, utc_ns=time.time_ns())
        with ExitStack() as stack:
            clients = {machine: stack.enter_context(sdk.Cluster(f"https://{SUBNET}.{10 + int(machine[1])}:7400",
                                                               api_key=key, timeout="15s"))
                       for machine in VOTERS}
            running_check(clients, image)
        emit("passed")
        return 0
    except Exception as error:
        emit("error", type=type(error).__name__, message=auth.redact(str(error)))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
