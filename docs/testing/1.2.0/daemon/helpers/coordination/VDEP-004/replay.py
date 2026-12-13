#!/usr/bin/env python3
"""Verify dropped-response replay, rollout identity, and image pin lifecycle."""

import argparse
import copy
import hashlib
import json
import random
import time
from uuid import uuid4

from nabedra_container_apps import App, Autoscale, Metric, Route

from v3_fixture import Http, IMAGE, MutableTag, VOTERS, code, emit, local, sdk, spec, start_fixture


def poll(read, seconds=45):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        try:
            result = read()
        except (OSError, AssertionError):
            result = None
        if result:
            return result
        time.sleep(0.2)
    raise AssertionError(f"condition did not settle in {seconds}s")


def rows(machine, sql):
    result = local(machine, "sqlite3", "-readonly", "-json", "/var/lib/nca/state.db", sql)
    return json.loads(result.stdout) if result.stdout else []


def leader(http):
    value = http.ok("GET", "cluster/status")["leader_id"]
    return f"m{int(value)}" if value else None


def saved_receipt(machine, key):
    matched = rows(machine, f"SELECT response FROM idempotency WHERE key = '{key}'")
    if not matched:
        return None
    return json.loads(matched[0]["response"])["Ok"]["deployment"]


def receipt_sha(receipt):
    return hashlib.sha256(json.dumps(receipt, sort_keys=True).encode()).hexdigest()


def durable_rollout(machine, name, revision):
    revision_rows = rows(machine, f"SELECT revision FROM revision_v2 WHERE resource_id = '{name}'")
    deployment_rows = rows(machine, f"SELECT seq, targets FROM deployment WHERE revision = {revision}")
    assert len(deployment_rows) == 1
    item, = deployment_rows
    target, = json.loads(item["targets"])
    assert target["app"] == name
    return revision_rows, f"d-{item['seq']}", target


def accepted(status, reply, request_id):
    assert status == 200, (status, code(reply), request_id)
    return reply


def seed_schedules(cluster, prefix, count):
    name = f"{prefix}-replay"
    initial = App(name, image=IMAGE, port=None, scale=1, command=["sleep", "1800"],
                  stop_timeout="1s", reserved_cpu=0.1, reserved_memory="32Mi")
    cluster.deploy(initial).wait_ready(timeout="45s")
    for seed in range(count):
        rng = random.Random(147233 + seed)
        old_leader = leader(Http("m2"))
        candidates = [node for node in VOTERS if node != old_leader]
        rng.shuffle(candidates)
        origin = Http(candidates[0])
        initial_status = origin.ok("GET", f"apps/{name}/status")
        before_revision = origin.ok("GET", "cluster/status")["revision"]
        before_rows = len(cluster.apps.history(name))
        declaration = initial.to_dict()
        declaration["command"] = ["sh", "-ec", "exec sleep 1800", f"seed-{seed}"]
        body = {"resources": [{"kind": "app", "spec": declaration}]}
        preview = origin.ok("POST", "deploy", {**body, "dry_run": True})
        body["review_token"] = preview["review_token"]
        key = f"{prefix}-{seed}"
        headers = {"Idempotency-Key": key}

        conn = origin.connection()
        try:
            first_request = origin.send(conn, "POST", "deploy", body, headers)
            original = poll(lambda: saved_receipt(old_leader, key), 12)
        finally:
            # The response is discarded after durable apply was observed, without
            # calling getresponse or consuming any of its bytes.
            conn.close()
        assert original["revision"] == before_revision + 1

        # Half the schedules really replace the leader before the retry.
        new_leader = old_leader
        stopped = seed % 2 == 1
        retry_node = candidates[1]
        retry = Http(retry_node)
        try:
            if stopped:
                local(old_leader, "systemctl", "stop", "nca")
                new_leader = poll(lambda: distinct_leader(retry, old_leader), 35)
                retry_node = next(node for node in candidates if node != new_leader)
                retry = Http(retry_node)

            # A different request key makes the same now-stale preview fail.
            stale_status, stale, stale_request = retry.call("POST", "deploy", body)
            assert stale_status == 409, ("stale preview", seed, stale_status, code(stale), stale_request)
            status, received, replay_request = retry.call("POST", "deploy", body, headers)
            replayed = accepted(status, received, replay_request)
            assert replayed == original, ("replayed receipt mismatch", seed)
            changed = copy.deepcopy(body)
            changed["resources"][0]["spec"]["command"].append("different-body")
            denial, changed_reply, changed_request = retry.call("POST", "deploy", changed, headers)
            assert denial == 409 and code(changed_reply) == "conflict", (
                "changed request", seed, denial, code(changed_reply), changed_request,
            )
            assert retry.ok("GET", "cluster/status")["revision"] == original["revision"]
            status = retry.ok("GET", f"apps/{name}/status")
            history, deployment_id, target = durable_rollout(new_leader, name, original["revision"])
            assert len(history) == before_rows + 1 and deployment_id == original["id"]
            assert status["generation"] == target["generation"] == initial_status["generation"] + 1
            emit("dropped reply replay", seed=147233 + seed, initial_request=first_request,
                 retry_request=replay_request, changed_request=changed_request, stale_request=stale_request,
                 revision=original["revision"], receipt=original["id"], receipt_sha256=receipt_sha(original),
                 revisions=len(history), generation=status["generation"], old_leader=old_leader,
                 new_leader=new_leader, retry_node=retry_node, changed_status=denial, stale_status=stale_status)
        finally:
            if stopped:
                local(old_leader, "systemctl", "start", "nca")
                poll(lambda: live(old_leader), 30)

        poll(lambda: rollout_ready(retry, original["id"]))
        for node in VOTERS:
            assert durable_rollout(node, name, original["revision"])[1] == original["id"]
    cluster.apps.remove(name)


def distinct_leader(http, old_leader):
    actual = leader(http)
    if actual and actual != old_leader and http.ok("GET", "cluster/status")["quorum_available"]:
        return actual
    return None


def live(machine):
    state = Http(machine).ok("GET", "cluster/status")
    return state["machine_count"] == 4 and len(state["voter_ids"]) == 3 and state["quorum_available"]


def rollout_ready(http, receipt):
    state = http.ok("GET", f"deployments/{receipt}")
    return state if state["state"] == "ready" else None


def phases(cluster, prefix):
    tag = MutableTag(f"{prefix}-pin")
    first_digest = tag.set(0)
    name = f"{prefix}-canon"
    app = App(
        name, image=tag.image,
        command=["httpd", "-f", "-p", "8080"], stop_timeout="1s",
        reserved_cpu=0.1, reserved_memory="32Mi", max_runtime="10m",
        routes=[Route(f"{prefix}.test", path="/b", https=False),
                Route(f"{prefix}.test", path="/a", https=False)],
        scale=Autoscale(
            min=1, max=2, rules=[Metric.custom("replay", target=1, source="external", max_age="10m")],
            scale_up_cooldown="1s", scale_down_cooldown="10m",
        ),
    )
    initial = cluster.deploy(app)
    initial.wait_ready(timeout="45s")
    cluster.apps.set_max_runtime(name, "11m")
    http = Http("m2")
    http.ok("POST", f"apps/{name}/metrics", {"name": "replay", "value": 2})

    def runtime():
        http.ok("GET", f"apps/{name}/status")
        return {
            "activation": rows("m2", f"SELECT * FROM app_activation WHERE app = '{name}'"),
            "clock": rows("m2", f"SELECT * FROM pod_scale_clock WHERE app = '{name}'"),
            "generation": rows("m2", f"SELECT generation FROM resource WHERE kind = 'pod' AND app = '{name}'"),
        }

    def scaled():
        state = runtime()
        if state["clock"] and cluster.apps.status(name).ready_pods == 2:
            return state
        return None

    until_scaled = poll(scaled, 75)
    assert until_scaled["activation"][0]["overridden"] == 1
    assert until_scaled["activation"][0]["started_at"] is not None
    second_digest = tag.set(1)
    assert second_digest != first_digest
    reads = tag.reads()
    equivalent = app.to_dict()
    equivalent["routes"].reverse()
    equivalent["max_cpu"] = equivalent["reserved_cpu"]
    equivalent["max_memory"] = equivalent["reserved_memory"]
    direct = {"resources": [{"kind": "app", "spec": equivalent}]}
    repeat = http.ok("POST", "deploy", direct)
    assert repeat["revision"] == initial.revision and repeat["action"] == "unchanged"
    assert runtime() == until_scaled and tag.reads() == reads
    assert len(cluster.apps.history(name)) == 1
    assert cluster.apps.history(name)[0].resolved_images[tag.image].endswith("@" + first_digest)
    emit("equivalent redeploy while ready", revision=repeat["revision"], clock=until_scaled["clock"],
         activation=until_scaled["activation"], generation=until_scaled["generation"], tag_reads=0,
         pin=first_digest)

    cluster.apps.stop(name)
    poll(lambda: cluster.apps.status(name).stopped and not cluster.apps.pods(name))
    suspended = runtime()
    receipt = http.ok("POST", "deploy", direct)
    assert receipt["revision"] == initial.revision and receipt["action"] == "unchanged"
    assert runtime() == suspended and cluster.apps.status(name).stopped
    emit("equivalent redeploy while stopped", revision=receipt["revision"], activation=suspended["activation"],
         clock=suspended["clock"], generation=suspended["generation"])

    refreshed = cluster.deploy(app, refresh_images=True)
    assert refreshed.revision == initial.revision + 1
    assert cluster.apps.history(name)[0].resolved_images[tag.image].endswith("@" + second_digest)
    new_reads = tag.reads()
    assert new_reads - reads == 1
    stale = {"If-Match": str(initial.revision)}
    for method, path, body in (
        ("POST", f"apps/{name}:rollback", {"revision": initial.revision}),
        ("DELETE", f"apps/{name}", None),
    ):
        status, response, request = http.call(method, path, body, stale)
        assert status == 409 and code(response) == "conflict", (method, status, code(response), request)
        assert http.ok("GET", f"apps/{name}")["version"] == refreshed.revision
        emit("stale version control", method=method, status=status, request_id=request)
    rollback = cluster.apps.rollback(name, initial.revision, if_version=refreshed.revision)
    assert tag.reads() == new_reads and rollback.revision == refreshed.revision + 1
    history = cluster.apps.history(name)
    assert [entry.resolved_images[tag.image].rsplit("@", 1)[1] for entry in history] == [
        first_digest, second_digest, first_digest,
    ]
    emit("refresh and rollback", history=[entry.id for entry in history], initial=first_digest,
         refreshed=second_digest, rollback=first_digest, refresh_reads=1, rollback_reads=0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedules", type=int, default=20, choices=range(21))
    parser.add_argument("--skip-pin-lifecycle", action="store_true")
    args = parser.parse_args()
    start_fixture()
    prefix = f"replay-{uuid4().hex[:8]}"
    with sdk() as cluster:
        try:
            if args.schedules:
                seed_schedules(cluster, prefix, args.schedules)
            if not args.skip_pin_lifecycle:
                phases(cluster, prefix)
        finally:
            for name in (f"{prefix}-replay", f"{prefix}-canon"):
                cluster.apps.remove(name)


if __name__ == "__main__":
    main()
