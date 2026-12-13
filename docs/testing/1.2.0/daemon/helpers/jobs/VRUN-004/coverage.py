#!/usr/bin/env python3
"""Verify designated storage coverage at registration and during the volume lifecycle."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from nabedra_container_apps import App, Job, Secret, Volume, Webhook

from callbacks import Device, OPS, containers, open_operation, poll, rows
from v3_fixture import Http, IMAGE, SUBNET, VOTERS, WORK, code, emit, sdk, spec


def deploy(http, *objects, **options):
    resources = {"App": "app", "Job": "job", "Webhook": "webhook"}
    return http.call("POST", "deploy", {"resources": [
        spec(resources[type(obj).__name__], obj) if not isinstance(obj, dict) else obj
        for obj in objects
    ], **options})


def scoped_snapshot(prefix):
    tables = {
        "declarations": "SELECT kind,id,revision FROM decl WHERE id GLOB '{prefix}*' ORDER BY kind,id",
        "identities": "SELECT id,incarnation FROM job_identity WHERE id GLOB '{prefix}*' ORDER BY id",
        "pause": "SELECT cron,paused FROM cron_state WHERE cron GLOB '_crons/{prefix}*' ORDER BY cron",
        "volumes": """SELECT volume_id,app,state FROM volume_v2
                      WHERE app GLOB '{prefix}*' ORDER BY volume_id""",
        "requests": """SELECT request_id,op,current FROM volume_operation JOIN volume_v2 USING(volume_id)
                       WHERE app GLOB '{prefix}*' ORDER BY request_id""",
        "runs": """SELECT r.id, r.job, dispatched FROM run r LEFT JOIN run_trigger USING(id)
                   WHERE r.job GLOB '{prefix}*' ORDER BY id""",
        "allocations": """SELECT instance,machine,generation,state FROM allocation
                           WHERE instance GLOB '_crons/{prefix}*' OR instance GLOB '{prefix}*'
                           ORDER BY instance,generation""",
        "events": """SELECT seq, type FROM event
                     WHERE data LIKE '%{prefix}%' ORDER BY seq""",
    }
    return {node: {k: rows(node, q.format(prefix=prefix)) for k, q in tables.items()} for node in VOTERS}


def quiescent_snapshot(prefix):
    def same():
        snapshot = scoped_snapshot(prefix)
        if snapshot["m1"] == snapshot["m2"] == snapshot["m4"]:
            return snapshot

    return poll(same, 15)


def rejected(prefix, case, operation, status, message=None):
    before = quiescent_snapshot(prefix)
    actual, error, request = operation()
    after = quiescent_snapshot(prefix)
    changes = [table for table in before["m1"] if before["m1"][table] != after["m1"][table]]
    reason = error.get("error", {}).get("message") if isinstance(error, dict) else None
    emit(case, expected=status, actual=actual, api_request=request,
         error=code(error), reason=reason, changed_tables=changes, checked_voters=VOTERS)
    assert actual == status and not changes, (case, actual, status, changes)
    if message:
        assert message in reason, (case, reason)


def ok(response, case):
    status, result, request = response
    assert 200 <= status < 300, (case, status, code(result), request)
    return result


def app(name):
    return App(name, port=None, image=IMAGE, command=["sleep", "1800"],
               volumes={"/data": Volume("disk", type="persistent", size="128Mi")},
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")


def job(name, events, infrastructure=True, delay=1, **options):
    return Job(name, image=IMAGE, on=events, infrastructure=infrastructure, timeout="60s",
               reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s",
               command=["sleep", str(delay)], **options)


def dispatched(http, job, event):
    """Wait until the designated job has started an attempt for the event, before the request is answered.

    A request that is answered first makes the responder's run obsolete: the daemon skips it without an
    attempt, which is correct but would leave the helper's count of successful runs short."""
    def started():
        run = next((r for r in http.ok("GET", f"runs?job_id={job}")["items"]
                    if r["event_id"] == event["id"]), None)
        return run is not None and bool(run["attempts"])

    poll(started, 25)


def lifecycle_refusals(http, prefix, provider, volume, stage):
    assert http.ok("GET", f"volumes/{volume['volume_id']}") == volume
    for action, operation in [
        ("pause", lambda: http.call("POST", f"jobs/{provider}:pause")),
        ("remove", lambda: http.call("DELETE", f"jobs/{provider}")),
    ]:
        rejected(prefix, f"{stage}: {action} sole responder", operation, 409, "active responder")
    assert http.ok("GET", f"volumes/{volume['volume_id']}") == volume


def main():
    http = Http("m2")
    state = http.ok("GET", "cluster/status")
    assert state["quorum_available"] and len(state["voter_ids"]) == 3 and state["machine_count"] == 4
    assert not any(m["resources"]["responder_reserved"]["cpu"] for m in http.ok("GET", "machines")["items"])
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         voters=state["voter_ids"], cluster=state["id"])
    p = f"vrun4-{uuid4().hex[:8]}"
    disk = app(f"{p}-disk")
    driver = f"{p}-driver"
    observer = f"{p}-observe"
    secret_name = f"{p}-sign"
    hook_name = f"{p}-hook"
    racer_names = (f"{p}-racer-a", f"{p}-racer-b")
    provider = Device(p)
    machine = None
    volume = None
    external = f"fixture-{p}"
    all_ops = [f"volume.{op}" for op in OPS]
    with sdk() as client:
        client.secrets.set(secret_name, f"local-synthetic-signing-key-{uuid4().hex}")
    try:
        rejected(p, "no responder", lambda: deploy(http, disk), 409, "requires an active responder")
        observed = job(observer, ["volume.*"], infrastructure=False)
        rejected(p, "observer-only batch", lambda: deploy(http, disk, observed),
                 409, "requires an active responder")
        rejected(p, "incomplete coverage", lambda: deploy(http, disk, job(driver, all_ops[:-1])),
                 409, "volume.delete")
        for field, value in [("requires", {"test": "test"}), ("connects_to", [f"{p}-peer"]),
                             ("on", ["app.ready"])]:
            declaration = spec("job", job(driver, ["volume.*"]))
            declaration["spec"][field] = value
            rejected(p, f"infrastructure rejects {field}",
                     lambda: deploy(http, declaration), 400)

        gate = Barrier(2)

        def claim(node, name):
            gate.wait(timeout=3)
            return name, deploy(Http(node), job(name, ["capacity.needed"]))

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(claim, node, n) for node, n in zip(("m1", "m4"), racer_names)]
            replies = [future.result() for future in futures]
        assert sorted(reply[0] for _, reply in replies) == [200, 409], replies
        winners = [name for name, response in replies if response[0] == 200]
        for node in VOTERS:
            assert [name for name in racer_names if Http(node).call("GET", f"jobs/{name}")[0] == 200] == winners
        assert all(not Http(node).ok("GET", f"runs?job_id={n}")["items"] for n in racer_names for node in VOTERS)
        emit("duplicate claims raced across two controllers", contenders=[
            {"id": n, "status": reply[0], "error": code(reply[1]), "api_request": reply[2]} for n, reply in replies
        ], observed_winner=winners[0], dispatches=0)
        ok(http.call("DELETE", f"jobs/{winners[0]}"), "remove winning capacity claim")

        hook = Webhook(hook_name, url=f"https://{SUBNET}.30:8443/{p}", events=["volume.attach"],
                       secret=Secret(secret_name), infrastructure=True)
        rejected(p, "wildcard collision between job and webhook",
                 lambda: deploy(http, job(driver, ["volume.*"]), hook), 409, "both handle volume.attach")
        response = ok(deploy(http, job(driver, ["volume.*"], delay=5), observed, disk),
                      "same-batch responder and persistent app")
        _, create = open_operation(http, disk.id, "create")
        volume = create["volume_id"]
        machine = f"m{int(create['machine_id'])}"
        emit("same-batch designation committed", deployment=response["id"], volume=volume, driver=driver)
        for name in (driver, observer):
            poll(lambda: http.ok("GET", f"runs?job_id={name}&state=succeeded")["items"], 25)
        emit("observer and designated job delivered independently", volume=volume, responder=driver,
             observer=observer)
        lifecycle_refusals(http, p, driver, create, "outstanding create")
        device, _ = provider.allocate(machine)
        http.ok("POST", f"volumes/{create['request_id']}:done", {"external_id": external, "device": device})
        poll(lambda: containers(disk.id))
        attached = http.ok("GET", f"volumes/{volume}")
        assert attached["state"] == "available" and attached["machine_id"] == create["machine_id"]
        lifecycle_refusals(http, p, driver, attached, "live attached volume")
        change = ok(deploy(http, job(driver, all_ops, delay=2)), "coverage-preserving update")
        assert http.ok("GET", f"volumes/{volume}") == attached
        emit("coverage-preserving update retained live volume", deployment=change["id"], volume=volume)
        http.ok("DELETE", f"apps/{disk.id}")
        detach_event, detach = open_operation(http, disk.id, "detach")
        dispatched(http, driver, detach_event)
        provider.release(machine, volume)
        http.ok("POST", f"volumes/{detach['request_id']}:done", {})
        retained = http.ok("GET", f"volumes/{volume}")
        assert retained["state"] == "retained"
        for name in (driver, observer):
            poll(lambda: len(http.ok("GET", f"runs?job_id={name}&state=succeeded")["items"]) >= 2, 25)
        lifecycle_refusals(http, p, driver, retained, "retained volume")
        http.ok("DELETE", f"volumes/{volume}")
        delete_event, delete = open_operation(http, disk.id, "delete")
        dispatched(http, driver, delete_event)
        http.ok("POST", f"volumes/{delete['request_id']}:done", {})
        assert http.call("GET", f"volumes/{volume}")[0] == 404
        poll(lambda: not http.ok("GET", f"runs?job_id={observer}&state=pending")["items"]
             and not http.ok("GET", f"runs?job_id={observer}&state=running")["items"], 20)
        emit("volume lifecycle completed", volume=volume)
    finally:
        http.call("DELETE", f"apps/{disk.id}")
        if volume:
            current, entry, _ = http.call("GET", f"volumes/{volume}")
            if current == 200 and entry["state"] == "creating":
                http.call("POST", f"volumes/{entry['request_id']}:failed", {"message": "fixture cleanup"})
            if machine in provider.nodes:
                try:
                    _, detach = open_operation(http, disk.id, "detach")
                    provider.release(machine, volume)
                    http.ok("POST", f"volumes/{detach['request_id']}:done", {})
                except AssertionError:
                    pass
            current, entry, _ = http.call("GET", f"volumes/{volume}")
            if current == 200 and entry["state"] == "retained":
                http.ok("DELETE", f"volumes/{volume}")
                _, delete = open_operation(http, disk.id, "delete")
                http.ok("POST", f"volumes/{delete['request_id']}:done", {})
        if machine and machine not in provider.nodes:
            provider.remove_file(machine)
        pending = []
        for resource in [f"jobs/{name}" for name in (observer, driver, *racer_names)] + [
                f"webhooks/{hook_name}", f"secrets/{secret_name}"]:
            status, _, _ = http.call("DELETE", resource)
            if status not in (200, 204, 404):
                pending.append((resource, status))
        emit("cleanup", namespace=p, pending=pending)
        assert not pending, pending


if __name__ == "__main__":
    main()
