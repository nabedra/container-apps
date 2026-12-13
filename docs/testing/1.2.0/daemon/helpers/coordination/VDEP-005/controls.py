#!/usr/bin/env python3
"""VDEP-005 controls: the successful writes of each role that `matrix.py` can only probe without effect.

Every step is a request that an allowed caller must be able to make, with the durable state compared before
and after (a write must change it, a read must not).  Admin writes cover each mutating v3 route that has an
object to act on; the deploy key commits an allowed image update through a leader and through a follower and
reads its readiness; the infrastructure key issues and confirms a worker invite, then drains and removes the
fixture's worker (so this runs last and leaves the fixture without its worker).

Not reachable on this fixture: `POST /v3/volumes/{id}:done|failed` (needs a pending provider request) and the
removal of a second worker or a voter.
"""

import argparse
import json
import time
from uuid import uuid4

from nabedra_container_apps import App, Job, Price, PriceSheet, Secret, Volume, Webhook
from nabedra_container_apps.errors import ContainerAppsError

import matrix
from protected import check_keys
from run_with_prefix import start_fixture
from v3_fixture import IMAGE, MutableTag, VOTERS, code, emit, follower, key_for, sdk, spec


def drain_and_remove(infra, admin):
    before = matrix.table_digests(admin)
    status, drain, rid = infra.call("POST", "machines/0000000000000003:drain", {})
    emit("infrastructure drain", status=status, state=(drain or {}).get("state"), request_id=rid)
    assert status == 202, (status, code(drain))
    for _ in range(120):
        status, drain, rid = infra.call("GET", "machines/0000000000000003/drain")
        if drain and drain.get("state") in ("completed", "failed"):
            break
        time.sleep(2)
    emit("infrastructure drain finished", status=status, state=(drain or {}).get("state"), request_id=rid)
    assert drain["state"] == "completed", drain
    status, removed, rid = infra.call("DELETE", "machines/0000000000000003")
    emit("infrastructure removal", status=status, removed=(removed or {}).get("removed"), request_id=rid)
    assert status == 200 and removed["removed"] is True
    after = matrix.table_digests(admin)
    emit("infrastructure removal changed state", changed=sorted(t for t in before if before[t] != after[t]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--keep-worker", action="store_true", help="skip the drain and removal of the worker (development)")
    args = parser.parse_args()
    start_fixture()
    node = follower()
    leader_node = next(m for m in VOTERS if m != node)
    admin = matrix.Caller(node, key_for(), key_for())
    admin_leader = matrix.Caller(leader_node, key_for(), key_for())
    prefix = f"ctl-{uuid4().hex[:8]}"
    secret_name, secret_value, password = f"{prefix}-secret", uuid4().hex, uuid4().hex
    registry = f"{prefix}.test"
    canaries = [key_for(), secret_value, password]
    outcomes = []
    issued = []

    def step(name, route, call, *, writes=True, ok=(200, 201, 202), keep=False):
        """call() returns (status, reply) for HTTP or any object for the SDK (raising on an error)."""
        before = matrix.table_digests(admin)
        try:
            result = call()
            if isinstance(result, tuple) and len(result) == 3 and isinstance(result[0], int):
                status, reply, request_id = result
            else:
                status, reply, request_id = 200, result, None
            error = None
        except ContainerAppsError as failure:
            status, reply, request_id, error = failure.status or 0, None, failure.request_id, failure.code
        except AssertionError as failure:
            status, reply, request_id, error = 0, None, None, f"assertion: {failure}"
        after = matrix.table_digests(admin)
        changed = sorted(t for t in before if before[t] != after[t] and t != "idempotency")
        if isinstance(reply, (dict, list)) and not keep:
            check_keys(reply, canaries)
        good = status in ok and error is None and (bool(changed) if writes else not changed)
        emit("admin control" if route[0] != "~" else "control", name=name, route=route, status=status, error=error,
             state_changed=bool(changed), changed_tables=changed, expected_change=writes, request_id=request_id, ok=good)
        outcomes.append((name, good))
        return reply

    with sdk(node) as cluster:
        try:
            # ---- admin writes ----
            step("secret put (HTTP)", "PUT /v3/secrets/{}", lambda: admin.call("PUT", f"secrets/{secret_name}", {"value": secret_value}))
            step("secret put again, identical value", "PUT /v3/secrets/{}", lambda: admin.call(
                "PUT", f"secrets/{secret_name}", {"value": secret_value}), writes=False)
            step("secret put (SDK)", "PUT /v3/secrets/{}", lambda: cluster.secrets.set(f"{secret_name}-b", "second " + secret_value))
            step("registry put", "PUT /v3/registries/{}", lambda: admin.call(
                "PUT", f"registries/{registry}", {"username": "fixture", "password": password}))
            step("registry test", "POST /v3/registries/{}:test", lambda: admin.call("POST", f"registries/{registry}:test", {}),
                 writes=False, ok=(200, 502, 503, 504))
            app = App(f"{prefix}-app", image=IMAGE, scale=0, env={"BOUND": Secret(secret_name)})
            job = Job(f"{prefix}-job", image=IMAGE, command=["true"], reserved_cpu=0.1, reserved_memory="32Mi")
            slow = Job(f"{prefix}-slow", image=IMAGE, command=["sleep", "120"], reserved_cpu=0.1, reserved_memory="32Mi")
            cron = Job(f"{prefix}-cron", image=IMAGE, command=["true"], schedule="12h", reserved_cpu=0.1, reserved_memory="32Mi")
            hook = Webhook(f"{prefix}-hook", url="https://webhook.invalid/deploy", events=["run.failed"], secret=Secret(secret_name))
            sheet = PriceSheet(rules=[Price(cpu_core_hour="0.05")])
            first = step("deploy commit of an app, jobs, webhook and price sheet", "POST /v3/deploy",
                         lambda: cluster.deploy(app, job, slow, cron, hook, sheet), keep=True)
            step("deployment read", "GET /v3/deployments/{}", lambda: admin.call("GET", f"deployments/{first.id}"), writes=False)
            changed_app = App(app.id, image=IMAGE, scale=0, env={"BOUND": Secret(secret_name), "LITERAL": "v2"})
            step("deploy preview", "POST /v3/deploy", lambda: admin.call("POST", "deploy", {
                "dry_run": True, "resources": [spec("app", changed_app)]}), writes=False)
            step("deploy commit of a changed app (leader)", "POST /v3/deploy", lambda: admin_leader.call(
                "POST", "deploy", {"resources": [spec("app", changed_app)]}))
            step("app stop", "POST /v3/apps/{}:stop", lambda: admin.call("POST", f"apps/{app.id}:stop", {}))
            step("app start", "POST /v3/apps/{}:start", lambda: admin.call("POST", f"apps/{app.id}:start", {}))
            step("app restart", "POST /v3/apps/{}:restart", lambda: admin.call("POST", f"apps/{app.id}:restart", {}))
            history = admin.ok("GET", f"apps/{app.id}/history")["items"]
            oldest = min(item["id"] for item in history)
            step("app rollback", "POST /v3/apps/{}:rollback", lambda: admin.call("POST", f"apps/{app.id}:rollback", {"revision": oldest}))
            step("app set-max-runtime", "POST /v3/apps/{}:set-max-runtime", lambda: admin.call(
                "POST", f"apps/{app.id}:set-max-runtime", {"max_runtime": 3_600_000}))
            step("app clear max runtime", "POST /v3/apps/{}:set-max-runtime", lambda: admin.call(
                "POST", f"apps/{app.id}:set-max-runtime", {"max_runtime": None}))
            step("app metric push", "POST /v3/apps/{}/metrics", lambda: admin.call(
                "POST", f"apps/{app.id}/metrics", {"name": "p005_probe", "value": 1.0}), writes=False, ok=(200, 202, 204, 400, 409))
            run = step("job trigger", "POST /v3/jobs/{}/runs", lambda: admin.call("POST", f"jobs/{job.id}/runs", {}))
            slow_run = step("slow job trigger", "POST /v3/jobs/{}/runs", lambda: admin.call("POST", f"jobs/{slow.id}/runs", {}))
            for _ in range(60):
                state = admin.ok("GET", f"runs/{slow_run['id']}")["state"]
                if state in ("running", "pending"):
                    break
                time.sleep(1)
            step("run cancel", "POST /v3/runs/{}:cancel", lambda: admin.call("POST", f"runs/{slow_run['id']}:cancel", {}))
            step("job pause", "POST /v3/jobs/{}:pause", lambda: admin.call("POST", f"jobs/{cron.id}:pause", {}))
            step("job resume", "POST /v3/jobs/{}:resume", lambda: admin.call("POST", f"jobs/{cron.id}:resume", {}))
            matrix.settle(admin, node)   # the job pods above finish before the read-only steps compare state
            step("webhook test", "POST /v3/webhooks/{}:test", lambda: admin.call("POST", f"webhooks/{hook.id}:test", {}),
                 writes=False, ok=(200, 502, 503, 504))
            step("price costs", "POST /v3/usage:costs", lambda: admin.call("POST", "usage:costs", {
                "start": "2026-12-01", "end": "2026-12-12"}), writes=False)
            # keys and invites
            tokens = {}
            for scope in ("admin", "read", "infrastructure"):
                tokens[scope] = step(f"token create {scope}", "POST /v3/tokens (+ :confirm)",
                                     lambda scope=scope: cluster.tokens.create(scope=scope, expires_in="30m"), keep=True)
                issued.append(tokens[scope].id)
            tokens["deploy"] = step("token create deploy", "POST /v3/tokens (+ :confirm)", lambda: cluster.tokens.create(
                scope="deploy", expires_in="30m", workloads=[f"app/{app.id}", f"job/{job.id}"]), keep=True)
            issued.append(tokens["deploy"].id)
            canaries += [token.value for token in tokens.values()]
            step("token list", "GET /v3/tokens", lambda: admin.call("GET", "tokens"), writes=False)
            for role in ("worker", "controller"):
                invite = step(f"machine invite {role}", "POST /v3/machines:invite (+ :confirm)",
                              lambda role=role: cluster.machines.invite(role=role, expires_in="30m"), keep=True)
                issued.append(invite.id)
                canaries.append(invite.value)
            step("machine label", "POST /v3/machines/{}:label", lambda: admin.call(
                "POST", "machines/0000000000000003:label", {"labels": {"p005": "label"}}))
            step("machine label removal", "POST /v3/machines/{}:label", lambda: admin.call(
                "POST", "machines/0000000000000003:label", {"labels": {"p005": None}}))
            machines = admin.ok("GET", "machines")["items"]
            emit("enrollment", machines=[{"id": m["id"], "role": m.get("role"), "state": m.get("state")} for m in machines])
            step("token revoke", "DELETE /v3/tokens/{}", lambda: admin.call("DELETE", f"tokens/{tokens['read'].id}"))
            # volume disposal
            volume_app = App(f"{prefix}-vol", image=IMAGE, scale=1, port=None, command=["sleep", "3600"],
                             volumes={"/data": Volume("disk", type="local", size="64Mi", retain=True)})
            cluster.deploy(volume_app)
            volume = None
            for _ in range(60):
                items = admin.ok("GET", f"volumes?app_id={volume_app.id}")["items"]
                if items:
                    volume = items[0]["volume_id"]
                    break
                time.sleep(2)
            assert volume, "no volume appeared"
            cluster.apps.remove(volume_app.id)
            for _ in range(90):
                if admin.ok("GET", f"volumes/{volume}")["state"] == "retained":
                    break
                time.sleep(2)
            matrix.settle(admin, node)
            step("volume disposal", "DELETE /v3/volumes/{}", lambda: admin.call("DELETE", f"volumes/{volume}"))
            matrix.settle(admin, node)   # the disposal of the volume finishes in the background
            # ---- reads whose bodies are never kept ----
            step("backup download", "GET /v3/backup", lambda: admin.call("GET", "backup"), writes=False, keep=True)
            step("restore authority", "GET /v3/restore-authority", lambda: admin.call("GET", "restore-authority"),
                 writes=False, keep=True)
            # ---- removals ----
            step("webhook remove", "DELETE /v3/webhooks/{}", lambda: admin.call("DELETE", f"webhooks/{hook.id}"))
            step("price sheet remove", "DELETE /v3/prices", lambda: admin.call("DELETE", "prices"))
            step("job remove", "DELETE /v3/jobs/{}", lambda: admin.call("DELETE", f"jobs/{cron.id}"))
            step("secret remove", "DELETE /v3/secrets/{}", lambda: admin.call("DELETE", f"secrets/{secret_name}-b"))

            # ---- deploy key: an allowed image update over HTTP, through a follower and the leader ----
            deploy_key = tokens["deploy"].value
            runner_f = matrix.Caller(node, deploy_key, key_for())
            runner_l = matrix.Caller(leader_node, deploy_key, key_for())
            for index, (runner, label) in enumerate(((runner_f, "follower"), (runner_l, "leader")), start=1):
                tag = MutableTag(f"{prefix}-update{index}")  # a new tag name is a new image reference
                digest = tag.set(index)
                update = App(app.id, image=tag.image, scale=0, env={"BOUND": Secret(secret_name), "LITERAL": "v2"})
                body = {"resources": [spec("app", update)]}
                status, preview, rid = runner.call("POST", "deploy", {**body, "dry_run": True})
                emit("deploy key preview", via=label, status=status, request_id=rid)
                assert status == 200, (status, code(preview))
                commit = step(f"deploy key image update through the {label}", "POST /v3/deploy",
                              lambda runner=runner, preview=preview: runner.call(
                                  "POST", "deploy", {**body, "review_token": preview["review_token"]}))
                for _ in range(60):
                    status, deployment, rid = runner.call("GET", f"deployments/{commit['id']}")
                    if status == 200 and deployment.get("state") in ("ready", "failed"):
                        break
                    time.sleep(1)
                emit("deploy key readiness", via=label, status=status, state=deployment.get("state"), pin=digest, request_id=rid)
                assert status == 200 and deployment["state"] == "ready", (status, deployment)
                assert admin.ok("GET", f"apps/{app.id}/history")["items"][0]["resolved_images"][tag.image].endswith("@" + digest)

            # ---- infrastructure key: invite and confirm, then drain and remove the worker ----
            infra = matrix.Caller(node, tokens["infrastructure"].value, key_for())
            status, invite, rid = infra.call("POST", "machines:invite", {"role": "worker", "expires_in": 600000})
            emit("infrastructure invite", status=status, request_id=rid)
            assert status in (200, 201), (status, code(invite))
            issued.append(invite["id"])
            canaries.append(invite["value"])
            status, confirmed, rid = infra.call("POST", f"tokens/{invite['id']}:confirm", {})
            emit("infrastructure confirm", status=status, active=(confirmed or {}).get("active"), request_id=rid)
            assert status == 200 and confirmed["active"]
            for path in ("cluster/status", "cluster/resources", "machines", "machines/0000000000000003", "volumes"):
                status, reply, rid = infra.call("GET", path)
                check_keys(reply, canaries)
                emit("infrastructure read", path=path, status=status, request_id=rid)
                assert status == 200, (path, status)
            if not args.keep_worker:
                drain_and_remove(infra, admin)
        finally:
            for token_id in issued:
                try:
                    cluster.tokens.revoke(token_id)
                except ContainerAppsError:
                    pass
            for call in (lambda: cluster.apps.remove(f"{prefix}-app"), lambda: cluster.jobs.remove(f"{prefix}-job"),
                         lambda: cluster.jobs.remove(f"{prefix}-slow"), lambda: cluster.jobs.remove(f"{prefix}-cron"),
                         lambda: cluster.webhooks.remove(f"{prefix}-hook"), lambda: cluster.prices.remove(),
                         lambda: admin.call("DELETE", f"registries/{registry}"),
                         lambda: cluster.secrets.remove(secret_name), lambda: cluster.secrets.remove(f"{secret_name}-b")):
                try:
                    call()
                except ContainerAppsError:
                    pass
    failed = [name for name, good in outcomes if not good]
    emit("controls summary", steps=len(outcomes), failed=failed)
    assert not failed, failed


if __name__ == "__main__":
    main()
