#!/usr/bin/env python3
"""Verify responder sizing across a live update while an old allocation is stopping."""

import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Volume

from callbacks import open_operation, poll, rows
from job_cleanup import remove_job
from v3_fixture import Http, IMAGE, VOTERS, WORK, emit, spec


MIB = 2 ** 20
HELD = ["sh", "-ec", "trap '' TERM; while :; do sleep 0.2; done"]


def deployment(http, kind, object_):
    return http.ok("POST", "deploy", {"resources": [spec(kind, object_)]})


def resources(http):
    return {m["id"]: m["resources"] for m in http.ok("GET", "machines")["items"]}


def events(http, name):
    return http.ok("GET", f"runs?job_id={name}")["items"]



def shared(name):
    return App(name, image=IMAGE, port=None, command=["sleep", "1800"], stop_timeout="1s",
               reserved_cpu=0.1, reserved_memory="32Mi",
               volumes={"/data": Volume("disk", type="shared", size="32Mi")})


def job(name, held):
    return Job(name, image=IMAGE, on=["volume.*"], infrastructure=True,
               reserved_cpu=0.1 if held else 0.05, reserved_memory="128Mi" if held else "64Mi",
               timeout="9s" if held else "45s", stop_timeout="25s" if held else "1s",
               command=HELD if held else ["sleep", "15"])


def main():
    http = Http("m2")
    cluster = http.ok("GET", "cluster/status")
    assert cluster["machine_count"] == 4 and len(cluster["voter_ids"]) == len(VOTERS)
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         voters=cluster["voter_ids"])
    name = f"vrun5-{uuid4().hex[:8]}-release"
    old_app, new_app = shared(f"{name}-old"), shared(f"{name}-new")
    baseline = resources(http)
    opened = {}
    try:
        http.ok("POST", "deploy", {"resources": [spec("job", job(name, True)), spec("app", old_app)]})
        _, opened[old_app.id] = open_operation(http, old_app.id, "create")
        previous = poll(lambda: next((r for r in events(http, name) if r["state"] == "running"), None))
        old = previous["id"]
        record = http.ok("GET", f"runs/{old}")["attempts"][0]
        assert record["state"] == "running" and record["attempt"] == 1
        previous_machine = record["machine_id"]
        instance = f"_crons/{name}.{old}/1"
        queries = (f"SELECT instance,machine,state,cpu_milli,memory_bytes FROM allocation "
                   f"WHERE instance='{instance}'")
        stopped = poll(lambda: next((r for r in rows("m2", queries) if r["state"] == "stopping"), None), 25)
        stop_time = time.monotonic()
        assert stopped["cpu_milli"] == 100 and stopped["memory_bytes"] == 128 * MIB
        http.ok("POST", f"volumes/{opened[old_app.id]['request_id']}:failed",
                {"message": "fixture marked old request obsolete"})
        deployment(http, "job", job(name, False))
        deployment(http, "app", new_app)
        _, opened[new_app.id] = open_operation(http, new_app.id, "create")
        fresh = poll(lambda: next((r for r in events(http, name) if r["id"] != old), None))
        status = http.ok("GET", f"runs/{fresh['id']}")
        still_stopped = rows("m2", queries)
        assert still_stopped == [stopped] and not status["attempts"], (still_stopped, status)
        retained = resources(http)
        for machine, resource in retained.items():
            qty = resource["responder_reserved"]
            used = resource["responder_allocated"]
            if machine in cluster["voter_ids"]:
                initial = baseline[machine]["responder_reserved"]
                assert qty["cpu"] == round(initial["cpu"] + 0.1, 3)
                assert qty["memory"] == initial["memory"] + 128 * MIB
                assert resource["allocatable"]["cpu"] == round(baseline[machine]["allocatable"]["cpu"] - 0.1, 3)
                assert resource["allocatable"]["memory"] == baseline[machine]["allocatable"]["memory"] - 128 * MIB
                if machine == previous_machine:
                    assert used["cpu"] >= 0.1 and used["memory"] >= 128 * MIB
        emit("old allocation retains responder pool across update", run=old, next_run=fresh["id"],
             old_request=opened[old_app.id]["request_id"], next_request=opened[new_app.id]["request_id"],
             elapsed_ms=round((time.monotonic() - stop_time) * 1000), held=stopped, resources=retained)
        poll(lambda: not rows("m2", queries), 45)
        new_attempts = poll(lambda: http.ok("GET", f"runs/{fresh['id']}")["attempts"], 25)
        after = resources(http)
        for machine in cluster["voter_ids"]:
            qty = after[machine]["responder_reserved"]
            initial = baseline[machine]["responder_reserved"]
            assert qty["cpu"] == round(initial["cpu"] + 0.05, 3)
            assert qty["memory"] == initial["memory"] + 64 * MIB
            assert after[machine]["allocatable"]["cpu"] == round(baseline[machine]["allocatable"]["cpu"] - 0.05, 3)
            assert after[machine]["allocatable"]["memory"] == baseline[machine]["allocatable"]["memory"] - 64 * MIB
        emit("release permits smaller responder attempt", old_run=old, new_run=fresh["id"],
             stop_to_release_ms=round((time.monotonic() - stop_time) * 1000),
             new_attempts=new_attempts, resources=after)
    finally:
        for app in (old_app, new_app):
            http.call("DELETE", f"apps/{app.id}")
            row = opened.get(app.id)
            if row:
                status, _, _ = http.call("GET", f"volumes/{row['volume_id']}")
                if status == 200:
                    http.call("POST", f"volumes/{row['request_id']}:failed", {"message": "fixture cleanup"})
                    poll(lambda: http.call("GET", f"volumes/{row['volume_id']}")[0] == 404)
        answer = remove_job(http, name)
        emit("cleanup", namespace=name, responder_removal=answer)


if __name__ == "__main__":
    main()
