#!/usr/bin/env python3
"""Verify the patched candidate's scoping of a saved successful deploy receipt."""

import argparse
import hashlib
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from nabedra_container_apps import App

from protected import check_keys, state_digest
from v3_fixture import Http, IMAGE, WORK, code, emit, follower, sdk, spec, start_fixture


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--patched-sha256", required=True)
    parser.add_argument("--replace-with", type=Path)
    args = parser.parse_args()
    installed = (WORK / "candidate.sha256").read_text().split()[0]
    original = "466ea21743af236a1ee13aad8e46bb7ce06692f65268eb3aff90439f4f2fde10"
    assert args.patched_sha256 != original, "select a patched candidate"
    if args.replace_with:
        with args.replace_with.open("rb") as binary:
            assert args.patched_sha256 == hashlib.file_digest(binary, "sha256").hexdigest()
    else:
        assert args.patched_sha256 == installed

    start_fixture()
    node = follower()
    admin = Http(node)
    name = f"auth-replay-{uuid4().hex[:8]}"
    first = App(name, image=IMAGE, scale=0)
    changed = App(name, image=IMAGE, scale=0, command=["true"])
    tokens = []
    with sdk(node) as cluster:
        try:
            cluster.deploy(first)
            ci = cluster.tokens.create(scope="deploy", expires_in="10m", workloads=[f"app/{name}"])
            tokens.append(ci.id)
            reader = Http(node, ci.value)
            body = {"resources": [spec("app", changed)]}
            preview = reader.ok("POST", "deploy", {**body, "dry_run": True})
            body["review_token"] = preview["review_token"]
            headers = {"Idempotency-Key": f"{name}-commit"}
            receipt = reader.ok("POST", "deploy", body, headers)
            stale, _, request_id = reader.call("POST", "deploy", body)
            assert stale == 409, (stale, request_id)
            if args.replace_with:
                status, response, request_id = reader.call("POST", "deploy", body, headers)
                assert status == 200 and response == receipt, (status, code(response), request_id)
                emit("authorized saved receipt before replacement", prior_sha256=installed, receipt=receipt["id"],
                     status=status, stale_preview_status=stale, request_id=request_id, endpoint=node)
                helper = Path(__file__).resolve().parents[2] / "shared" / "live.sh"
                subprocess.run(
                    ["bash", str(helper), "replace-binary"],
                    env={**os.environ, "NCA_BIN": str(args.replace_with)},
                    check=True, capture_output=True, timeout=360,
                )
                assert args.patched_sha256 == (WORK / "candidate.sha256").read_text().split()[0]
                start_fixture()

            before = state_digest(admin, node)
            replay, response, request_id = reader.call("POST", "deploy", body, headers)
            assert replay == 200 and response == receipt, (replay, code(response), request_id)
            assert state_digest(admin, node) == before
            emit("authorized saved receipt", revision=receipt["revision"], receipt=receipt["id"],
                 status=replay, stale_preview_status=stale, request_id=request_id, endpoint=node)

            cluster.apps.remove(name)
            cluster.deploy(first)
            before = state_digest(admin, node)
            denied, refusal, request_id = reader.call("POST", "deploy", body, headers)
            assert denied == 403 and code(refusal) == "forbidden", (denied, code(refusal), request_id)
            check_keys(refusal, (ci.value, admin.key))
            assert state_digest(admin, node) == before
            emit("recreated incarnation saved receipt refusal", status=denied, request_id=request_id,
                 state_unchanged=True, endpoint=node)

            cluster.tokens.revoke(ci.id)
            before = state_digest(admin, node)
            revoked, refusal, request_id = reader.call("POST", "deploy", body, headers)
            assert revoked == 401 and code(refusal) == "unauthenticated", (revoked, code(refusal), request_id)
            check_keys(refusal, (ci.value, admin.key))
            assert state_digest(admin, node) == before
            emit("revoked caller saved receipt refusal", status=revoked, request_id=request_id,
                 state_unchanged=True, endpoint=node)
        finally:
            cluster.apps.remove(name)
            for token in tokens:
                cluster.tokens.revoke(token)


if __name__ == "__main__":
    main()
