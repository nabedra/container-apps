#!/usr/bin/env python3
"""Seeded role check for cluster reads, preview, and scoped inventory."""

import random
from uuid import uuid4

from nabedra_container_apps import App, Job, Price, PriceSheet, Secret, Webhook

from protected import check_keys, state_digest
from v3_fixture import Http, IMAGE, VOTERS, code, emit, follower, sdk, spec, start_fixture


def probes(app, job, webhook, receipt, run, secret, registry):
    a = f"apps/{app.id}"
    j = f"jobs/{job.id}"
    r = f"runs/{run}"
    w = f"webhooks/{webhook.id}"
    m = "machines/0000000000000003"
    ordinary = (200,)
    for path in ("cluster/metrics", "apps", f"{a}/metrics", f"{a}/pods",
                 f"{a}/history", f"{a}/logs", f"{a}/sources", "jobs", "runs", r, f"{r}/logs?attempt=1",
                 "events?limit=1", "webhooks", w, f"{w}/deliveries", "registries", f"registries/{registry}",
                 "secrets", f"secrets/{secret}", "prices", "usage?start=2026-12-01&end=2026-12-12"):
        yield ("GET", path, None, {"admin", "read"}, ordinary)
    for path in ("cluster/status", "cluster/resources", "machines", m, f"{m}/metrics",
                 f"{m}/pods", f"{m}/drain", "volumes"):
        yield ("GET", path, None, {"admin", "read", "infrastructure"}, ordinary)
    for path in (a, f"{a}/status", j, f"deployments/{receipt}"):
        yield ("GET", path, None, {"admin", "read", "deploy"}, ordinary)
    yield ("GET", "info", None, {"admin", "read", "deploy", "infrastructure"}, ordinary)
    for path in ("tokens", "restore-authority", "backup"):
        yield ("GET", path, None, {"admin"}, ordinary)
    yield ("POST", "usage:costs", {"start": "2026-12-01", "end": "2026-12-12"},
           {"admin", "read"}, ordinary)
    yield ("POST", "deploy", {"dry_run": True, "resources": [spec("app", app)]},
           {"admin", "deploy"}, ordinary)
    for path in ("local/status", "local/webhooks", "events?scope=daemon"):
        yield ("GET", path, None, set(), ())


def main():
    start_fixture()
    prefix = f"auth-role-{uuid4().hex[:8]}"
    secret_name = f"{prefix}-key"
    secret_value = uuid4().hex
    registry = f"{prefix}.test"
    password = uuid4().hex
    app = App(f"{prefix}-app", image=IMAGE, scale=0)
    job = Job(f"{prefix}-job", image=IMAGE, command=["true"], reserved_cpu=0.1, reserved_memory="32Mi")
    webhook = Webhook(f"{prefix}-webhook", url="https://webhook.invalid/deploy",
                      events=["volume.*"], secret=Secret(secret_name))
    sheet = PriceSheet(rules=[Price(cpu_core_hour="0.05")])
    node = follower()
    admin = Http(node)
    issued = []
    with sdk(node) as cluster:
        before = None
        try:
            cluster.secrets.set(secret_name, secret_value)
            admin.ok("PUT", f"registries/{registry}", {"username": "fixture", "password": password})
            cluster.deploy(job, webhook, sheet)
            rollout = cluster.deploy(app, job)
            run = cluster.jobs.run(job.id)
            assert cluster.jobs.runs.wait(run.id, timeout="45s").state == "succeeded"
            keys = {}
            for role in ("admin", "read", "deploy", "infrastructure"):
                allowed = {"workloads": [f"app/{app.id}", f"job/{job.id}"]} if role == "deploy" else {}
                token = cluster.tokens.create(scope=role, expires_in="10m", **allowed)
                keys[role] = token.value
                issued.append(token.id)
            for role in ("worker", "controller"):
                token = cluster.machines.invite(role=role, expires_in="10m")
                keys[f"join-{role}"] = token.value
                issued.append(token.id)

            infra = Http(node, keys["infrastructure"])
            invite = infra.ok("POST", "machines:invite", {"role": "worker", "expires_in": 600000})
            issued.append(invite["id"])
            confirmed = infra.ok("POST", f"tokens/{invite['id']}:confirm", {})
            assert confirmed["active"]
            status, reply, request = infra.call("POST", "machines:invite", {"role": "controller"})
            assert status == 403 and code(reply) == "forbidden"
            emit("infrastructure invite control", worker_confirmed=confirmed["active"],
                 controller_status=status, request_id=request)

            table = list(probes(app, job, webhook, rollout.id, run.id, secret_name, registry))
            samples = [(role, *probe) for role in keys for probe in table]
            failures = 0
            canaries = (*keys.values(), secret_value, password, invite["value"])
            before = state_digest(admin, node)
            for seed in range(3189, 3209):
                rng = random.Random(seed)
                voters = list(VOTERS)
                rng.shuffle(voters)
                clients = {role: Http(voters[pos % len(voters)], key, tls_key=admin.key)
                           for pos, (role, key) in enumerate(keys.items())}
                rng.shuffle(samples)
                for role, method, path, body, allowed, codes in samples:
                    http = clients[role]
                    status, reply, request_id = http.call(method, path, body)
                    if not (role == "admin" and path in ("backup", "restore-authority")):
                        check_keys(reply, canaries)
                    expected = list(codes) if role in allowed else [403]
                    emit("role route", seed=seed, role=role, host=http.host, method=method, path=path,
                         expected=expected, observed=status, code=code(reply), request_id=request_id)
                    failures += status not in expected
            assert before == state_digest(admin, node), "seeded role program changed durable state"
            assert not failures, ("scope matrix disagreements", failures)
        finally:
            for token_id in issued:
                cluster.tokens.revoke(token_id)
            cluster.jobs.remove(job.id)
            cluster.webhooks.remove(webhook.id)
            cluster.apps.remove(app.id)
            cluster.prices.remove()
            admin.ok("DELETE", f"registries/{registry}")
            cluster.secrets.remove(secret_name)


if __name__ == "__main__":
    main()
