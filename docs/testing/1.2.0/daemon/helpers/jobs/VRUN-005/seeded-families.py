#!/usr/bin/env python3
"""Replay seeded family interleavings on the owned voting Docker cluster."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import random
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

from callbacks import Device, containers, poll, rows
from clock import healthy, virtual_clock
from job_cleanup import remove_job
from v3_fixture import Http, IMAGE, VOTERS, WORK, code, emit, local, spec


WORKER = "0000000000000003"
FINAL = {"cancelled", "skipped", "succeeded"}
CPU = 0.1
MEMORY = "32Mi"
RESPONDER = ["sh", "-ec", """
case "$NCA_EVENT" in
    *-auto-retry*) sleep 1; exit 42 ;;
    *) exec sleep 3600 ;;
esac
"""]


def deploy(http, kind, object_):
    return http.ok("POST", "deploy", {"resources": [spec(kind, object_)]})


def application(name, requires=None, volume=None):
    return App(name, image=IMAGE, command=["sleep", "1800"], port=None, requires=requires,
               reserved_cpu=CPU, reserved_memory=MEMORY, stop_timeout="1s",
               volumes={"/data": volume} if volume else None)


def running(detail):
    return detail if detail and detail["state"] == "running" and detail["attempts"][-1]["started_at"] else None


def cancel(http, run):
    item = http.ok("GET", f"runs/{run}")
    if item["state"] not in FINAL:
        http.call("POST", f"runs/{run}:cancel")
    return poll(lambda: entry if (entry := http.ok("GET", f"runs/{run}"))["state"] in FINAL else None)


def event_runs(http, name):
    return {entry["event_id"]: entry for entry in http.ok("GET", f"runs?job_id={name}&limit=100")["items"]}


def events(http, kind, predicate, cursor):
    return sorted((entry for entry in http.ok("GET", f"events?types={kind}&cursor={cursor}&limit=100")["items"]
                   if predicate(entry)), key=lambda entry: entry["id"])


def operation(http, app, kind, cursor):
    def read():
        for event in reversed(events(http, f"volume.{kind}", lambda e: e["data"]["app_id"] == app, cursor)):
            data = event["data"]
            status, row, _ = http.call("GET", f"volumes/{data['volume_id']}")
            if status == 200 and row["request_id"] == data["request_id"]:
                return event, row

    return poll(read)


def configuration():
    return {entry["key"]: int(entry["value"])
            for entry in rows("m2", "SELECT key,value FROM cluster_config WHERE key IN "
                              "('idle_after','capacity_grace')")}


def lifetime(attempt, since, until):
    node = f"m{int(attempt['machine_id'])}"
    prefix, owner, ordinal = attempt["pod_id"].split(":")
    label = f"{prefix}/{owner}/{ordinal}"
    result = local(node, "docker", "events", "--since", str(since), "--until", str(until),
                   "--filter", f"label=nca.alloc={label}", "--filter", "type=container",
                   "--format", "{{json .}}")
    found = [json.loads(line) for line in result.stdout.splitlines()]
    start = [e for e in found if e["Action"] == "start"]
    end = [e for e in found if e["Action"] == "die"]
    assert len(start) == len(end) == 1, (node, label, [e["Action"] for e in found])
    assert start[0]["Actor"]["ID"] == end[0]["Actor"]["ID"]
    return {"node": node, "start_ns": start[0]["timeNano"], "end_ns": end[0]["timeNano"],
            "attempt": attempt["attempt"], "container": start[0]["Actor"]["ID"]}


def check_order(history, start, end):
    operations = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        futures = []
        for family, subject, entry in history:
            for attempt in entry["attempts"]:
                if attempt["started_at"]:
                    futures.append((family, subject, entry, pool.submit(lifetime, attempt, start, end)))
        for family, subject, entry, interval in futures:
            operations.append({"family": family, "subject": subject, "event": entry["event_id"],
                               "run": entry["id"], **interval.result()})
    for family in {a["family"] for a in operations}:
        sequence = sorted((a for a in operations if a["family"] == family), key=lambda a: a["start_ns"])
        assert all(left["end_ns"] <= right["start_ns"] for left, right in zip(sequence, sequence[1:])), sequence
        first = [a["event"] for a in sequence if a["attempt"] == 1]
        assert first == sorted(first), sequence
    for subject in {a["subject"] for a in operations if a["family"] == "volume"}:
        sequence = sorted((a for a in operations if a["subject"] == subject), key=lambda a: a["start_ns"])
        assert all(left["end_ns"] <= right["start_ns"] for left, right in zip(sequence, sequence[1:])), sequence
    return operations


def reset_idle(http, app, advance, idle_ms):
    deploy(http, "app", app)
    poll(lambda: http.ok("GET", f"machines/{WORKER}")["idle_since"] is None
         and http.ok("GET", f"machines/{WORKER}")["resources"]["allocated"]["cpu"] == CPU)
    http.ok("DELETE", f"apps/{app.id}")
    since = poll(lambda: http.ok("GET", f"machines/{WORKER}")["idle_since"])
    advance(idle_ms + 2000)
    return since


def current_event(http, name, event):
    return poll(lambda: event_runs(http, name).get(event["id"]))


def expire_resource(http, entry):
    return http.ok("POST", f"volumes/{entry['request_id']}:failed", {"message": "fixture closed request"})


def attempt_key(run, container):
    node, instance = container["node"], container["instance"]
    data = local(node, "docker", "inspect", "-f", "{{json .Config.Env}}", container["container"]).stdout
    environment = dict(entry.split("=", 1) for entry in json.loads(data))
    assert run in instance and environment["NCA_ENDPOINT"]
    return environment["NCA_API_KEY"]


def find_container(attempt):
    node = f"m{int(attempt['machine_id'])}"
    prefix, workload, ordinal = attempt["pod_id"].split(":")
    instance = f"{prefix}/{workload}/{ordinal}"
    output = local(node, "docker", "ps", "-q", "--filter", f"label=nca.alloc={instance}").stdout.decode()
    container = output.strip()
    return {"node": node, "instance": instance, "container": container} if container else None


def lose_controller(admin, volume_run, volume, active_hosts):
    original = running(admin.ok("GET", f"runs/{volume_run}"))["attempts"][-1]
    container = poll(lambda: find_container(original))
    key = attempt_key(volume_run, container)
    old = f"m{int(admin.ok('GET', 'cluster/status')['leader_id'])}"
    assert old in active_hosts
    old_credential = Http(old, key, tls_key=admin.key)
    assert old_credential.ok("GET", "volumes")["items"]
    surviving = [Http(node) for node in VOTERS if node != old]
    local(old, "systemctl", "stop", "nca")
    try:
        def election():
            for http in surviving:
                status = http.ok("GET", "cluster/status")
                if status["quorum_available"] and status["leader_id"] and f"m{int(status['leader_id'])}" != old:
                    return http, f"m{int(status['leader_id'])}"

        assert container["node"] in VOTERS
        new_http, new = poll(election, 25)
        assert new_http.ok("GET", f"volumes/{volume['volume_id']}") == volume
        credential = Http(new, key, tls_key=admin.key)
        elected = time.monotonic()

        def rejected():
            status, body, request = credential.call(
                "POST", f"volumes/{volume['request_id']}:failed",
                {"message": "fixture old authority must not write after failover"},
            )
            if status < 300:
                emit("stale callback changed fixture", status=status, api_request=request,
                     request=volume["request_id"], old_leader=old, new_leader=new)
                raise RuntimeError("stale responder callback was accepted")
            if status in (401, 403):
                return {"status": status, "code": code(body), "api_request": request,
                        "since_election_ms": round((time.monotonic() - elected) * 1000)}

        denial = poll(rejected, 5)
        assert denial["since_election_ms"] <= 5000
        assert new_http.ok("GET", f"volumes/{volume['volume_id']}") == volume
    finally:
        local(old, "systemctl", "start", "nca")
    poll(lambda: all(healthy(node) for node in VOTERS), 45)

    def retry():
        state = running(admin.ok("GET", f"runs/{volume_run}"))
        if state and len(state["attempts"]) == 2:
            return state

    next_attempt = poll(retry, 25)["attempts"][-1]
    fresh_container = poll(lambda: find_container(next_attempt))
    fresh_key = attempt_key(volume_run, fresh_container)
    assert fresh_key != key
    assert Http(new, fresh_key, tls_key=admin.key).ok("GET", "volumes")["items"]
    assert admin.ok("GET", f"volumes/{volume['volume_id']}") == volume
    return {"old_leader": old, "new_leader": new, "original": original, "retry": next_attempt,
            "old_key_denial": denial, "keys_distinct": True, "volume_unchanged": True}


def trace(http, namespace, seed, advance, timings):
    rng = random.Random(seed)
    name = f"{namespace}-{seed}"
    label = f"{name}-eligibility"
    worker = application(f"{name}-warm", {label: "worker"})
    target = rng.choice(VOTERS)
    disk = application(f"{name}-disk", {label: target}, Volume("disk", type="persistent", size="128Mi"))
    resize = application(disk.id, {label: target}, Volume("disk", type="persistent", size="160Mi"))
    other = application(f"{name}-auto-retry", volume=Volume("disk", type="shared", size="32Mi"))
    obsolete = application(f"{name}-obsolete", volume=Volume("disk", type="shared", size="32Mi"))
    waiting = [application(f"{name}-short-{suffix}", {label: suffix}) for suffix in ("one", "two")]
    provider = Device(name)
    start = int(time.time()) - 1
    drive = Job(name, image=IMAGE, command=RESPONDER, infrastructure=True,
                on=["machine.idle", "capacity.needed", "volume.*"], timeout="30m",
                reserved_cpu=CPU, reserved_memory="128Mi", stop_timeout="1s")
    volume = None
    machine = None
    other_row = None
    obsolete_row = None
    seen = []
    watermark = rows("m2", "SELECT COALESCE(MAX(seq),0) AS head FROM event")[0]["head"]
    try:
        http.ok("POST", f"machines/{WORKER}:label", {"labels": {label: "worker"}})
        http.ok("POST", f"machines/{int(target[1:]):016d}:label", {"labels": {label: target}})
        response_paths = rng.sample(VOTERS, len(VOTERS))
        deploy(Http(response_paths[0]), "job", drive)
        reset_idle(http, worker, advance, timings["idle_after"])
        drain1, = poll(lambda: events(http, "machine.idle", lambda _: True, watermark))
        drain1_run = current_event(http, name, drain1)
        drain1_run = poll(lambda: running(event_runs(http, name).get(drain1["id"])))
        rng.shuffle(waiting)
        for index, app in enumerate(waiting):
            deploy(Http(response_paths[index]), "app", app)
        poll(lambda: len(rows("m2", f"SELECT id FROM shortage WHERE closed_at IS NULL "
                                  f"AND zone_key LIKE '%{label}%'")) == 2)
        advance(timings["capacity_grace"] + 2000)
        waiting_provision = lambda e: label in e["data"].get("requires", {})
        provision1, provision2 = poll(lambda: items if len(items := events(http, "capacity.needed",
                                             waiting_provision, watermark)) == 2 else None)
        provision1_run = poll(lambda: running(event_runs(http, name).get(provision1["id"])))
        provision2_run = current_event(http, name, provision2)
        assert not provision2_run["attempts"]
        second_since = reset_idle(http, worker, advance, timings["idle_after"])
        drains = poll(lambda: items if len(items := events(http, "machine.idle",
                                 lambda _: True, watermark)) == 2 else None)
        drain2 = drains[-1]
        assert drain1["data"]["idle_since"] != drain2["data"]["idle_since"] and second_since > 0
        drain2_run = current_event(http, name, drain2)
        assert not drain2_run["attempts"]

        deploy(Http(response_paths[1]), "app", disk)
        create, volume = operation(http, disk.id, "create", watermark)
        machine = f"m{int(volume['machine_id'])}"
        create_run = poll(lambda: running(event_runs(http, name).get(create["id"])))
        interleaving = [other, obsolete]
        rng.shuffle(interleaving)
        for index, app in enumerate(interleaving):
            deploy(Http(response_paths[index + 1]), "app", app)
        other_event, other_row = operation(http, other.id, "create", watermark)
        obsolete_event, obsolete_row = operation(http, obsolete.id, "create", watermark)
        assert not current_event(http, name, other_event)["attempts"]
        assert not current_event(http, name, obsolete_event)["attempts"]
        expire_resource(http, obsolete_row)
        hosts = {f"m{int(entry['attempts'][-1]['machine_id'])}"
                 for entry in (create_run, drain1_run, provision1_run)}
        failover = lose_controller(http, create_run["id"], volume, hosts)
        emit("seeded authority revocation", seed=seed, run=create_run["id"],
             request=volume["request_id"], **failover)

        device, _ = provider.allocate(machine)
        http.ok("POST", f"volumes/{volume['request_id']}:done",
                {"external_id": f"fixture-{name}", "device": device})
        poll(lambda: containers(disk.id))
        deploy(http, "app", resize)
        resize_event, resize_row = operation(http, disk.id, "resize", watermark)
        assert resize_row["volume_id"] == volume["volume_id"]
        assert not current_event(http, name, resize_event)["attempts"]
        seen.append(("volume", volume["volume_id"], cancel(http, create_run["id"])))
        # A separate volume can use the family while the first create waits to retry.
        resize_run = poll(lambda: running(event_runs(http, name).get(resize_event["id"])))
        first_other = current_event(http, name, other_event)["attempts"][0]
        assert first_other["exit_code"] == 42
        http.ok("POST", f"volumes/{resize_row['request_id']}:done", {})
        seen.append(("volume", volume["volume_id"], cancel(http, resize_run["id"])))
        auto = poll(lambda: entry if (entry := event_runs(http, name).get(other_event["id"]))
                    and len(entry["attempts"]) >= 2 and entry["attempts"][1]["started_at"] else None, 25)
        assert auto["attempts"][0]["exit_code"] == 42
        expire_resource(http, other_row)
        seen.append(("volume", other_row["volume_id"], cancel(http, auto["id"])))
        skipped = poll(lambda: entry if (entry := event_runs(http, name).get(obsolete_event["id"]))
                       and entry["state"] == "skipped" else None)
        assert not skipped["attempts"]

        seen.append(("provision", provision1["data"]["shortage_id"], cancel(http, provision1_run["id"])))
        poll(lambda: running(event_runs(http, name).get(provision2["id"])))
        seen.append(("provision", provision2["data"]["shortage_id"], cancel(http, provision2_run["id"])))
        seen.append(("drain", WORKER, cancel(http, drain1_run["id"])))
        poll(lambda: running(event_runs(http, name).get(drain2["id"])))
        seen.append(("drain", WORKER, cancel(http, drain2_run["id"])))

        end = int(time.time()) + 1
        observed = check_order(seen, start, end)
        assert len({a["run"] for a in observed if a["event"] == create["id"]}) == 1
        emit("seeded failover and family interleaving", seed=seed, api_nodes=response_paths,
             target=target, attempts=observed, failover=failover,
             request=volume["request_id"], same_volume_resize=resize_row["request_id"],
             skipped_event=obsolete_event["id"], skipped_attempts=0)
    finally:
        for app in (worker, *waiting, obsolete, other, disk):
            http.call("DELETE", f"apps/{app.id}")
        for row in (other_row, obsolete_row):
            if row:
                status, _, _ = http.call("GET", f"volumes/{row['volume_id']}")
                if status == 200:
                    expire_resource(http, row)
        if volume:
            current, entry, _ = http.call("GET", f"volumes/{volume['volume_id']}")
            if current == 200 and entry["state"] == "creating":
                expire_resource(http, entry)
            if machine in provider.nodes:
                current, entry, _ = http.call("GET", f"volumes/{volume['volume_id']}")
                if current == 200 and entry["state"] == "resizing":
                    http.ok("POST", f"volumes/{entry['request_id']}:done", {})
                _, detach = operation(http, disk.id, "detach", watermark)
                provider.release(machine, volume["volume_id"])
                http.ok("POST", f"volumes/{detach['request_id']}:done", {})
            current, entry, _ = http.call("GET", f"volumes/{volume['volume_id']}")
            if current == 200 and entry["state"] == "retained":
                http.ok("DELETE", f"volumes/{volume['volume_id']}")
                _, final = operation(http, disk.id, "delete", watermark)
                http.ok("POST", f"volumes/{final['request_id']}:done", {})
        if machine and machine not in provider.nodes:
            provider.remove_file(machine)
        if http.call("GET", f"jobs/{name}")[0] == 200:
            remove_job(http, name)
        poll(lambda: not rows("m2", f"SELECT id FROM shortage WHERE closed_at IS NULL "
                                    f"AND zone_key LIKE '%{label}%'"))
        http.call("POST", f"machines/{WORKER}:label", {"labels": {label: None}})
        http.call("POST", f"machines/{int(target[1:]):016d}:label", {"labels": {label: None}})
        emit("seed cleanup", seed=seed, namespace=name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--count", type=int, default=20)
    parser.add_argument("--seed", type=int, default=11001)
    args = parser.parse_args()
    if not 1 <= args.count <= 20 or not 1 <= args.seed <= 99999:
        parser.error("count must be 1 through 20 and seed must be 1 through 99999")
    http = Http("m2")
    assert all(healthy(node) for node in VOTERS)
    timings = configuration()
    namespace = f"vrun5-{uuid4().hex[:8]}"
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         voters=VOTERS, real_docker_clocks=True, configured_ms=timings)
    with virtual_clock() as (set_offset, _):
        windows = (2 * timings["idle_after"] + timings["capacity_grace"] + 6000) * args.count
        offset = -windows - 120_000
        set_offset(offset)

        def advance(delta):
            nonlocal offset
            offset += delta
            assert offset < 0
            set_offset(offset)

        for seed in range(args.seed, args.seed + args.count):
            trace(http, namespace, seed, advance, timings)


if __name__ == "__main__":
    main()
