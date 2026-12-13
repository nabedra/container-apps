#!/usr/bin/env python3
"""Verify reviewed commits and rejected changes on a dedicated local fixture."""

import base64
import copy
from dataclasses import asdict
import json
import os
from pathlib import Path
from uuid import uuid4

from nabedra_container_apps import App, Job, Route, Secret

from v3_fixture import (
    Http, IMAGE, MutableTag, code, emit, equal, follower, key_for, local, sdk, snapshot,
    spec, start_fixture,
)


def refuse(http, body, status, case):
    observed, reply, request = http.call("POST", "deploy", body)
    assert observed == status, (case, "expected", status, "observed", observed, code(reply), request)
    return {"status": observed, "code": code(reply), "request_id": request}


def assert_redacted(rendered, values):
    for value in values:
        encoded = value.encode()
        for representation in (value, json.dumps(value, ensure_ascii=True)[1:-1],
                               base64.b64encode(encoded).decode(), base64.urlsafe_b64encode(encoded).decode()):
            assert representation not in rendered, "preview/receipt contained a redaction canary"


def main():
    start_fixture()
    prefix = f"review-{uuid4().hex[:8]}"
    tag = MutableTag(prefix)
    first_digest = tag.set(0)
    secret_name = f"{prefix}-key"
    secret_value = f'k"{uuid4().hex}\\é'
    file_value = f'f"{uuid4().hex}\\é'
    old_target = App(f"{prefix}-target", image=IMAGE, scale=0)
    unrelated = App(f"{prefix}-unrelated", image=IMAGE, scale=0)
    proposed = f"{prefix}-new"
    job = Job(f"{prefix}-job", image=IMAGE, command=["true"])
    route = Route(f"{prefix}.test", path="/review", https=False)
    candidate = App(
        proposed, image=tag.image, scale=0, routes=[route], connects_to=[old_target.id],
        env={"TEST_KEY": Secret(secret_name)}, files={"/test/nca-fixture.txt": file_value},
    )
    sideline = App(f"{prefix}-claim", image=IMAGE, scale=0, routes=[route])
    names = (candidate.id, old_target.id, unrelated.id, sideline.id)
    actor_ids = []
    route_node = follower()
    with sdk(route_node) as cluster:
        try:
            cluster.secrets.set(secret_name, secret_value)
            cluster.deploy(old_target, unrelated)
            before = snapshot(cluster, names)
            before_reads = tag.reads()
            review = cluster.deploy(candidate, job, dry_run=True)
            equal(before, snapshot(cluster, names), "preview")
            preview_reads = tag.reads() - before_reads
            assert preview_reads > 0, "counting registry did not observe preview lookup"
            changes = [asdict(change) for change in review.changes]
            assert_redacted(json.dumps(changes, ensure_ascii=True), (secret_value, file_value))
            assert_redacted(repr(review), (secret_value, file_value, review.review_token))
            assert "[redacted]" in json.dumps(changes)
            pin = review.resolved_images[f"app/{proposed}"][tag.image]
            assert pin.endswith("@" + first_digest)
            moved = tag.set(1)
            assert moved != first_digest
            cluster.deploy(App(unrelated.id, image=IMAGE, scale=0, command=["true"]))
            before_commit = tag.reads()
            receipt = cluster.deploy(review)
            assert tag.reads() == before_commit, "reviewed commit re-resolved the tag"
            assert cluster.apps.history(proposed)[0].resolved_images[tag.image] == pin
            assert cluster.apps.get(proposed) == candidate and cluster.jobs.get(job.id) == job
            assert_redacted(json.dumps([asdict(change) for change in receipt.changes]), (secret_value, file_value))
            emit("dry-run snapshot and pinned commit", endpoint=route_node, preview_reads=preview_reads,
                 commit_reads=0, events=len(before["events"]), revision=receipt.revision,
                 original=first_digest, moved=moved, pinned=pin, redacted_changes=changes)
            cluster.jobs.remove(job.id)
            cluster.apps.remove(proposed)

            pending_target = old_target.to_dict()
            pending_target["command"] = ["true", "reviewed"]
            pending = {"resources": [
                {"kind": "app", "spec": pending_target}, spec("app", candidate), spec("job", job),
            ]}

            def preview(body=pending, caller=Http(route_node)):
                seen = caller.ok("POST", "deploy", {**body, "dry_run": True})
                return {**body, "review_token": seen["review_token"]}

            def reject(case, body, status=409, caller=Http(route_node)):
                unchanged = snapshot(cluster, names)
                response = refuse(caller, body, status, case)
                equal(unchanged, snapshot(cluster, names), case)
                emit("review refused", case=case, revision=unchanged["status"]["revision"], **response)

            for case in ("target edit", "target delete and recreate", "secret rotation",
                         "route claim", "new name creation", "new name create and delete"):
                body = preview()
                if case == "target edit":
                    cluster.deploy(App(old_target.id, image=IMAGE, scale=0, command=["true", "concurrent"]))
                elif case == "target delete and recreate":
                    cluster.apps.remove(old_target.id)
                    cluster.deploy(old_target)
                elif case == "secret rotation":
                    cluster.secrets.set(secret_name, f"rotated-{uuid4().hex}")
                elif case == "route claim":
                    cluster.deploy(sideline)
                else:
                    cluster.deploy(App(proposed, image=IMAGE, scale=0, command=["true", "other"]))
                    if case == "new name create and delete":
                        cluster.apps.remove(proposed)
                reject(case, body)
                if case == "route claim":
                    cluster.apps.remove(sideline.id)
                elif case == "new name creation":
                    cluster.apps.remove(proposed)

            reviewed = preview()
            changed_body = copy.deepcopy(reviewed)
            changed_body["resources"][1]["spec"]["command"] = ["true", "tampered"]
            reject("changed declaration", changed_body)
            reject("changed refresh option", {**reviewed, "refresh_images": True})
            reject("changed adoption list", {**reviewed, "adopt": ["v-00000000"]})
            damaged = reviewed["review_token"]
            replacement = "A" if damaged[5] != "A" else "B"
            reject("changed review token", {**reviewed, "review_token": damaged[:5] + replacement + damaged[6:]})
            alternate = cluster.tokens.create(scope="admin", expires_in="10m")
            actor_ids.append(alternate.id)
            reject("different caller", reviewed, caller=Http(route_node, alternate.value))
            revoked_review = preview(caller=Http(route_node, alternate.value))
            cluster.tokens.revoke(alternate.id)
            reject("revoked caller", revoked_review, status=401, caller=Http(route_node, alternate.value))

            if os.environ.get("CHECK_FOREIGN_REVIEW") == "1":
                foreign = Http("m2", key_for(Path("/tmp/nca-v3check")), "172.31.238")
                start = foreign.ok("GET", "cluster/status")
                assert start["id"] != Http(route_node).ok("GET", "cluster/status")["id"]
                result = refuse(foreign, reviewed, 409, "foreign cluster")
                end = foreign.ok("GET", "cluster/status")
                assert (end["revision"], end["app_count"]) == (start["revision"], start["app_count"])
                emit("review refused", case="foreign cluster", **result)

            fresh = Http(route_node).ok("POST", "deploy", preview())
            assert cluster.apps.get(proposed) == candidate and cluster.jobs.get(job.id) == job
            assert cluster.apps.history(proposed)[0].resolved_images[tag.image].endswith("@" + moved)
            emit("fresh review control", revision=fresh["revision"], receipt=fresh["id"], pin=moved)

            body = json.dumps({"resources": [spec("app", unrelated)]}).encode()
            command = ["nca", "--context", "local", "--json", "deploy", "-f", "/dev/stdin"]
            cli_preview = local(route_node, *command, "--dry-run", data=body)
            reviewed_cli = json.loads(cli_preview.stdout)
            committed_cli = local(route_node, *command, "--review-token", reviewed_cli["review_token"], data=body)
            cli = json.loads(committed_cli.stdout)
            assert cluster.apps.get(unrelated.id) == unrelated
            emit("CLI reviewed commit control", action=cli["action"], revision=cli["revision"], receipt=cli["id"])
        finally:
            cluster.jobs.remove(job.id)
            for name in names:
                cluster.apps.remove(name)
            cluster.secrets.remove(secret_name)
            for actor in actor_ids:
                cluster.tokens.revoke(actor)


if __name__ == "__main__":
    main()
