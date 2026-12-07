#!/usr/bin/env python3
"""Direct API oracles for the follow-up daemon state, volume and edge contracts."""

import hashlib
import json
import time

from concurrency_live import emit
from followup_core import signature, wait
from followup_workloads import expect, main


def path(app, kind="pods", name="web"):
    return f"/v1/apps/{app}/{kind}/{name}"


def mounted(f, scope="pod", retain=True, **details):
    volume = {"name": "disk", "type": "persistent", "scope": scope, "size": "16Mi", "retain": retain, **details}
    pod = f.sleeping_pod(mounts=[{"volume": "disk", "path": "/fixture-data"}])
    return volume, pod


def in_container(f, row, *command):
    return f.cli(row["node"], "docker", "exec", row["container"], *command)


def mark(f, row):
    in_container(f, row, "sh", "-ec", "printf 'fixture-contents\\n' > /fixture-data/sentinel")
    return in_container(f, row, "sha256sum", "/fixture-data/sentinel").split()[0]


def current(f, app, pod="web"):
    return next(row for row in f.container_rows(app) if row["instance"].startswith(f"{app}/{pod}/"))


def wait_absent(f, app, seconds=38):
    return wait(lambda: f.container_rows(app), lambda rows: not rows, seconds)


def scope(f, app):
    volume, pod = mounted(f, "app")
    companion = {**pod, "name": "companion"}
    f.apply(app, [pod, companion], volumes=[volume])
    for selected in ("web", "companion"):
        f.ready(path(app, name=selected), 1)
    left = current(f, app)
    right = current(f, app, "companion")
    observed_left = mark(f, left)
    read = f.process(right["node"], "docker", "exec", right["container"], "sha256sum", "/fixture-data/sentinel")
    observed_right = read.stdout.split()[0] if not read.returncode else None
    expect(observed_right == (observed_left if left["node"] == right["node"] else None),
           {"left": left, "right": right, "right_hash": observed_right})
    return {"scope": "app", "driver": "local", "writer": left, "reader": right, "reader_sha256": observed_right}


def hostpath(f, app):
    location = f"/srv/{app}"
    for node in f.voters:
        f.cli(node, "mkdir", "-p", location + "/web/0")
    volume, pod = mounted(f, driver={"name": "hostpath", "path": location})
    f.apply(app, [pod], volumes=[volume])
    ready = f.ready(path(app), 1)
    row = current(f, app)
    digest = mark(f, row)
    host_file = f.cli(row["node"], "sha256sum", location + "/web/0/sentinel").split()[0]
    expect(digest == host_file, {"container_sha256": digest, "host_sha256": host_file})
    return {"host_path": location + "/web/0/sentinel", "sha256": digest, "ready": ready}


def retention(f, root):
    results = []
    for keep in (True, False):
        app = f"{root}-{'keep' if keep else 'purge'}"
        volume, pod = mounted(f, retain=keep)
        f.apply(app, [pod], volumes=[volume])
        f.ready(path(app), 1)
        before = current(f, app)
        digest = mark(f, before)
        f.cleanup(app, f.leader)
        wait_absent(f, app)
        f.apply(app, [pod], volumes=[volume])
        f.ready(path(app), 1)
        after = current(f, app)
        observed = f.process(after["node"], "docker", "exec", after["container"], "sha256sum", "/fixture-data/sentinel")
        emit(id="COR-090", stage="recreated", retain=keep, before=before, after=after,
             file_exit=observed.returncode, marker_sha256=observed.stdout.split()[0] if observed.stdout else None)
        if before["node"] != after["node"]:
            raise RuntimeError(f"placement changed host, so retention cannot be compared: {before}, {after}")
        expect((observed.returncode == 0) == keep and (not keep or observed.stdout.split()[0] == digest),
               {"retain": keep, "result": observed.stdout, "exit": observed.returncode})
        results.append({"retain": keep, "same_node": after["node"], "marker_present": observed.returncode == 0})
    return {"cases": results}


def resize(f, app):
    volume, pod = mounted(f)
    f.apply(app, [pod], volumes=[volume])
    f.ready(path(app), 1)
    before = current(f, app)
    digest = mark(f, before)
    endpoint = path(app, "volumes", "disk")
    old = f.api("GET", endpoint)
    f.api("POST", endpoint + ":resize", {"size": "24Mi"})
    new = f.api("GET", endpoint)
    after = current(f, app)
    expect(new["spec"]["size"] == "24Mi" and before == after and
           in_container(f, after, "sha256sum", "/fixture-data/sentinel").split()[0] == digest,
           {"old": old, "new": new, "before": before, "after": after})
    return {"prior_size": old["spec"]["size"], "current_size": new["spec"]["size"],
            "same_container": after, "sha256": digest}


def bound_volume_drain(f, app):
    volume, bound = mounted(f)
    node = f.voters[-1]
    machine = next(row for row in f.members if f.endpoint_for(row["id"]) == node)
    tag = f.tag
    bind = {"selector": {"labels": {"volume-fixture": tag}}}
    ordinary = f.sleeping_pod(2, name="stateless", placement=bind, lifecycle={"grace_period": "10s"})
    bound.update(placement=bind, lifecycle={"grace_period": "10s"})

    def label(row, value):
        f.cli(f.leader, "nca", "machine", "label", row["id"], value)

    try:
        label(machine, f"volume-fixture={tag}")
        f.apply(app, [bound, ordinary], volumes=[volume])
        for selected, number in (("web", 1), ("stateless", 2)):
            f.ready(path(app, name=selected), number, 45)
        before = current(f, app)
        digest = mark(f, before)
        assert before["node"] == node
        for row in f.members:
            if row["id"] != machine["id"]:
                label(row, f"volume-fixture={tag}")
        route = f"/v1/machines/{machine['id']}"
        f.api("POST", route + ":drain")
        for duration in range(13):
            current_state = current(f, app)
            homes = f.api("GET", route)
            expect(current_state == before and in_container(f, current_state, "sha256sum", "/fixture-data/sentinel").split()[0] == digest,
                   {"container": current_state, "machine": homes})
            if duration < 12:
                time.sleep(10)
        workers = f.api("GET", path(app, name="stateless") + "/instances")["items"]
        leave = f.request(f.leader, "POST", route + ":leave", {"force": False})
        keep = f.api("GET", route)
        expect(signature(leave) == (409, "conflict") and any(app in id for id in keep["instances"]),
               {"leave": signature(leave), "machine": keep})
        return {"stateful_host": keep, "container": before, "sha256": digest,
                "stateless": workers, "leave": signature(leave)}
    finally:
        f.request(f.leader, "POST", f"/v1/machines/{machine['id']}:uncordon")
        for row in f.members:
            label(row, "volume-fixture-")


def referenced(f, app):
    volume, pod = mounted(f)
    f.apply(app, [{**pod, "replicas": 0}], volumes=[volume])
    endpoint = path(app, "volumes", "disk")
    before = f.api("GET", endpoint)
    blocked = f.request(f.leader, "DELETE", endpoint)
    expect(signature(blocked) == (409, "conflict") and f.api("GET", endpoint) == before,
           {"reply": signature(blocked), "state": blocked.body})
    return {"blocked_referenced_volume": before, "reply": signature(blocked)}


def resize_impossible(f, app):
    volume, pod = mounted(f)
    f.apply(app, [pod], volumes=[volume])
    f.ready(path(app), 1)
    row = current(f, app)
    digest = mark(f, row)
    endpoint = path(app, "volumes", "disk")
    old = f.api("GET", endpoint)
    impossible = f.request(f.leader, "POST", endpoint + ":resize", {"size": "900Ti"})
    expect(impossible.status == 409 and f.api("GET", endpoint) == old and current(f, app) == row and
           in_container(f, row, "sha256sum", "/fixture-data/sentinel").split()[0] == digest,
           {"resize_reply": signature(impossible), "body": impossible.body})
    return {"attempted": "900Ti", "reply": signature(impossible), "unchanged_volume": old, "sha256": digest}


def zero(f, app):
    endpoint = path(app)
    f.apply(app, [f.sleeping_pod(2)])
    f.ready(endpoint, 2)
    before = f.container_rows(app)
    f.api("POST", endpoint + ":scale", {"replicas": 0})
    wait_absent(f, app)
    empty = f.api("GET", endpoint + "/instances")
    expect(not empty["items"], empty)
    f.api("POST", endpoint + ":scale", {"replicas": 2})
    f.ready(endpoint, 2)
    return {"before": before, "after_zero": empty, "after_restore": f.container_rows(app)}


def oversized(f, app):
    pod = f.sleeping_pod(resources={"cpu": 100000, "memory": "128Mi"})
    applied = f.apply(app, [pod])
    report = wait(lambda: f.api("GET", path(app) + "/instances")["items"], bool, 14)
    expect(report[0]["status"] == "Pending" and not f.container_rows(app), report)
    return {"accepted_revision": applied, "instances": report, "docker": []}


def distinct(f, app):
    pod = f.sleeping_pod(11, placement={"strategy": "spread", "distinct_machines": True})
    f.apply(app, [pod])
    report = wait(lambda: f.api("GET", path(app) + "/instances")["items"],
                  lambda rows: len(rows) == 11 and any(row["machine_id"] for row in rows), 30)
    placed = [row for row in report if row["machine_id"]]
    pending = [row for row in report if not row["machine_id"]]
    expect(len({row["machine_id"] for row in placed}) == len(placed) and all(row["status"] == "Pending" for row in pending), report)
    return {"placed": placed, "pending": pending, "eligible_machine_count": sum(r["status"] == "ready" for r in f.members)}


def repeated_scale(f, app):
    endpoint = path(app)
    f.apply(app, [f.sleeping_pod(2)])
    f.ready(endpoint, 2)
    before = f.api("GET", endpoint)
    ids = f.container_rows(app)
    version = f.status(f.leader)["revision"]
    outcomes = [f.api("POST", endpoint + ":scale", {"replicas": 2}, node=f.voters[i % 3]) for i in range(12)]
    after = f.api("GET", endpoint)
    expect(before == after and ids == f.container_rows(app) and version == f.status(f.leader)["revision"],
           {"before": before, "after": after, "results": outcomes})
    return {"requests": len(outcomes), "initial_and_final_pod": before, "container_ids": ids, "unchanged_revision": version}


def cell_create_delete(f, name):
    before = f.status(f.leader)
    f.cli(f.leader, "nca", "cell", "create", name)
    listed = json.loads(f.cli(f.leader, "nca", "--json", "cells", "list"))["items"]
    expect(any(row["spec"]["name"] == name for row in listed), listed)
    f.cli(f.leader, "nca", "cell", "delete", name)
    after = f.status(f.leader)
    found = f.request(f.leader, "GET", "/v1/cells/" + name)
    expect(after["voters"] == before["voters"] and after["leader"] == before["leader"] and found.status == 404,
           {"before": before, "after": after, "after_get": signature(found)})
    return {"listed": listed, "deleted_get": signature(found), "leader": after["leader"], "voters": after["voters"]}


def empty_cell(f, name):
    f.api("POST", "/v1/cells", {"name": name})
    try:
        report = f.api("GET", f"/v1/cells/{name}/status")
        expect(not report["machines"] and all(not any(report[field].values()) for field in
               ("capacity", "allocatable", "allocated", "available")), report)
        return report
    finally:
        f.api("DELETE", f"/v1/cells/{name}", statuses=(200, 204))


def idempotent_machine_state(f, name):
    target = next(row for row in f.members if row["voter"] and not row["instances"])
    endpoint = f"/v1/machines/{target['id']}"
    try:
        f.api("POST", endpoint + ":cordon")
        before = f.api("GET", endpoint)
        for _ in range(3):
            f.api("POST", endpoint + ":cordon")
        after = f.api("GET", endpoint)
        expect(after["state"] == "cordoned" and after["changed_at"] == before["changed_at"],
               {"first": before["changed_at"], "last": after["changed_at"]})
        return {"machine": target["id"], "repeats": 3, "unchanged_position": after["changed_at"]}
    finally:
        f.api("POST", endpoint + ":uncordon")


def long_log(f, app):
    size = 180000
    command = ["sh", "-ec", f"head -c {size} /dev/zero | tr '\\000' 'm'; printf '\\n'; exec sleep 900"]
    f.apply(app, [f.sleeping_pod(command=command)])
    f.ready(path(app), 1)
    reply = f.process(f.leader, "nca", "pod", "logs", f"{app}/web/0")
    expect(reply.returncode == 0 and reply.stdout == "m" * size + "\n",
           {"observed_length": len(reply.stdout), "exit": reply.returncode})
    return {"line_bytes": size, "sha256": hashlib.sha256(reply.stdout.encode()).hexdigest()}


CASES = {"COR-017": bound_volume_drain, "COR-087": scope, "COR-088": hostpath, "COR-090": retention,
         "COR-091": resize, "COR-121": cell_create_delete, "COR-122": empty_cell,
         "EDGE-016": referenced, "EDGE-018": zero, "EDGE-020": oversized, "EDGE-021": distinct,
         "EDGE-024": resize_impossible, "EDGE-032": long_log,
         "IDM-003": idempotent_machine_state, "IDM-008": repeated_scale}


if __name__ == "__main__":
    main(CASES)
