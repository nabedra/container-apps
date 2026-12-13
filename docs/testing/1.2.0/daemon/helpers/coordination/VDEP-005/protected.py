#!/usr/bin/env python3
"""Verify deploy-key boundary checks with valid declarations and direct TLS."""

import base64
import json
import re
import random
from uuid import uuid4

from nabedra_container_apps import App, Job, Secret, Webhook
from nabedra_container_apps.errors import ContainerAppsError

from v3_fixture import (
    Http, IMAGE, MutableTag, code, emit, endpoint, equal, follower, local, sdk, snapshot,
    spec, start_fixture,
)


TABLES = (
    "allocation", "app_activation", "app_decl", "cron_state", "decl", "deployment", "drain_episode",
    "event", "job_identity", "machine", "price_sheet", "resource", "revision_v2", "run", "secret",
    "secret_meta", "secret_version", "token", "volume_operation", "volume_v2", "webhook_delivery",
)


def state_digest(http, machine):
    http.ok("GET", "cluster/resources")
    queries = "; ".join(f"SELECT * FROM {table} ORDER BY rowid" for table in TABLES)
    sql = f"SELECT hex(sha3_query('{queries}', 256))"
    return local(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql).stdout.strip()


def check_keys(value, keys):
    body = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=True).encode()
    for key in keys:
        raw = key.encode()
        for representation in (raw, base64.b64encode(raw), base64.urlsafe_b64encode(raw)):
            assert representation not in body, "credential appeared in a response that should be redacted"
    assert not re.search(rb'"(?:value|bootstrap|api_key)"\s*:\s*"[^"]*(?:nca_v1\.|ncaj_)', body), (
        "response contained a credential field"
    )


def build_cases(prefix, app, job, other, secret_name, updated, deployment, disposable_token):
    def app_field(name, value):
        body = updated.to_dict()
        body[name] = value
        return {"kind": "app", "spec": body}

    def job_field(**fields):
        return spec("job", Job(job.id, image=job.image, command=job.command, **fields))

    one = spec("app", updated)
    entries = [
        ("unlisted workload", spec("app", other)),
        ("new workload", spec("app", App(f"{prefix}-new", image=IMAGE, scale=0))),
        ("new webhook", spec("webhook", Webhook(f"{prefix}-hook", url="https://webhook.invalid/deploy",
                                                events=["run.failed"], secret=Secret(secret_name)))),
        ("price sheet", {"kind": "prices", "spec": {"rules": [{"cpu_core_hour": "0.05"}]}}),
        ("secret different identity", app_field("env", {"BOUND": {"secret": secret_name + "-next"}})),
        ("secret binding moved", app_field("env", {"MOVED": {"secret": secret_name}})),
        ("secret binding removed", app_field("env", {})),
        ("secret projected in a new file", app_field("files", {"/test/secret": {"secret": secret_name}})),
        ("routes", app_field("routes", [{"domain": f"{prefix}.test", "https": False}])),
        ("grant", app_field("connects_to", [other.id])),
        ("placement", app_field("requires", {"coordination": "isolated"})),
        ("labels", app_field("labels", {"coordination": "isolated"})),
        ("port", app_field("port", 8081)),
        ("health", app_field("health", "/ready")),
        ("metrics port", app_field("metrics_port", 8081)),
        ("reserved CPU", app_field("reserved_cpu", 0.1)),
        ("maximum CPU", app_field("max_cpu", 0.5)),
        ("reserved memory", app_field("reserved_memory", 64 * 2**20)),
        ("maximum memory", app_field("max_memory", 512 * 2**20)),
        ("scale", app_field("scale", 1)),
        ("stop timeout", app_field("stop_timeout", 1000)),
        ("maximum runtime", app_field("max_runtime", 300000)),
        ("volumes", app_field("volumes", {"/test/volume": {"name": "scratch", "type": "ephemeral"}})),
        ("schedule", job_field(schedule="1h")),
        ("event trigger", job_field(on=["run.failed"])),
        ("infrastructure responder", job_field(on=["capacity.needed"], infrastructure=True)),
        ("job retries", job_field(retries=1)),
        ("job overlap", job_field(schedule="1h", overlap="allow")),
        ("job timeout", job_field(timeout=600000)),
    ]
    for label, item in entries:
        for dry_run in (True, False):
            yield (f"{label} {'preview' if dry_run else 'commit'}", "POST", "deploy",
                   {"resources": [item], "dry_run": dry_run})
    for dry_run in (True, False):
        yield ("mixed allowed/forbidden batch", "POST", "deploy", {
            "resources": [one, spec("app", other)], "dry_run": dry_run,
        })
    yield ("adopt", "POST", "deploy", {"resources": [one], "adopt": ["v-fixture-nonexistent"]})
    yield ("unlisted app read", "GET", f"apps/{other.id}", None)
    yield ("unlisted deployment read", "GET", f"deployments/{deployment}", None)
    yield ("live runtime override", "POST", f"apps/{app.id}:set-max-runtime", {"max_runtime": 60000})
    yield ("lifecycle stop", "POST", f"apps/{app.id}:stop", {})
    yield ("removal", "DELETE", f"apps/{app.id}", None)
    yield ("job execution", "POST", f"jobs/{job.id}/runs", {})
    yield ("worker invite", "POST", "machines:invite", {"role": "worker"})
    yield ("controller invite", "POST", "machines:invite", {"role": "controller"})
    yield ("machine change", "POST", "machines/0000000000000003:label", {"labels": {"coordination": "isolated"}})
    yield ("key minting", "POST", "tokens", {"scope": "admin"})
    yield ("key confirmation", "POST", f"tokens/{disposable_token}:confirm", {})
    yield ("key revoke", "DELETE", f"tokens/{disposable_token}", None)


def run():
    start_fixture()
    route_node = follower()
    prefix = f"auth-{uuid4().hex[:8]}"
    tag = MutableTag(f"{prefix}-update")
    digest = tag.set(1)
    secret_name = f"{prefix}-secret"
    app = App(f"{prefix}-app", image=IMAGE, scale=0, env={"BOUND": Secret(secret_name)})
    job = Job(f"{prefix}-job", image=IMAGE, command=["true"])
    other = App(f"{prefix}-other", image=IMAGE, scale=0)
    names = (app.id, other.id, f"{prefix}-new")
    updated = App(app.id, image=tag.image, scale=0, env={"BOUND": Secret(secret_name), "LITERAL": "allowed"})
    tokens = []
    admin = Http(route_node)
    with sdk(route_node) as cluster:
        cli_dir = None
        try:
            cluster.secrets.set(secret_name, uuid4().hex)
            cluster.secrets.set(secret_name + "-next", uuid4().hex)
            mixed_receipt = cluster.deploy(app, other, job)
            key = cluster.tokens.create(scope="deploy", expires_in="10m", workloads=[
                f"app/{app.id}", f"job/{job.id}",
            ])
            tokens.append(key.id)
            disposable = cluster.tokens.create(scope="read", expires_in="10m")
            tokens.append(disposable.id)
            keys = (key.value, disposable.value, admin.key)
            scopes = Http(route_node, key.value)
            with sdk(route_node, key.value) as deploy:
                # Verify the SDK obtains the valid receipt as its scoped caller.
                review = deploy.deploy(updated, dry_run=True)
                receipt = deploy.deploy(review)
                assert receipt.wait_ready(timeout="20s").state == "ready"
                assert cluster.apps.history(app.id)[0].resolved_images[tag.image].endswith("@" + digest)
                assert deploy.apps.get(app.id) == updated and deploy.jobs.get(job.id) == job
                assert scopes.ok("GET", f"deployments/{receipt.id}")["deployment_id"] == receipt.id
                emit("SDK deploy image control", endpoint=route_node, revision=receipt.revision,
                     receipt=receipt.id, pin=digest)

            second = App(app.id, image=tag.image, scale=0, env={"BOUND": Secret(secret_name)},
                         command=["true"], files={"/test/literal": "allowed literal"})
            cli_dir = local("m2", "mktemp", "-d", "/tmp/nca-auth-context.XXXXXXXX").stdout.decode().strip()
            cli = ["env", f"XDG_CONFIG_HOME={cli_dir}", "nca", "--json"]
            context = ["--context", "scope-test"]
            local("m2", *cli, "context", "add", "scope-test", "--endpoint", endpoint(route_node),
                  "--api-key-stdin", data=key.value.encode())
            valid_cli = local("m2", *cli, *context, "deploy", "-f", "/dev/stdin", "--wait", "20s",
                              data=json.dumps({"resources": [spec("app", second)]}).encode())
            check_keys(valid_cli.stdout + valid_cli.stderr, keys)
            assert cluster.apps.get(app.id) == second
            start = snapshot(cluster, names)
            denied_cli = local("m2", *cli, *context, "app", "stop", app.id, check=False)
            assert denied_cli.returncode != 0 and b"scope" in denied_cli.stderr
            check_keys(denied_cli.stdout + denied_cli.stderr, keys)
            equal(start, snapshot(cluster, names), "CLI live override")
            emit("CLI deploy scope control", endpoint=route_node, denied_exit=denied_cli.returncode)

            randomizer = random.Random(934173)
            cases = list(build_cases(prefix, app, job, other, updated=updated, secret_name=secret_name,
                                     deployment=mixed_receipt.id, disposable_token=disposable.id))
            randomizer.shuffle(cases)
            failed = 0
            for name, method, path, body in cases:
                before = state_digest(admin, route_node)
                status, result, request_id = scopes.call(method, path, body)
                after = state_digest(admin, route_node)
                check_keys(result, keys)
                unchanged = bool(before) and after == before
                emit("protected operation", operation=name, method=method, path=path, status=status,
                     code=code(result), state_unchanged=unchanged, request_id=request_id)
                failed += status != 403 or not unchanged

            with sdk(route_node, key.value) as deploy:
                try:
                    deploy.apps.set_max_runtime(app.id, "1m")
                except ContainerAppsError as error:
                    assert error.code == "forbidden"
                else:
                    raise AssertionError("SDK allowed scoped live runtime override")

            cluster.apps.remove(app.id)
            cluster.deploy(app)
            before = state_digest(admin, route_node)
            for method, path, body in (
                ("GET", f"apps/{app.id}", None),
                ("POST", "deploy", {"resources": [spec("app", updated)], "dry_run": True}),
                ("POST", "deploy", {"resources": [spec("app", updated)]}),
            ):
                status, result, request_id = scopes.call(method, path, body)
                check_keys(result, keys)
                unchanged = state_digest(admin, route_node) == before
                emit("recreated workload scope", method=method, path=path, status=status,
                     code=code(result), state_unchanged=unchanged, request_id=request_id)
                failed += status != 403 or not unchanged
            control = cluster.deploy(updated)
            assert control.action == "updated"
            emit("admin control after recreation", receipt=control.id, revision=control.revision)
            assert not failed, ("authorization failures", failed)
        finally:
            if cli_dir:
                local("m2", "rm", "-f", cli_dir + "/nca/contexts.json")
                local("m2", "rmdir", cli_dir + "/nca", cli_dir, check=False)
            cluster.jobs.remove(job.id)
            cluster.webhooks.remove(f"{prefix}-hook")
            for name in names:
                cluster.apps.remove(name)
            for token in tokens:
                cluster.tokens.revoke(token)
            cluster.secrets.remove(secret_name)
            cluster.secrets.remove(secret_name + "-next")


if __name__ == "__main__":
    run()
