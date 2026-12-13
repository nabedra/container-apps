#!/usr/bin/env python3
"""Verify responder pre-pull recovery, join sizing, and occupied capacity."""

import json
from pathlib import Path
import re
import subprocess
from uuid import uuid4

from nabedra_container_apps import App, Job

from callbacks import poll
from job_cleanup import remove_job
from v3_fixture import FIXTURE, Http, IMAGE, MutableTag, REGISTRY, SUBNET, VOTERS, WORK, code, emit, local, spec


NODE = "m5"
ADDRESS = f"{SUBNET}.15:7400"
MIB = 2 ** 20


def outer(*args, check=True):
    return subprocess.run(["docker", *args], capture_output=True, check=check, timeout=60)


def cached(node, image):
    return local(node, "docker", "image", "inspect", image, check=False).returncode == 0


def inventories(http):
    return http.ok("GET", "machines")["items"]


def newcomer(http):
    return next((m for m in inventories(http) if m["address"] == ADDRESS), None)


def job(name, image, cpu=0.1):
    return Job(name, image=image, on=["machine.idle", "capacity.needed", "volume.*"],
               infrastructure=True, reserved_cpu=cpu, reserved_memory="128Mi",
               command=["sleep", "2"], stop_timeout="1s", timeout="20s")


def join(invites, *args):
    invite = local("m2", "nca", "--json", "machine", "invite", "--role", "controller")
    invite_info = json.loads(invite.stdout)
    invites.append(invite_info["id"])
    token = invite_info["value"]
    return local(NODE, "nca", "--json", "join", "--peer", f"{SUBNET}.12:7400",
                 "--token-stdin", "--advertise", ADDRESS, *args, data=f"{token}\n".encode(), check=False)


def registry_requests(digest):
    output = outer("logs", f"{FIXTURE}-registry")
    needle = f'"GET /v2/live/busybox/manifests/{digest} HTTP/1.1" 200 '.encode()
    return {
        node: sum(line.startswith(f"{SUBNET}.{10 + int(node[1:])} ".encode()) and needle in line
                  for line in (output.stdout + output.stderr).splitlines())
        for node in (*VOTERS, NODE)
    }


def main():
    assert FIXTURE == "nca-v3check" and SUBNET == "172.31.238"
    http = Http("m2")
    original = inventories(http)
    assert len(original) == 4 and newcomer(http) is None
    for machine in original:
        assert machine["state"] == "active" and machine["resources"]["responder_reserved"]["cpu"] == 0
    emit("fixture", sha256=(WORK / "candidate.sha256").read_text().split()[0],
         voters=http.ok("GET", "cluster/status")["voter_ids"])
    name = f"vrun5-{uuid4().hex[:8]}-pull"
    filler = f"{name}-fill"
    tag = MutableTag(name)
    candidate = tag.set(7 + int(name[6:10], 16))
    digest_image = f"{REGISTRY}/live/busybox@{candidate}"
    assert not any(cached(node, digest_image) for node in VOTERS)
    body = {"resources": [spec("job", job(name, tag.image))]}
    preview = http.ok("POST", "deploy", {**body, "dry_run": True})
    pattern = f"{FIXTURE}-{NODE}"
    assert outer("container", "inspect", pattern, check=False).returncode != 0
    assert outer("volume", "inspect", f"{pattern}-docker", check=False).returncode != 0
    owns_controller = False
    invites = []
    try:
        outer("stop", "-t", "2", f"{FIXTURE}-registry")
        try:
            http.ok("POST", "deploy", {**body, "review_token": preview["review_token"]})

            def warnings():
                warning_by_node = {}
                for node in VOTERS:
                    value = local(node, "journalctl", "-u", "nca", "-g", "responder image pre-pull failed",
                                  "--no-pager", "-o", "cat", check=False).stdout.decode()
                    clean = re.sub(r"\x1b\[[0-9;]*m", "", value)
                    for line in clean.splitlines():
                        error_code = re.search(r"\bcode=(\w+)", line)
                        if candidate in line and error_code:
                            warning_by_node[node] = {
                                "message": "responder image pre-pull failed; retrying in 30s",
                                "code": error_code[1],
                            }
                if len(warning_by_node) == len(VOTERS):
                    return warning_by_node

            warnings_by_node = poll(warnings, 45)
            assert not any(cached(node, digest_image) for node in VOTERS)
            emit("pre-pull errors visible", warnings=warnings_by_node, digest=candidate)
        finally:
            outer("start", f"{FIXTURE}-registry")
        poll(lambda: all(cached(node, digest_image) for node in VOTERS), 65)
        recovered = registry_requests(candidate)
        assert all(recovered[node] >= 1 for node in VOTERS) and recovered[NODE] == 0
        emit("pre-pull recovered after registry restart", digest=candidate, successful_digest_gets=recovered)

        owns_controller = True
        subprocess.run(["bash", Path(__file__).with_name("prepare-m5.sh")], check=True, timeout=150)
        assert not cached(NODE, digest_image)
        too_small = join(invites, "--reserve-cpu", "1.8")
        error = re.search(rb"controller (\d+) needs (\d+) more millicores and (\d+) more memory bytes",
                          too_small.stdout + too_small.stderr)
        assert too_small.returncode != 0 and error and int(error[2]) == 100
        assert newcomer(http) is None
        emit("undersized controller join denied with shortfall", status=too_small.returncode,
             cpu_shortfall_millicores=int(error[2]), memory_shortfall_bytes=int(error[3]),
             registration_committed=False)
        joined = join(invites)
        assert joined.returncode == 0, "ordinary controller join failed"
        added = poll(lambda: (m if (m := newcomer(http)) and m["state"] == "active" else None), 90)
        assert added["role"] == "controller"
        assert added["resources"]["responder_reserved"]["cpu"] == 0.3
        assert added["resources"]["responder_reserved"]["memory"] == 384 * MIB
        poll(lambda: cached(NODE, digest_image), 45)
        warmed = registry_requests(candidate)
        assert warmed[NODE] == 1
        emit("later joining controller pre-pulled pinned digest", machine=added["id"], digest=candidate,
             digest_gets=warmed[NODE], resources=added["resources"])

        taken = next(m for m in original if int(m["id"]) == 1)
        target = taken["id"]
        http.ok("POST", f"machines/{target}:label", {"labels": {name: "only"}})
        allocation = next(m["resources"]["allocatable"] for m in inventories(http) if m["id"] == target)
        ordinary = App(filler, image=IMAGE, port=None, command=["sleep", "600"], stop_timeout="1s",
                       reserved_cpu=allocation["cpu"], reserved_memory=allocation["memory"],
                       requires={name: "only"})
        http.ok("POST", "deploy", {"resources": [spec("app", ordinary)]})
        poll(lambda: next(m["resources"]["available"]["cpu"] for m in inventories(http)
                          if m["id"] == target) == 0)
        before = http.ok("GET", f"jobs/{name}")
        status, reply, api_request = http.call("POST", "deploy", {
            "resources": [spec("job", job(name, tag.image, cpu=0.12))],
        })
        assert status == 409 and code(reply) == "conflict"
        assert f"controller {target} needs 60 more millicores" in reply["error"]["message"]
        assert http.ok("GET", f"jobs/{name}") == before
        emit("occupied controller rejected reservation increase", status=status,
             reason=reply["error"]["message"], api_request=api_request, unchanged=True)
    finally:
        http.call("DELETE", f"apps/{filler}")
        http.call("POST", "machines/0000000000000001:label", {"labels": {name: None}})
        status = remove_job(http, name)
        if owns_controller:
            member = newcomer(http)
            if member:
                # The temporary controller accepts no workload from this helper.
                departed = local(NODE, "nca", "--json", "machine", "leave", check=False)
                assert departed.returncode == 0, "temporary controller failed graceful leave"
                poll(lambda: newcomer(http) is None, 90)
            outer("rm", "-f", f"{FIXTURE}-{NODE}", check=False)
            outer("volume", "rm", f"{FIXTURE}-{NODE}-docker", check=False)
            assert outer("container", "inspect", pattern, check=False).returncode != 0
            assert outer("volume", "inspect", f"{pattern}-docker", check=False).returncode != 0
        for token_id in invites:
            assert http.call("DELETE", f"tokens/{token_id}")[0] in (200, 204, 404)
        assert len(inventories(http)) == 4
        emit("cleanup", namespace=name, responder_removal=status, machines=4, join_tokens_revoked=len(invites))


if __name__ == "__main__":
    main()
