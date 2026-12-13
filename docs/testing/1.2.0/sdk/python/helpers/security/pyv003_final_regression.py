#!/usr/bin/env python3
"""PYV-003 regression check of the final wheel (not a rubric clause).

Fix 2 changed how the SDK reads stored declarations (`spec_from_wire` in apps, jobs, prices and
webhooks now takes the transport) and how the cluster-ID header is checked and masked. This run, on a
live v3 cluster with the installed wheel:

  1. declares an app, a job, a webhook and a price sheet in one deployment, then reads each back with
     `get` and `list` (price sheet: `get`) and compares it with what was declared;
  2. answers requests through the local TLS fixture with a response header `X-NCA-Cluster-Id` of
     another cluster whose text carries the client's key secret part, its metadata part or the value of
     the call (raw and JSON-escaped), and checks that the mismatch is still an AuthenticationError and
     that no form of those values stays in `str`, `repr`, the exception fields or the three tracebacks
     (strict scanner forms of `pyv003_strict`).

  LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python -I pyv003_final_regression.py WHEEL
Output is JSON lines on stdout; no credential material reaches it.
"""

import hashlib
import importlib.util
import json
import os
import ssl
import sys
import time
import uuid
from pathlib import Path
from tempfile import TemporaryDirectory

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Cluster, Job, Price, PriceSheet, Secret, Webhook, errors

HERE = Path(__file__).resolve().parent


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


loopback = load(HERE / "PYV-002-PYV-003.py", "pyv_loopback")
fx = load(HERE / "pyv003_fixture.py", "pyv003_fixture")
strict = load(HERE / "pyv003_strict.py", "pyv003_strict")
strict.install(fx)

PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", f"/tmp/{PREFIX}"))
UPSTREAM = (f"{SUBNET}.12", 7400)
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
CHECKS = []
OUT = []
M = fx.Markers()
C = fx.Captures(M)


def clean(value):
    if isinstance(value, str):
        return M.redact(value)
    if isinstance(value, dict):
        return {clean(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean(v) for v in value]
    return value


def emit(event, **fields):
    line = json.dumps(clean({"event": event, **fields}), sort_keys=True, default=str, ensure_ascii=False)
    OUT.append(line)
    print(line, flush=True)


def check(name, ok, **fields):
    CHECKS.append((name, bool(ok)))
    emit("check", name=name, ok=bool(ok), **fields)


def differences(declared, got):
    a, b = declared.to_dict(), got.to_dict()
    return sorted(key for key in set(a) | set(b) if a.get(key) != b.get(key))


def declarations(p, secret_name, webhook_secret):
    literal = 'ordinary "text" \\ with café\nsecond line\n'
    app = App(f"{p}-rapp", image=IMAGE, command=["sh", "-c", "sleep 3600"], port=8080, health="/healthz",
              metrics_port=9090, env={"PLAIN": "x", "FROM_SECRET": Secret(secret_name)},
              files={"/pyv/config": literal, "/pyv/credential": Secret(secret_name)},
              labels={"tier": "regression"}, requires={p: "m3"}, reserved_cpu=0.5, reserved_memory="128Mi",
              max_memory="512Mi", stop_timeout="2s", scale=1, max_runtime="2h")
    job = Job(f"{p}-rjob", image=IMAGE, command=["true"], schedule="0 3 * * *", timezone="Europe/Madrid",
              retries=2, overlap="allow", timeout="10m", requires={p: "m3"}, stop_timeout="2s",
              files={"/pyv/config": literal})
    hook = Webhook(f"{p}-rhook", url="https://hooks.pyv3.invalid/in", events=["app.created", "run.*"],
                   secret=Secret(webhook_secret))
    sheet = PriceSheet(currency="EUR", basis="used", rules=[
        Price(match={"zone": "a"}, cpu_core_hour="0.0400", memory_gib_hour="0.005", disk_gib_month="0.10"),
        Price(cpu_core_hour="0.05", memory_gib_hour="0.006", disk_gib_month="0.12")])
    return app, job, hook, sheet


def stored_declarations(admin, p):
    secret_name, webhook_secret = f"{p}-rsec", f"{p}-rhooksec"
    admin.secrets.set(secret_name, f"PYV3-regression-{uuid.uuid4().hex}")
    admin.secrets.set(webhook_secret, f"PYV3-regression-{uuid.uuid4().hex}")
    admin.machines.label("0000000000000003", {p: "m3"})
    app, job, hook, sheet = declarations(p, secret_name, webhook_secret)
    try:
        receipt = admin.deploy(app, job, hook, sheet)
        emit("deployed", revision=receipt.revision, changes=[(c.action, c.kind, c.resource_id) for c in receipt.changes])
        check("one deployment created the app, the job, the webhook and the price sheet",
              sorted(c.kind for c in receipt.changes) == ["app", "job", "prices", "webhook"]
              and all(c.action == "create" for c in receipt.changes),
              kinds=sorted(c.kind for c in receipt.changes))
        rows = {}
        for name, declared, get, listing in (
            ("app", app, lambda: admin.apps.get(app.id), lambda: admin.apps.list()),
            ("job", job, lambda: admin.jobs.get(job.id), lambda: admin.jobs.list()),
            ("webhook", hook, lambda: admin.webhooks.get(hook.id), lambda: admin.webhooks.list()),
        ):
            got = get()
            listed = [item for item in listing() if item.id == declared.id]
            row = {"type": type(got).__name__, "get_differences": differences(declared, got),
                   "list_matches": len(listed), "list_differences": differences(declared, listed[0]) if listed else None,
                   "get_equals_list": bool(listed) and got.to_dict() == listed[0].to_dict()}
            rows[name] = row
            emit("declaration read", resource=name, **row)
            check(f"{name} get and list return what was declared",
                  type(got) is type(declared) and not row["get_differences"] and len(listed) == 1
                  and not row["list_differences"] and row["get_equals_list"])
        got = admin.prices.get()
        from decimal import Decimal
        rules_equal = len(got.rules) == len(sheet.rules) and all(
            dict(a.match) == dict(b.match) and all(
                Decimal(getattr(a, name)) == Decimal(getattr(b, name))
                for name in ("cpu_core_hour", "memory_gib_hour", "disk_gib_month"))
            for a, b in zip(sheet.rules, got.rules))
        row = {"type": type(got).__name__, "get_differences": differences(sheet, got),
               "currency_basis_equal": (got.currency, got.basis) == (sheet.currency, sheet.basis),
               "rules_equal_as_decimals": rules_equal,
               "canonical_equal": got._canonical() == sheet._canonical(),
               "declared_prices": [r.cpu_core_hour for r in sheet.rules], "returned_prices": [r.cpu_core_hour for r in got.rules]}
        emit("declaration read", resource="price sheet", **row)
        check("price sheet get returns what was declared (currency, basis, rules; prices equal as decimals)",
              type(got) is PriceSheet and row["currency_basis_equal"] and rules_equal and row["canonical_equal"])
        emit("declared fields", app=sorted(app.to_dict()), job=sorted(job.to_dict()), webhook=sorted(hook.to_dict()),
             price_sheet=sorted(sheet.to_dict()), webhook_events=list(admin.webhooks.get(hook.id).events),
             job_schedule=admin.jobs.get(job.id).schedule, sheet_rules=len(admin.prices.get().rules))
    finally:
        for call in (lambda: admin.apps.remove(app.id), lambda: admin.jobs.remove(job.id),
                     lambda: admin.webhooks.remove(hook.id), admin.prices.remove,
                     lambda: admin.secrets.remove(secret_name), lambda: admin.secrets.remove(webhook_secret)):
            try:
                call()
            except errors.ContainerAppsError as error:
                emit("cleanup", error=type(error).__name__, code=error.code)
        admin.machines.label("0000000000000003", {p: None})
        time.sleep(1)
    check("nothing of this check is left", not [a.id for a in admin.apps.list() if a.id.startswith(p)]
          and not [j.id for j in admin.jobs.list() if j.id.startswith(p)]
          and not [w.id for w in admin.webhooks.list() if w.id.startswith(p)])


def fixture_key(real_key, ca_text):
    _, meta_part, secret = real_key.split(".")
    meta = json.loads(fx.unb64url(meta_part))
    meta["ca_certificate"] = ca_text
    return f"nca_v1.{fx.b64url(json.dumps(meta).encode())}.{secret}"


def cluster_header(init_key, meta):
    with TemporaryDirectory(prefix="pyv003-reg-") as directory:
        base = Path(directory)
        (base / "a").mkdir()
        ca, context = loopback.make_certificates(base / "a")
        upstream = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        upstream.minimum_version = ssl.TLSVersion.TLSv1_2
        upstream.load_verify_locations(cadata=meta["ca_certificate"])
        FX = fx.Fixture(context, upstream, UPSTREAM, "wrong-cluster", M)
        endpoint = FX.start()
        key = fixture_key(init_key, ca)
        M.add_key("init", init_key)
        M.add("init-fixture-key", key, "init")
        M.add("init-fixture-metadata", key.split(".")[1], "init")
        FX.register(init_key, key)
        value = f'PYV3-password-{uuid.uuid4().hex} "quoted" \\ back'
        M.add("password-1", value, "write-value")
        once = json.dumps(value)[1:-1]
        twice = json.dumps(once)[1:-1]
        secret_part = key.split(".")[2]
        metadata_part = key.split(".")[1]
        cases = [
            ("another cluster, no secret text", "other-cluster-" + uuid.uuid4().hex[:12], "GET", "/v3/apps/regx", None),
            ("header carries the key's secret part", secret_part, "GET", "/v3/apps/regx", None),
            ("header carries the key's metadata part", metadata_part, "GET", "/v3/apps/regx", None),
            ("header carries the call's value (raw)", value, "PUT", "/v3/secrets/regx", value),
            ("header carries the call's value (JSON-escaped once)", once, "PUT", "/v3/secrets/regx", value),
            ("header carries the call's value (JSON-escaped twice)", twice, "PUT", "/v3/secrets/regx", value),
        ]
        for name, header, method, path, written in cases:
            FX.cluster_id = header
            rule = FX.arm(name, path, lambda c, f: fx.Reply(400, {}, json.dumps(
                {"error": {"code": "invalid", "message": "synthetic"}}).encode()), method=method, count=1)
            client = Cluster(endpoint, api_key=key, timeout=10)
            try:
                try:
                    if written is None:
                        client.apps.get("regx")
                    else:
                        client.secrets.set("regx", written)
                except errors.ContainerAppsError as error:
                    C.context = "cluster header mismatch"
                    C.error(name, error)
                    check(f"mismatch of the cluster ID header is an AuthenticationError ({name})",
                          type(error) is errors.AuthenticationError and rule.hits == 1 and "belongs to cluster" in str(error),
                          got=type(error).__name__, message=str(error)[:120])
                else:
                    check(f"mismatch of the cluster ID header is an AuthenticationError ({name})", False, got="no exception")
            finally:
                FX.disarm(rule)
                client.close()
        hits, counts = C.scan_all()
        emit("cluster header scan", captures=len(C.items), hits=len(hits), by_marker=sorted({m for h in hits for m in h["markers"]}))
        check("no form of the key parts or of the call value stays in the cluster-ID mismatch errors", not hits,
              captures=len(C.items))
        FX.stop()


def main():
    wheel = sys.argv[1]
    init_key = (WORK / "api_key").read_text().strip()
    meta = json.loads(fx.unb64url(init_key.split(".")[1]))
    emit("installed SDK", version=sdk.__version__, python=sys.version.split()[0], package=sdk.__file__,
         wheel_sha256=hashlib.sha256(Path(wheel).read_bytes()).hexdigest(), live_prefix=PREFIX)
    check("SDK is the installed wheel", "site-packages" in sdk.__file__ and sys.flags.isolated)
    p = f"p3r{sys.version_info.minor:02d}x{uuid.uuid4().hex[:5]}"
    with Cluster(f"https://{UPSTREAM[0]}:{UPSTREAM[1]}", api_key=init_key, timeout=30) as admin:
        status = admin.status()
        check("cluster reachable with the correct cluster ID header", status.id == meta["cluster_id"])
        stored_declarations(admin, p)
    cluster_header(init_key, meta)
    failed = [name for name, ok in CHECKS if not ok]
    emit("summary", checks=len(CHECKS), passed=len(CHECKS) - len(failed), failed=failed)
    check_text = "\n".join(OUT)
    sys.exit(0 if not failed and not M.scan(check_text) else 1)


if __name__ == "__main__":
    main()
