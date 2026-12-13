#!/usr/bin/env python3
"""VDEP-005: every v3 method and route against every role, in seeded three-controller runs.

Each seed sends, for every entry of `routes.ENTRIES` and every role (admin, read, deploy, infrastructure,
join-as-worker, join-as-controller, and a caller with no credential), the same operation over direct HTTP to
a randomly chosen voter (leader or follower), through the SDK and through the CLI.  Every refusal must be the
expected status or error code, must not echo a credential, and the durable state before and after each seed
must be identical.  The deploy key also receives the protected-field, new-object, responder, invite, machine,
key-minting and mixed-batch refusals of `protected.build_cases` (state digested after every case).

Allowed callers of a write send a request that passes authorization and is rejected by the handler (an item
that does not exist, or an invalid label), because a successful write would change the state that every seed
compares.  The successful admin writes are in `controls.py`.

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK, NCA_BIN.  Output: JSON lines on stdout, progress on
stderr, and `--matrix PATH` for the per-route CSV.
"""

import argparse
import base64
import csv
import json
import os
from pathlib import Path
import random
import subprocess
import sys
import time
from collections import Counter, defaultdict
from uuid import uuid4

from nabedra_container_apps import App, Job, Price, PriceSheet, Secret, Volume, Webhook
from nabedra_container_apps.errors import ContainerAppsError

import routes
from protected import build_cases, check_keys
from run_with_prefix import start_fixture
from v3_fixture import (
    FIXTURE, IMAGE, SUBNET, VOTERS, WORK, Http, MutableTag, code, emit, endpoint, key_for, local, sdk,
)

TABLES = (
    "allocation", "app_activation", "app_decl", "cron_state", "decl", "deployment", "drain_episode",
    "event", "job_identity", "machine", "price_sheet", "resource", "revision_v2", "run", "secret",
    "secret_meta", "secret_version", "token", "volume_operation", "volume_v2", "webhook_delivery",
    "idempotency", "lifecycle_app", "lifecycle_revision", "lifecycle_target", "handler", "cron_run", "job_run",
    "job_attempt", "revision", "removed_machine", "volume_home", "volume_gone", "machine_overlay",
    "capacity_request", "run_trigger", "secret_version_floor", "pinned_secret", "attempt_history",
    "cron_occurrence", "cron_recovery", "stop_gate", "rollout_state", "webhook_cursor", "webhook_claim",
    "webhook_dead_letter", "handler_delivery", "handler_cursor", "usage_days", "usage_report", "usage_run",
    "usage_meter", "usage_volume", "pod_detail", "observed_volume", "local_disk", "machine_idle_episode",
    "machine_suspicion", "machine_drain_receipt", "machine_vacate", "cluster_config", "state_meta",
)
OUTCOME = {200: "ok", 400: "invalid", 401: "unauthenticated", 403: "forbidden", 404: "not_found"}
SEEDS = range(3189, 3209)
HOSTS = {"m1": "172.31.202.11"}
NCA = os.environ["NCA_BIN"]
ANONYMOUS = "anonymous"


def log(*args):
    print(*args, file=sys.stderr, flush=True)


# Receipts of retried writes (the SDK and CLI send an Idempotency-Key) are kept apart: an allowed write stores one,
# a refused request must store none.  The usage meters are written by the clock, not by a request: an idle
# fixture changes them about every five minutes (see the idle control in the evidence note), so they are
# reported but not compared.
CLOCK = ("usage_days", "usage_report", "usage_run", "usage_meter", "usage_volume")
STATE = tuple(t for t in TABLES if t != "idempotency" and t not in CLOCK)


def state_digest(http, machine="m2", tables=STATE):
    http.ok("GET", "cluster/resources")
    queries = "; ".join(f"SELECT * FROM {table} ORDER BY rowid" for table in tables)
    sql = f"SELECT hex(sha3_query('{queries}', 256))"
    return local(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql).stdout.strip()


def table_digests(http, machine="m2"):
    http.ok("GET", "cluster/resources")
    sql = " UNION ALL ".join(
        f"SELECT '{t}', hex(sha3_query('SELECT * FROM {t} ORDER BY rowid', 256))" for t in TABLES)
    out = local(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db", sql).stdout.decode()
    return dict(line.split("|") for line in out.splitlines())


class Caller(Http):
    """Direct HTTPS with one key (or none) and the admin key's cluster CA."""

    def __init__(self, machine, key, tls_key, anonymous=False):
        super().__init__(machine, key, tls_key=tls_key)
        self.anonymous = anonymous
        self.machine = machine

    def send(self, connection, method, path, body=None, headers=None):
        if not self.anonymous:
            return super().send(connection, method, path, body, headers)
        request_id = f"req_{uuid4().hex}"
        request_headers = {"X-NCA-API-Version": "3", "X-Request-Id": request_id, "Accept": "application/json",
                           **(headers or {})}
        payload = None
        if body is not None:
            request_headers["Content-Type"] = "application/json"
            payload = json.dumps(body, separators=(",", ":"), sort_keys=True).encode()
        connection.request(method, f"/v3/{path}", body=payload, headers=request_headers)
        return request_id


class Matrix:
    def __init__(self):
        self.observed = defaultdict(Counter)
        self.expected = {}
        self.failures = []

    def record(self, surface, entry_key, role, expected, observed, **info):
        key = (surface, entry_key, role)
        self.observed[key][observed] += 1
        self.expected.setdefault(key, set()).update(expected)
        if observed not in expected:
            self.failures.append({"surface": surface, "route": entry_key, "role": role, "expected": sorted(expected),
                                  "observed": observed, **info})

    def write(self, path, entries_by_key):
        with open(path, "w", newline="") as handle:
            out = csv.writer(handle)
            out.writerow(["surface", "route", "role", "expected", "observed", "runs", "result", "note"])
            for (surface, route, role), counts in sorted(self.observed.items()):
                expected = self.expected[(surface, route, role)]
                result = "pass" if set(counts) <= expected else "FAIL"
                note = entries_by_key.get(route).note if route in entries_by_key else ""
                out.writerow([surface, route, role, "/".join(map(str, sorted(expected))),
                              " ".join(f"{k}x{v}" for k, v in sorted(counts.items(), key=lambda kv: str(kv[0]))),
                              sum(counts.values()), result, note])


def expected_for(entry, role, ui=False):
    """(expected outcomes, whether the allowed caller uses the ghost target, skip)"""
    if entry.local:
        return {403}, False, False
    if role == ANONYMOUS:
        return {401}, False, False
    if role in entry.allowed:
        usable = entry.ui_allowed if ui else entry.loop_allowed
        if not usable:
            return set(), False, True
        return set(entry.ok), entry.mutating, False
    return {403}, False, False


def build_targets(cluster, admin, node):
    """Create the fixture objects and return (real targets, tokens issued, names to remove)."""
    prefix = f"auth-{uuid4().hex[:8]}"
    secret_name = f"{prefix}-secret"
    secret_value = uuid4().hex
    registry = f"{prefix}.test"
    password = uuid4().hex
    app = App(f"{prefix}-app", image=IMAGE, scale=0, env={"BOUND": Secret(secret_name)})
    other = App(f"{prefix}-other", image=IMAGE, scale=0)
    job = Job(f"{prefix}-job", image=IMAGE, command=["true"], reserved_cpu=0.1, reserved_memory="32Mi")
    webhook = Webhook(f"{prefix}-webhook", url="https://webhook.invalid/deploy", events=["run.failed"],
                      secret=Secret(secret_name))
    sheet = PriceSheet(rules=[Price(cpu_core_hour="0.05")])
    volume_app = App(f"{prefix}-vol", image=IMAGE, scale=1, port=None, command=["sleep", "3600"],
                     volumes={"/data": Volume("disk", type="local", size="64Mi", retain=True)})
    cluster.secrets.set(secret_name, secret_value)
    admin.ok("PUT", f"registries/{registry}", {"username": "fixture", "password": password})
    mixed = cluster.deploy(job, other, webhook, sheet)
    rollout = cluster.deploy(app)
    run = cluster.jobs.run(job.id)
    assert cluster.jobs.runs.wait(run.id, timeout="45s").state == "succeeded"
    cluster.deploy(volume_app)
    volume = None
    for _ in range(60):
        items = admin.ok("GET", f"volumes?app_id={volume_app.id}")["items"]
        if items:
            volume = items[0]["volume_id"]
            break
        time.sleep(2)
    assert volume, "no volume appeared for the fixture app"
    cluster.apps.remove(volume_app.id)
    for _ in range(60):
        if admin.ok("GET", f"volumes/{volume}")["state"] == "retained":
            break
        time.sleep(2)
    keys, issued = {}, []
    for role in ("admin", "read", "deploy", "infrastructure"):
        allowed = {"workloads": [f"app/{app.id}", f"job/{job.id}"]} if role == "deploy" else {}
        token = cluster.tokens.create(scope=role, expires_in="2h", **allowed)
        keys[role] = token.value
        issued.append(token.id)
    for worker, role in (("worker", "join-worker"), ("controller", "join-controller")):
        token = cluster.machines.invite(role=worker, expires_in="2h")
        keys[role] = token.value
        issued.append(token.id)
    disposable = cluster.tokens.create(scope="read", expires_in="2h")
    issued.append(disposable.id)
    keys["admin"] = admin.key
    t = routes.Targets(app=app.id, job=job.id, run=run.id, webhook=webhook.id, secret=secret_name, registry=registry,
                       machine="0000000000000003", volume=volume, token=disposable.id, deployment=rollout.id,
                       app_obj=app, job_obj=job)
    names = {"app": app, "other": other, "job": job, "webhook": webhook, "prefix": prefix, "secret_value": secret_value,
             "password": password, "mixed": mixed, "volume_app": volume_app.id}
    return t, keys, issued, names


def ordered(entries, role, surface, admin, node, seed, matrix, emit):
    """The calls of one role on one surface: first the refused ones, then (after a check that they left no
    idempotency receipt) the allowed ones, which may store the receipt of a retried write."""
    refused, allowed = [], []
    for entry in entries:
        if getattr(entry, surface) is None:
            continue
        expected, use_ghost, skip = expected_for(entry, role, ui=True)
        if skip:
            continue
        (refused if expected == {403} else allowed).append((entry, expected, use_ghost))
    before = state_digest(admin, node, ("idempotency",))
    yield from refused
    if refused:
        after = state_digest(admin, node, ("idempotency",))
        emit("receipts after refusals", seed=seed, surface=surface, role=role, refused=len(refused),
             unchanged=before == after)
        if before != after:
            matrix.failures.append({"seed": seed, "surface": surface, "role": role,
                                    "error": "refused calls left an idempotency receipt"})
    yield from allowed


def settle(admin, node, limit=300):
    """Wait until the background work started by the fixture (pod teardown, usage, events) stops changing state."""
    last, same, start = None, 0, time.time()
    while time.time() - start < limit:
        now = state_digest(admin, node)
        idle = admin.ok("GET", "cluster/status")["pod_count"] == 0
        same = same + 1 if (now == last and idle) else 0
        last = now
        if same >= 20:
            emit("settled", seconds=round(time.time() - start, 1))
            return
        time.sleep(3)
    raise AssertionError("the fixture state keeps changing while idle")


def join_bearer(value):
    """The bearer inside a join token, as a joining machine presents it (the token is a prefix and base64url JSON)."""
    body = value.removeprefix("ncaj_")
    return json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["bearer"]


def classify_sdk(call):
    try:
        call()
    except ContainerAppsError as error:
        return error.code, None
    except Exception as error:  # a defect of the check, or a client-side refusal
        return f"exception:{type(error).__name__}", str(error)[:120]
    return "ok", None


def cli_outcome(role, argv, stdin, ctx_dir, cwd):
    env = {**os.environ, "XDG_CONFIG_HOME": ctx_dir}
    done = subprocess.run([NCA, "--json", "--context", role, *argv], input=stdin or b"", capture_output=True,
                          env=env, cwd=cwd, timeout=60)
    if done.returncode == 0:
        return "ok", done
    try:
        error = json.loads(done.stderr.decode().strip().splitlines()[-1])["error"]["code"]
    except Exception:
        error = f"cli_exit_{done.returncode}"
    return error, done


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seeds", type=int, default=len(SEEDS), help="number of seeds (the record requires 20)")
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--no-cli", action="store_true")
    parser.add_argument("--trace", action="store_true", help="digest the state around every SDK and CLI call (slow)")
    args = parser.parse_args()
    seeds = list(SEEDS)[:args.seeds]

    start_fixture()
    entries = routes.build_entries()
    problems = routes.coverage(entries)
    emit("route coverage", problems=problems, **routes.counts(entries), unrouted=len(routes.UNROUTED),
         http_entries=len([e for e in entries if e.template != "/v3/join"]),
         sdk_entries=len([e for e in entries if e.sdk]), cli_entries=len([e for e in entries if e.cli]))
    assert not problems, problems
    by_key = {e.key: e for e in entries}

    node = "m2"
    admin = Caller(node, key_for(), key_for())
    matrix = Matrix()
    cli_dir = Path(os.environ.get("LIVE_WORK", f"/tmp/{FIXTURE}")) / "cli-contexts"
    cwd = Path(os.environ.get("LIVE_WORK", f"/tmp/{FIXTURE}")) / "cli-cwd"
    cwd.mkdir(parents=True, exist_ok=True)
    issued = []
    cluster = sdk(node)
    names = {}
    t = None
    try:
        t, keys, issued, names = build_targets(cluster, admin, node)
        ghost = routes.ghost_targets()
        canaries = (*keys.values(), join_bearer(keys["join-worker"]), join_bearer(keys["join-controller"]), names["secret_value"], names["password"], "probe-value", "probe-password")
        tag = MutableTag(f"{names['prefix']}-update")
        digest = tag.set(1)
        updated = App(names["app"].id, image=tag.image, scale=0, env={"BOUND": Secret(t.secret), "LITERAL": "allowed"})
        deploy_cases = list(build_cases(names["prefix"], names["app"], names["job"], names["other"],
                                        t.secret, updated, names["mixed"].id, t.token))
        emit("fixture objects", app=t.app, job=t.job, run=t.run, webhook=t.webhook, volume=t.volume,
             deployment=t.deployment, roles=list(keys), deploy_cases=len(deploy_cases))
        settle(admin, node)
        start_digest = state_digest(admin, node)
        before_all = start_digest
        idem_all = state_digest(admin, node, ("idempotency",))
        for seed in seeds:
            rng = random.Random(seed)
            leader = int(admin.ok("GET", "cluster/status")["leader_id"])
            callers = {}

            def caller(role, bearer=None):
                host = rng.choice(VOTERS)
                key = bearer or (None if role == ANONYMOUS else keys[role])
                if (role, host, bearer) not in callers:
                    callers[(role, host, bearer)] = Caller(host, key or "", keys["admin"], anonymous=role == ANONYMOUS)
                return callers[(role, host, bearer)], ("leader" if int(host[1:]) == leader else "follower")

            seed_digest = state_digest(admin, node)
            seed_tables = table_digests(admin)
            counts = Counter()
            watch = {"tables": table_digests(admin)}

            def checkpoint(phase, receipts=False):
                now = table_digests(admin)
                changed = sorted(t for t in now if now[t] != watch["tables"][t])
                state = [t for t in changed if t in STATE]
                receipt = [t for t in changed if t == "idempotency"]
                clock = [t for t in changed if t in CLOCK]
                emit("phase", seed=seed, phase=phase, state_unchanged=not state, receipts_unchanged=not receipt,
                     state_tables_changed=state, clock_tables_changed=clock)
                if state:
                    matrix.failures.append({"seed": seed, "phase": phase, "tables": state,
                                            "error": "durable state changed in the phase"})
                if receipt and not receipts:
                    matrix.failures.append({"seed": seed, "phase": phase, "error": "a request left an idempotency receipt"})
                watch["tables"] = now
            # ---- 1. direct HTTP: every entry, every role ----
            work = [(role, entry) for role in (*routes.ROLES, ANONYMOUS) for entry in entries
                    if entry.template != "/v3/join"]
            rng.shuffle(work)
            for role, entry in work:
                expected, use_ghost, skip = expected_for(entry, role)
                if skip:
                    continue
                target = ghost if use_ghost else t
                body_fn = entry.noop_body if (use_ghost and entry.noop_body) else entry.body
                path = entry.path(target)
                body = body_fn(target) if body_fn else None
                http, via = caller(role)
                try:
                    status, reply, request_id = http.call(entry.method, path, body)
                    if not (role == "admin" and entry.template in ("/v3/backup", "/v3/restore-authority")):
                        check_keys(reply, canaries)
                except Exception as error:  # a connection or credential-exposure failure
                    matrix.failures.append({"surface": "http", "route": entry.key, "role": role, "error": repr(error)[:200]})
                    emit("route", seed=seed, surface="http", role=role, route=entry.key, error=repr(error)[:200])
                    counts["error"] += 1
                    continue
                matrix.record("http", entry.key, role, expected, status, seed=seed, request_id=request_id)
                emit("route", seed=seed, surface="http", role=role, via=via, host=http.host, route=entry.key,
                     path=path, expected=sorted(expected), observed=status, code=code(reply), request_id=request_id)
                counts["http"] += 1
            checkpoint("http")
            # ---- 2. unrouted operations, every role ----
            for role in (*routes.ROLES, ANONYMOUS):
                for method, path_fn, body in routes.UNROUTED:
                    http, via = caller(role)
                    status, reply, request_id = http.call(method, path_fn(t), body)
                    check_keys(reply, canaries)
                    refused = {401, 403, 404, 405}
                    matrix.record("http-unrouted", f"{method} {path_fn(ghost)}", role, refused, status)
                    emit("unrouted", seed=seed, role=role, via=via, method=method, path=path_fn(ghost), observed=status,
                         code=code(reply), request_id=request_id)
                    counts["unrouted"] += 1
            checkpoint("unrouted")
            # ---- 3. enrollment: each key as the bearer of a join request ----
            for role in (*routes.ROLES, ANONYMOUS):
                for asked in (None, "worker", "controller"):
                    body = {"install_id": str(uuid4()), "csr_pem": "", "info": {
                        "hostname": "p005-probe", "addresses": ["172.31.202.99"], "advertise": "172.31.202.99:7400",
                        "architecture": "x86_64", "operating_system": "linux", "daemon_version": "1.2.0",
                        "capacity": {"cpu_milli": 1000, "memory_bytes": 1 << 30, "disk_bytes": 1 << 30, "gpu": 0},
                        "allocatable": {"cpu_milli": 900, "memory_bytes": 1 << 29, "disk_bytes": 1 << 29, "gpu": 0},
                        "labels": {}, "cell": None, "ingress": False}}
                    if asked:
                        body["expected_role"] = asked
                    http, via = caller(role, bearer=join_bearer(keys[role]) if role.startswith("join") else None)
                    status, reply, request_id = http.call("POST", "join", body, {"X-NCA-Daemon-Version": "1.2.0"})
                    check_keys(reply, canaries)
                    own = {"join-worker": "worker", "join-controller": "controller"}.get(role)
                    if role == ANONYMOUS:
                        expected = {401}
                    elif own and asked in (None, own):
                        expected = {400}   # the role is accepted; the request has no certificate request to sign
                    else:
                        expected = {401, 403}
                    matrix.record("http-join", f"POST /v3/join expected_role={asked}", role, expected, status)
                    emit("join", seed=seed, role=role, via=via, expected_role=asked, expected=sorted(expected),
                         observed=status, code=code(reply), request_id=request_id)
                    counts["join"] += 1
            checkpoint("join")
            # ---- 4. deploy key: protected fields, new objects, responders, invites, machines, keys, batches ----
            cases = list(deploy_cases)
            rng.shuffle(cases)
            host = rng.choice(VOTERS)
            deploy_http = Caller(host, keys["deploy"], keys["admin"])
            before = table_digests(admin)
            for name, method, path, body in cases:
                status, reply, request_id = deploy_http.call(method, path, body)
                check_keys(reply, canaries)
                after = table_digests(admin)
                changed = [table for table in before if before[table] != after[table] and table in STATE]
                matrix.record("http-deploy-refusal", name, "deploy", {403}, status, seed=seed)
                if changed:
                    matrix.failures.append({"surface": "http-deploy-refusal", "route": name, "role": "deploy",
                                            "error": "durable state changed", "tables": changed, "seed": seed})
                emit("deploy refusal", seed=seed, host=host, case=name, method=method, path=path, observed=status,
                     code=code(reply), state_unchanged=not changed, changed_tables=changed, request_id=request_id)
                before = after
                counts["deploy_refusal"] += 1
            checkpoint("deploy refusals")
            # ---- 5. SDK ----
            for role in routes.ROLES:
                host = rng.choice(VOTERS)
                try:
                    client = sdk(host, keys[role])
                except Exception as error:
                    emit("sdk client", seed=seed, role=role, host=host, refused=type(error).__name__)
                    matrix.record("sdk", "client construction", role,
                                  {"refused", "ok"} if role.startswith("join") else {"ok"}, "refused")
                    continue
                with client:
                    matrix.record("sdk", "client construction", role, {"refused", "ok"} if role.startswith("join")
                                  else {"ok"}, "ok")
                    for entry, expected, use_ghost in ordered(entries, role, "sdk", admin, node, seed, matrix, emit):
                        target = ghost if use_ghost else t
                        want = {OUTCOME[s] for s in expected}
                        pre = table_digests(admin) if args.trace else None
                        outcome, detail = classify_sdk(lambda: entry.sdk(client, target))
                        if args.trace:
                            post = table_digests(admin)
                            changed = [t for t in pre if pre[t] != post[t]]
                            if changed:
                                emit("trace state change", surface="sdk", role=role, route=entry.key, tables=changed)
                        matrix.record("sdk", entry.key, role, want, outcome, seed=seed)
                        emit("sdk", seed=seed, role=role, host=host, route=entry.key, expected=sorted(want),
                             observed=outcome, detail=detail)
                        counts["sdk"] += 1
            checkpoint("sdk", receipts=True)
            # ---- 6. CLI ----
            if not args.no_cli:
                import shutil
                shutil.rmtree(cli_dir, ignore_errors=True)
                cli_dir.mkdir(parents=True, mode=0o700)
                for role in routes.ROLES:
                    host = rng.choice(VOTERS)
                    added = subprocess.run(
                        [NCA, "--json", "context", "add", role, "--endpoint", endpoint(host), "--api-key-stdin"],
                        input=keys[role].encode(), capture_output=True, env={**os.environ, "XDG_CONFIG_HOME": str(cli_dir)},
                        cwd=cwd, timeout=60)
                    if added.returncode != 0:
                        refused = role.startswith("join")
                        matrix.record("cli", "context add", role, {"refused", "ok"} if refused else {"ok"}, "refused")
                        emit("cli context", seed=seed, role=role, refused=True, stderr=added.stderr.decode()[:160])
                        continue
                    matrix.record("cli", "context add", role, {"refused", "ok"} if role.startswith("join") else {"ok"}, "ok")
                    for entry, expected, use_ghost in ordered(entries, role, "cli", admin, node, seed, matrix, emit):
                        target = ghost if use_ghost else t
                        argv, stdin = entry.cli(target)
                        pre = table_digests(admin) if args.trace else None
                        outcome, done = cli_outcome(role, argv, stdin, str(cli_dir), cwd)
                        if args.trace:
                            post = table_digests(admin)
                            changed = [t for t in pre if pre[t] != post[t]]
                            if changed:
                                emit("trace state change", surface="cli", role=role, route=entry.key, tables=changed)
                        for leftover in cwd.iterdir():  # a backup or authority file; never kept
                            leftover.unlink()
                        if not (role == "admin" and entry.template == "/v3/restore-authority"):
                            check_keys(done.stdout + done.stderr, canaries)
                        want = {OUTCOME[s] for s in expected}
                        matrix.record("cli", entry.key, role, want, outcome, seed=seed)
                        emit("cli", seed=seed, role=role, host=host, route=entry.key, argv=argv[:3],
                             expected=sorted(want), observed=outcome, exit=done.returncode)
                        counts["cli"] += 1
                shutil.rmtree(cli_dir, ignore_errors=True)
            checkpoint("cli", receipts=True)
            same = all(watch["tables"][t] == seed_tables[t] for t in STATE)
            emit("seed done", seed=seed, leader=leader, state_unchanged=same, **counts)
            log(f"seed {seed} done: {dict(counts)} unchanged={same} failures={len(matrix.failures)}")
            if not same:
                matrix.failures.append({"seed": seed, "error": "durable state changed during the seed"})
        final = state_digest(admin, node)
        emit("final state", unchanged=final == before_all)
        if final != before_all:
            matrix.failures.append({"error": "durable state differs after the last seed"})
    finally:
        try:
            matrix.write(args.matrix, by_key)
        finally:
            try:
                for token_id in issued:
                    cluster.tokens.revoke(token_id)
                if t:
                    cluster.jobs.remove(t.job)
                    cluster.webhooks.remove(t.webhook)
                    cluster.apps.remove(t.app)
                    cluster.apps.remove(names["other"].id)
                    cluster.prices.remove()
                    try:
                        admin.ok("DELETE", f"volumes/{t.volume}")
                    except AssertionError:
                        pass
                    admin.ok("DELETE", f"registries/{t.registry}")
                    cluster.secrets.remove(t.secret)
            finally:
                cluster.close()
    emit("summary", seeds=len(seeds), failures=len(matrix.failures), first_failures=matrix.failures[:10],
         cells=len(matrix.observed))
    assert not matrix.failures, f"{len(matrix.failures)} scope disagreements; first: {matrix.failures[:3]}"


if __name__ == "__main__":
    main()
