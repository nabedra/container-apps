#!/usr/bin/env python3
"""PYV-003 combined run: installed SDK, live v3 cluster and a local HTTPS fixture, in one run.

Run inside a venv that has the candidate wheel installed, with `-I`:
  LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python -I pyv003_live.py WHEEL OUTPUT_PREFIX
The cluster is the live.sh fixture. Every SDK call goes through a local TLS fixture that forwards
to the cluster and answers chosen requests with errors that echo credentials.
Output is JSON lines on stdout; credential material never reaches it.
"""

import gzip
import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import threading
import time
import traceback
import warnings
from collections import Counter
from dataclasses import asdict
from importlib.metadata import distribution
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import nabedra_container_apps as sdk
from nabedra_container_apps import App, Cluster, Job, Secret, errors

HERE = Path(__file__).resolve().parent


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


loopback = load(HERE / "PYV-002-PYV-003.py", "pyv_loopback")
fx = load(HERE / "pyv003_fixture.py", "pyv003_fixture")

PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
WORK = Path(os.environ.get("LIVE_WORK", f"/tmp/{PREFIX}"))
IMAGE = f"{SUBNET}.29:5000/live/busybox:stable"
UPSTREAM = (f"{SUBNET}.12", 7400)
ROOT = "/dev/shm/nca-workload-files"
MACHINES = ("m1", "m2", "m3", "m4")
LITERAL = "/pyv/config"
SECRET_FILE = "/pyv/credential"
T0 = time.monotonic()

M = fx.Markers()
C = fx.Captures(M)
OUT = []
CHECKS = []
SEEN = {}


# ---- output -------------------------------------------------------------------------------------

def clean(value):
    if isinstance(value, str):
        return M.redact(value)
    if isinstance(value, dict):
        return {clean(k): clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [clean(v) for v in value]
    return value


def emit(event, **fields):
    line = json.dumps(clean({"event": event, "t": round(time.monotonic() - T0, 2), **fields}),
                      sort_keys=True, default=str, ensure_ascii=False)
    OUT.append(line)
    print(line, flush=True)


def check(name, ok, **fields):
    CHECKS.append((name, bool(ok)))
    emit("check", name=name, ok=bool(ok), **fields)
    return bool(ok)


def phase(function):
    def run(*args, **kwargs):
        started = time.monotonic()
        emit("phase start", phase=function.__name__)
        try:
            return function(*args, **kwargs)
        except Exception as error:
            CHECKS.append((f"phase {function.__name__} completed", False))
            emit("phase failed", phase=function.__name__, exception=type(error).__name__,
                 detail=str(error)[:600], traceback=traceback.format_exc()[-3000:])
        finally:
            emit("phase end", phase=function.__name__, seconds=round(time.monotonic() - started, 2))
    return run


# ---- fixture machines ----------------------------------------------------------------------------

def run(*words, input=None, check=True, timeout=90):
    result = subprocess.run(words, input=input, text=True, capture_output=True, timeout=timeout,
                            stdin=subprocess.DEVNULL if input is None else None)
    if check and result.returncode:
        raise AssertionError(f"command failed ({result.returncode}): {' '.join(words[:5])} {result.stderr[:400]}")
    return result


def mx(machine, *words, **kwargs):
    return run("docker", "exec", "-i", f"{PREFIX}-{machine}", *words, **kwargs)


def inner(machine, *words, **kwargs):
    return mx(machine, "docker", *words, **kwargs)


def wait(predicate, seconds=60, interval=0.5, *, what):
    deadline = time.monotonic() + seconds
    last = None
    while time.monotonic() < deadline:
        last = predicate()
        if last:
            return last
        time.sleep(interval)
    raise AssertionError(f"no {what} within {seconds}s")


def containers(machine, needle, *, all=False, run_id=None):
    options = ["-a"] if all else []
    rows = inner(machine, "ps", *options, "--filter", "label=nca.alloc",
                 "--format", '{{.ID}} {{.Label "nca.alloc"}}').stdout.splitlines()
    return [cid for cid, alloc in map(str.split, rows) if needle in alloc and (run_id is None or run_id in alloc)]


def inspect(machine, cid):
    return json.loads(inner(machine, "inspect", cid).stdout)[0]


def stages(machine):
    text = mx(machine, "sh", "-c", f"ls -A {ROOT} 2>/dev/null || true").stdout
    return sorted(text.split())


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def hunt(base_patterns):
    """Files under the volatile directories of every machine that contain any sentinel."""
    found = {}
    for machine in MACHINES:
        out = mx(machine, "sh", "-c",
                 "cat >/tmp/.pyv3-pat; grep -rlFa -D skip -s --exclude=.pyv3-pat -f /tmp/.pyv3-pat "
                 "/dev/shm /tmp /run /var/tmp 2>/dev/null; rm -f /tmp/.pyv3-pat; true",
                 input="\n".join(base_patterns) + "\n").stdout.split()
        found[machine] = out
    return found


def observe_mounts(machine, cid, expected, label):
    data = inspect(machine, cid)
    C.add(f"docker inspect {label}", "docker inspect", json.dumps(data, sort_keys=True), ())
    mounts = {m["Destination"]: m for m in data["Mounts"] if m["Destination"] in expected}
    assert sorted(mounts) == sorted(expected), sorted(mounts)
    seen = set()
    for path, digest in sorted(expected.items()):
        mount = mounts[path]
        source = mount["Source"]
        parent = os.path.dirname(source)
        seen.add(parent)
        assert mount["Type"] == "bind" and mount["RW"] is False and source.startswith(ROOT + "/"), mount
        stage_meta = mx(machine, "stat", "-c", "%a %u %g", parent).stdout.strip()
        file_meta = mx(machine, "stat", "-c", "%a %u %g", source).stdout.strip()
        host_digest = mx(machine, "sha256sum", source).stdout.split()[0]
        probe = inner(machine, "exec", cid, "sh", "-c",
                      f"(echo unwanted >> {path}) 2>&1; echo rc=$?; stat -c %a {path}", check=False).stdout
        emit("workload file mount", machine=machine, label=label, path=path, read_only_bind=True,
             stage_parent=stage_meta, host_file=file_meta, host_digest_matches=host_digest == digest,
             write_probe=probe.replace("\n", " ").strip(), expected_digest=digest)
        check(f"{label} {path} host file is read-only bind with the expected digest",
              stage_meta == "700 0 0" and host_digest == digest and "rc=0" not in probe and "Read-only" in probe)
    return seen


# ---- helpers for captures and errors ---------------------------------------------------------------

def expect(label, action, kind, *, source="fixture", quiet=False, context=None):
    previous = C.context
    if context:
        C.context = context
    try:
        try:
            action()
        except errors.ContainerAppsError as error:
            ok = type(error) is kind
            C.error(label, error)
            SEEN.setdefault(type(error).__name__, Counter())[source] += 1
            if not quiet or not ok:
                check(f"{label} raises {kind.__name__}", ok, got=type(error).__name__, code=error.code,
                      status=error.status, source=source, message=str(error)[:160])
            return error
        except Exception as error:
            check(f"{label} raises {kind.__name__}", False, got=type(error).__name__)
            C.add(label, "str", str(error))
            return None
        check(f"{label} raises {kind.__name__}", False, got="no exception")
        return None
    finally:
        C.context = previous


def injected(label, path, action, call, kind, *, method=None, count=None, context=None, quiet=False):
    rule = FX.arm(label, path, action, method=method, count=count)
    try:
        error = expect(label, call, kind, context=context, quiet=quiet)
    finally:
        FX.disarm(rule)
    if not quiet:
        check(f"{label} fault was served by the fixture", rule.hits >= 1, hits=rule.hits)
    elif rule.hits < 1:
        check(f"{label} fault was served by the fixture", False, hits=rule.hits)
    return error


def fixture_key(real_key, ca_text):
    _, meta_part, secret = real_key.split(".")
    meta = json.loads(fx.unb64url(meta_part))
    meta["ca_certificate"] = ca_text
    return f"nca_v1.{fx.b64url(json.dumps(meta).encode())}.{secret}"


def snap(label, obj, *, public=None, allow=(), public_allow=None):
    C.obj(label, obj, public=obj if public is None else public, allow=allow, public_allow=public_allow)


# ---- state ----------------------------------------------------------------------------------------

S = SimpleNamespace()
FX = None
EVENTS = []
WATCH_ERRORS = []


def sentinel(kind, tail=""):
    base = f"PYV3-{kind}-{uuid4().hex}"
    return SimpleNamespace(base=base, value=base + tail)


# ---- phases ---------------------------------------------------------------------------------------

@phase
def setup(wheel):
    init_key = (WORK / "api_key").read_text().strip()
    parts = init_key.split(".")
    meta = json.loads(fx.unb64url(parts[1]))
    S.init_key, S.meta, S.cluster_id = init_key, meta, meta["cluster_id"]
    M.add_key("init", init_key)
    S.s1 = sentinel("secret-1")
    S.s2 = sentinel("secret-2", '\n"quoted" café')
    S.s3 = sentinel("secret-3", ' \\ "x" 日本')
    S.pw1 = sentinel("password-1", ' "quoted" é')
    S.pw2 = sentinel("password-2", " \\ ñ")
    S.lit = sentinel("literal", '\nsecond line "quoted" café\n')
    for name, label in (("s1", "secret-1"), ("s2", "secret-2"), ("s3", "secret-3"), ("pw1", "password-1"),
                        ("pw2", "password-2"), ("lit", "literal")):
        M.add(label, getattr(S, name).value, "literal" if name == "lit" else "write-value")
    S.prefix = f"p3{sys.version_info.minor:02d}x{uuid4().hex[:5]}"
    emit("installed SDK", version=distribution("nabedra-container-apps").version, python=sys.version.split()[0],
         ssl=__import__("ssl").OPENSSL_VERSION, package=sdk.__file__, prefix=S.prefix,
         wheel_sha256=hashlib.sha256(Path(wheel).read_bytes()).hexdigest(),
         candidate_sha256=(WORK / "candidate.sha256").read_text().split()[0],
         live_prefix=PREFIX, subnet=SUBNET)
    dist = distribution("nabedra-container-apps")
    check("SDK is the installed wheel", dist.version == sdk.__version__ == "1.2.0" and "site-packages" in sdk.__file__
          and Path(sdk.__file__).resolve() == Path(dist.locate_file("nabedra_container_apps/__init__.py")).resolve()
          and sys.prefix != sys.base_prefix and sys.flags.isolated)


def start_fixture(workdir):
    global FX
    import ssl
    for name in ("a", "b"):
        (workdir / name).mkdir()
    ca, context = loopback.make_certificates(workdir / "a")
    ca2, _ = loopback.make_certificates(workdir / "b")
    S.ca, S.ca2 = ca, ca2
    upstream = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    upstream.minimum_version = ssl.TLSVersion.TLSv1_2
    upstream.load_verify_locations(cadata=S.meta["ca_certificate"])
    FX = fx.Fixture(context, upstream, UPSTREAM, S.cluster_id, M)
    S.endpoint = FX.start()
    S.fixture_key = fixture_key(S.init_key, ca)
    M.add("init-fixture-key", S.fixture_key, "init")
    M.add("init-fixture-metadata", S.fixture_key.split(".")[1], "init")
    FX.register(S.init_key, S.fixture_key)
    S.wrong_ca_key = fixture_key(S.init_key, ca2)
    emit("fixture listening", endpoint=S.endpoint, upstream=f"{UPSTREAM[0]}:{UPSTREAM[1]}")


def client(key=None, timeout=30, endpoint=None):
    return Cluster(endpoint or S.endpoint, api_key=key or S.fixture_key, timeout=timeout)


@phase
def baseline():
    C.context = "success"
    with Cluster(f"https://{UPSTREAM[0]}:{UPSTREAM[1]}", api_key=S.init_key, timeout=30) as direct:
        status = direct.status()
        snap("direct status", status)
        check("direct control reaches the cluster", status.id == S.cluster_id, voters=status.voter_ids)
    S.admin = client()
    snap("admin client", S.admin, public={"endpoint": S.admin.endpoint})
    C.add("transport repr", "repr", repr(S.admin._transport))
    C.add("transport key repr", "repr", repr(S.admin._transport._key))
    status = S.admin.status()
    snap("cluster status", status)
    check("status through the fixture", status.id == S.cluster_id and status.quorum_available)
    machines = S.admin.machines.list()
    for machine in machines:
        snap("machine", machine)
    check("four active machines", len(machines) == 4 and all(m.state == "active" for m in machines))
    snap("cluster resources", S.admin.resources())
    S.pump = threading.Thread(target=pump, daemon=True)
    S.pump.start()


def pump():
    try:
        S.watch = S.admin.watch()
        snap("watch", S.watch, public={})
        for event in S.watch:
            EVENTS.append(event)
    except Exception as error:
        WATCH_ERRORS.append(error)


@phase
def issuance():
    C.context = "success"
    admin = S.admin
    key = admin.tokens.create(scope="read")
    S.issued = key
    value = key.value
    check("issued key has the nca_v1 shape", value.startswith("nca_v1.") and value.count(".") == 2)
    M.add_key("issued", value)
    S.issued_fixture_key = fixture_key(value, S.ca)
    M.add("issued-fixture-key", S.issued_fixture_key, "issued")
    M.add("issued-fixture-metadata", S.issued_fixture_key.split(".")[1], "issued")
    FX.register(value, S.issued_fixture_key)
    check("issued key is a different credential", value.split(".")[2] != S.init_key.split(".")[2])
    public = asdict(key)
    del public["value"], public["bootstrap"]
    snap("api issuance", key, public=public)
    C.add("api issuance value field", "issuance field", json.dumps({"value": key.value}), allow=("issued",))
    check("issuance value field holds only issued material", not M.scan(key.value, allow=("issued",)))
    S.A = client(S.issued_fixture_key)
    snap("issued key client", S.A, public={"endpoint": S.A.endpoint})
    status = S.A.status()
    check("issued read key authenticates through the fixture", status.id == S.cluster_id)
    join = admin.machines.invite()
    S.join = join
    token = join.value
    payload = token.split("_", 1)[1]
    bearer = json.loads(fx.unb64url(payload))["bearer"]
    M.add("join-token", token, "join")
    M.add("join-payload", payload, "join")
    M.add("join-bearer", bearer, "join")
    script = join.bootstrap
    M.add("bootstrap-script", script, "bootstrap")
    M.add("bootstrap-head", script[:240], "bootstrap")
    M.add("bootstrap-tail", script[-240:], "bootstrap")
    check("bootstrap embeds the join token", token in script, bootstrap_chars=len(script))
    public = asdict(join)
    del public["value"], public["bootstrap"]
    snap("join issuance", join, public=public)
    C.add("join issuance value field", "issuance field", json.dumps({"value": join.value}), allow=("join",))
    C.add("join issuance bootstrap field", "issuance field", json.dumps({"bootstrap": join.bootstrap}),
          allow=("join", "bootstrap"))
    check("join value field holds only join material", not M.scan(join.value, allow=("join",)))
    check("bootstrap field holds only join and bootstrap material",
          not M.scan(join.bootstrap, allow=("join", "bootstrap")))
    tokens = admin.tokens.list()
    for item in tokens:
        snap("token metadata", item)
    check("token listing carries no values", all(t.value is None and t.bootstrap is None for t in tokens),
          tokens=len(tokens))
    S.token_ids = {item.id for item in tokens}


@phase
def registries_and_secrets():
    C.context = "success"
    admin = S.admin
    S.host = "registry.pyv3.invalid"
    S.sa, S.sb = f"{S.prefix}-sa", f"{S.prefix}-sb"
    first = admin.registries.set(S.host, username="pyv3-user", password=S.pw1.value)
    snap("registry result 1", first)
    snap("registry get", admin.registries.get(S.host))
    for item in admin.registries.list():
        snap("registry list item", item)
    try:
        snap("registry test", admin.registries.test(S.host))
    except errors.ContainerAppsError as error:
        C.error("registry test error", error)
        emit("registry test", error=type(error).__name__)
    second = admin.registries.set(S.host, username="pyv3-user", password=S.pw2.value)
    snap("registry result 2", second)
    check("two registry passwords written", True)
    v1 = admin.secrets.set(S.sa, S.s1.value)
    snap("secret result 1", v1)
    v3 = admin.secrets.set(S.sb, S.s3.value)
    snap("secret result 3", v3)
    S.sa_version = v1.version
    for item in admin.secrets.list():
        snap("secret list item", item)
    snap("secret get", admin.secrets.get(S.sa))
    admin.machines.label("0000000000000003", {S.prefix: "m3"})
    check("secret metadata only", all(getattr(v, "value", None) is None for v in (v1, v3)),
          versions=[v1.version, v3.version])


SHELL = """S=/pyv/credential; L=/pyv/config
echo "secret-digest $(sha256sum $S | cut -d' ' -f1)"
echo "literal-digest $(sha256sum $L | cut -d' ' -f1)"
if (echo x >> $S) 2>/dev/null; then echo secret-write allowed; else echo secret-write denied; fi
echo "mode $(stat -c %a $S) uid $(id -u)"
"""


def logs_of(stream):
    with stream as lines:
        return list(lines)


def last_report(logs):
    pods = [log.pod_id or log.run_id for log in logs if log.message.startswith("secret-digest")]
    if not pods:
        return None
    last = pods[-1]
    mine = [log.message for log in logs if (log.pod_id or log.run_id) == last]
    digest = next(m.split()[1] for m in mine if m.startswith("secret-digest"))
    return {"pod": last, "digest": digest, "denied": "secret-write denied" in mine,
            "allowed": "secret-write allowed" in mine, "mode": next((m for m in mine if m.startswith("mode ")), None),
            "lines": mine}


@phase
def deploy_flow():
    C.context = "success"
    admin, p = S.admin, S.prefix
    files = {LITERAL: S.lit.value, SECRET_FILE: Secret(S.sa)}
    S.app = App(f"{p}-app", image=IMAGE, command=["sh", "-ec", SHELL + "exec sleep 3600"], port=None,
                requires={p: "m3"}, stop_timeout="1s", files=files)
    S.job = Job(f"{p}-job", image=IMAGE, requires={p: "m3"}, stop_timeout="1s", timeout="5m",
                command=["sh", "-ec", "until test -e /tmp/open; do sleep 0.2; done\n" + SHELL],
                files={LITERAL: S.lit.value, SECRET_FILE: Secret(S.sb)})
    snap("input app", S.app, public=S.app, public_allow=("literal",))
    snap("input job", S.job, public=S.job, public_allow=("literal",))
    preview = admin.deploy(S.app, S.job, dry_run=True)
    snap("preview", preview, public=[asdict(c) for c in preview.changes] + [preview.resolved_images])
    files_state = [c.diff.get("pod_spec", {}).get("after", {}).get("files") if isinstance(c.diff.get("pod_spec"), dict)
                   else None for c in preview.changes]
    emit("preview", changes=[(c.action, c.kind, c.resource_id, c.requires_rollout) for c in preview.changes],
         files_in_diff=files_state, diff_keys=[sorted(c.diff) for c in preview.changes])
    check("preview has two creates and no sentinel", len(preview.changes) == 2
          and not M.scan(C.public([asdict(c) for c in preview.changes])))
    S.revision_before = admin.status().revision
    receipt = admin.deploy(preview)
    S.receipt = receipt
    snap("commit", receipt, public=[asdict(c) for c in receipt.changes])
    check("commit created both and revision advanced once", receipt.action == "created"
          and receipt.revision == S.revision_before + 1, revision=receipt.revision)
    ready = receipt.wait_ready(timeout="120s")
    snap("deployment status", ready)
    S.app_cid = wait(lambda: (containers("m3", S.app.id) or [None])[0], 60, what="app container")
    expected_app = {LITERAL: sha(S.lit.value), SECRET_FILE: sha(S.s1.value)}
    S.stages = observe_mounts("m3", S.app_cid, expected_app, "app")
    S.stage_names = {os.path.basename(path) for path in S.stages}
    check("app stage exists while running", len(stages("m3")) >= 1, stage_count=len(stages("m3")))
    logs = wait(lambda: (lambda l: l if last_report(l) else None)(logs_of(admin.apps.logs(S.app.id))), 60,
                what="app report")
    for log in logs:
        snap("app log line", log)
    report = last_report(logs)
    emit("app report", report=report)
    check("app reports the secret digest and write denied",
          report["digest"] == sha(S.s1.value) and report["denied"] and not report["allowed"]
          and report["mode"] == "mode 444 uid 0", digest_equal=report["digest"] == sha(S.s1.value))
    check("app logs carry no secret or literal sentinel", not M.scan("\n".join(l.message for l in logs)))
    # manual job
    run = admin.jobs.run(S.job.id)
    S.run = run
    snap("job run", run)
    job_cid = wait(lambda: (containers("m3", S.job.id, run_id=run.id) or [None])[0], 60, what="job container")
    S.stage_names |= {os.path.basename(path) for path in observe_mounts(
        "m3", job_cid, {LITERAL: sha(S.lit.value), SECRET_FILE: sha(S.s3.value)}, "job")}
    inner("m3", "exec", job_cid, "touch", "/tmp/open")
    done = admin.jobs.runs.wait(run.id, timeout="120s")
    snap("job run done", done)
    jlogs = logs_of(admin.jobs.runs.logs(run.id, attempt=1))
    for log in jlogs:
        snap("job log line", log)
    jreport = last_report(jlogs)
    emit("job report", state=done.state, exit_code=done.exit_code, report=jreport)
    check("job succeeded and reports the secret digest and write denied", done.state == "succeeded"
          and jreport and jreport["digest"] == sha(S.s3.value) and jreport["denied"] and not jreport["allowed"])
    check("job logs carry no secret or literal sentinel", not M.scan("\n".join(l.message for l in jlogs)))
    snap("job run listing", admin.jobs.runs.list(S.job.id), public=[asdict(r) for r in admin.jobs.runs.list(S.job.id)])
    # fetched declarations, history
    app_d, job_d = admin.apps.get(S.app.id), admin.jobs.get(S.job.id)
    for label, declaration in (("fetched app", app_d), ("fetched job", job_d)):
        wire = declaration.to_dict()
        snap(label, declaration, public=declaration, public_allow=("literal",))
        check(f"{label} round-trips the literal and keeps the secret as a reference",
              wire["files"][LITERAL] == S.lit.value
              and wire["files"][SECRET_FILE] == {"secret": S.sa if label == "fetched app" else S.sb})
    history = admin.apps.history(S.app.id)
    for revision in history:
        snap("app history", revision, public=revision, public_allow=("literal",))
    check("history round-trips the literal and keeps the secret as a reference",
          len(history) >= 1 and history[0].spec["files"][LITERAL] == S.lit.value
          and history[0].spec["files"][SECRET_FILE] == {"secret": S.sa}, revisions=len(history))
    try:
        raw = admin._transport.paginate(f"/v3/jobs/{S.job.id}/history")
        C.add("job history", "public", json.dumps(raw, default=str), allow=("literal",))
        emit("job history", items=len(raw))
    except errors.ContainerAppsError as error:
        emit("job history", error=type(error).__name__, code=error.code)
        C.error("job history error", error)
    # pod and run status
    for pod in admin.apps.pods(S.app.id):
        snap("app pod", pod)
    snap("app status", admin.apps.status(S.app.id))
    for pod in admin.machines.pods("0000000000000003"):
        snap("machine pod", pod)
    S.docker_job = job_cid
    S.generation = admin.apps.status(S.app.id).generation


def events_for(app_id, since):
    return [e for e in EVENTS[since:] if e.app_id == app_id]


@phase
def rollout():
    C.context = "success"
    admin = S.admin
    app_id = S.app.id
    time.sleep(2)
    base_events = len(EVENTS)
    pods0 = {pod.id for pod in admin.apps.pods(app_id)}
    boxes0 = set(containers("m3", app_id, all=True))
    gen0 = admin.apps.status(app_id).generation
    v0 = admin.secrets.get(S.sa).version
    for attempt in range(3):
        info = admin.secrets.set(S.sa, S.s1.value)
        snap("equal secret write", info)
        assert info.version == v0
        time.sleep(1)
    time.sleep(25)
    gen1 = admin.apps.status(app_id).generation
    pods1 = {pod.id for pod in admin.apps.pods(app_id)}
    boxes1 = set(containers("m3", app_id, all=True))
    evs = events_for(app_id, base_events)
    emit("equal value window", writes=3, generation=(gen0, gen1), version=v0, pods_equal=pods0 == pods1,
         containers_equal=boxes0 == boxes1, app_events=Counter(e.type for e in evs))
    check("the same secret value causes zero rollout",
          gen1 == gen0 and pods0 == pods1 and boxes0 == boxes1 and not evs and
          admin.secrets.get(S.sa).version == v0, generation=gen1, events=len(evs))
    base_events = len(EVENTS)
    info = admin.secrets.set(S.sa, S.s2.value)
    snap("changed secret write", info)
    check("a changed value is a new secret version", info.version == v0 + 1, version=info.version)
    wait(lambda: admin.apps.status(app_id).generation == gen0 + 1 and
         [p for p in admin.apps.pods(app_id) if p.ready and p.generation == gen0 + 1] and
         len(containers("m3", app_id)) == 1, 120, what="rolled app")
    time.sleep(30)
    status = admin.apps.status(app_id)
    evs = events_for(app_id, base_events)
    scheduled = [e for e in evs if e.type == "pod.scheduled"]
    emit("changed value window", generation=(gen0, status.generation), app_events=Counter(e.type for e in evs))
    check("a changed value rolls the referencing app once", status.generation == gen0 + 1
          and len(scheduled) == 1 and status.state == "ready", generation=status.generation,
          scheduled=len(scheduled))
    check("the job and its secret were not touched", not [e for e in EVENTS[base_events:] if e.job_id == S.job.id])
    cid = containers("m3", app_id)[0]
    S.stage_names |= {os.path.basename(path) for path in observe_mounts(
        "m3", cid, {LITERAL: sha(S.lit.value), SECRET_FILE: sha(S.s2.value)}, "app after rotation")}
    logs = logs_of(admin.apps.logs(app_id))
    report = last_report(logs)
    emit("app report after rotation", report=report)
    check("rolled pod reports the new digest and write denied", report["digest"] == sha(S.s2.value)
          and report["denied"] and not report["allowed"], pod=report["pod"])
    for log in logs:
        snap("app log line after rotation", log)
    check("rotated logs carry no sentinel", not M.scan("\n".join(l.message for l in logs)))
    S.app_cid = cid


@phase
def real_errors():
    admin, A, p = S.admin, S.A, S.prefix
    ctx = "real cluster errors"
    expect("real not found", lambda: admin.apps.get(f"{p}-missing"), errors.NotFoundError, source="cluster", context=ctx)
    expect("real forbidden secret write", lambda: A.secrets.set(f"{p}-forbid", S.s3.value), errors.ForbiddenError,
           source="cluster", context=ctx)
    expect("real forbidden registry write", lambda: A.registries.set(S.host, username="x", password=S.pw2.value),
           errors.ForbiddenError, source="cluster", context=ctx)
    expect("real conflict referenced secret", lambda: admin.secrets.remove(S.sa), errors.ConflictError,
           source="cluster", context=ctx)
    check("the referenced secret survived the refused removal", admin.secrets.get(S.sa).version >= 2)
    bad = {"resources": [{"kind": "app", "spec": {**S.app.to_dict(), "id": f"{p}-bad",
                                                  "files": {"/proc/pyv": S.lit.value, SECRET_FILE: {"secret": S.sa}}}}],
           "dry_run": False, "refresh_images": False, "adopt": []}
    expect("real server validation of a deployment", lambda: admin._transport.request(
        "POST", "/v3/deploy", bad, write="repeatable", redact=[S.lit.value]), errors.ValidationError,
        source="cluster", context=ctx)
    expect("real server validation of a secret write", lambda: admin._transport.request(
        "PUT", "/v3/secrets/Bad_Name", {"value": S.s3.value}, write="repeatable", redact=[S.s3.value]),
        errors.ValidationError, source="cluster", context=ctx)
    # deployment timeout and wait timeout against the real cluster
    slow = App(f"{p}-slow", image=IMAGE, port=8080, requires={p: "m3"}, stop_timeout="1s",
               command=["sh", "-ec", "sleep 25; mkdir -p /www; exec httpd -f -p 8080 -h /www"])
    slow_job = Job(f"{p}-slowjob", image=IMAGE, requires={p: "m3"}, stop_timeout="1s", timeout="2m",
                   command=["sh", "-ec", "sleep 40"])
    receipt = admin.deploy(slow, slow_job)
    snap("slow deploy", receipt, public=[asdict(c) for c in receipt.changes])
    expect("real deployment wait timeout", lambda: receipt.wait_ready(timeout="1s"), errors.DeploymentError,
           source="cluster", context=ctx)
    run = admin.jobs.run(slow_job.id)
    expect("real run wait timeout", lambda: admin.jobs.runs.wait(run.id, timeout="1s"), errors.WaitTimeoutError,
           source="cluster", context=ctx)
    try:
        stream = admin.watch(cursor=1)
        first = next(iter(stream))
        stream.close()
        emit("real cursor 1", result="accepted", first_event=first.cursor)
    except errors.CursorExpiredError as error:
        C.error("real expired cursor", error)
        SEEN.setdefault("CursorExpiredError", Counter())["cluster"] += 1
        emit("real cursor 1", result="expired")
    admin.jobs.runs.cancel(run.id)
    try:
        admin.jobs.runs.wait(run.id, timeout="40s")
    except errors.ContainerAppsError:
        pass
    admin.jobs.remove(slow_job.id)
    admin.apps.remove(slow.id)
    S.slow = (slow.id, slow_job.id)


@phase
def echo_bundles():
    admin, p = S.admin, S.prefix
    ctx = "echo bundle (own credential, body and parts)"
    table = [("invalid", 400, errors.ValidationError), ("unauthenticated", 401, errors.AuthenticationError),
             ("forbidden", 403, errors.ForbiddenError), ("not_found", 404, errors.NotFoundError),
             ("conflict", 409, errors.ConflictError), ("unavailable", 503, errors.UnavailableError),
             ("cursor_expired", 410, errors.CursorExpiredError), ("future_error", 502, errors.ContainerAppsError)]
    for code, status, kind in table:
        name = f"{p}-f-{code.replace('_', '-')}"
        injected(f"fixture {code}", f"/v3/apps/{name}", fx.echo_bundle(status, code),
                 lambda: admin.apps.get(name), kind, context=ctx)
    gen_before = admin.apps.status(S.app.id).generation
    injected("fixture unknown outcome", f"/v3/apps/{S.app.id}:restart", fx.echo_bundle(504, "unknown_outcome"),
             lambda: admin.apps.restart(S.app.id), errors.UnknownOutcomeError, method="POST", count=None, context=ctx)
    check("restart with unknown outcome did not reach the cluster", admin.apps.status(S.app.id).generation == gen_before,
          generation=gen_before)
    # wait timeout chained to a transient echo
    run = admin.jobs.runs.list(S.job.id)[0]
    e = injected("fixture wait timeout with echoed 503", f"/v3/runs/{run.id}", fx.echo_bundle(503, "unavailable"),
                 lambda: admin.jobs.runs.wait(run.id, timeout="2s"), errors.WaitTimeoutError, context=ctx)
    check("wait timeout is chained to the transient error", e is not None and type(e.__cause__) is errors.UnavailableError)

    def failed_deployment(ctx_, fixture):
        text = fixture.echo_text(fixture.echo_items(ctx_))
        body = {"deployment_id": S.receipt.id, "revision": 1, "state": "failed", "apps": [], "message": "echo: " + text}
        return fx.Reply(200, {}, json.dumps(body).encode())
    injected("fixture failed deployment", f"/v3/deployments/{S.receipt.id}", failed_deployment,
             lambda: S.receipt.wait_ready(timeout="10s"), errors.DeploymentError, context=ctx)
    injected("fixture cursor expired on watch", "/v3/events", fx.echo_bundle(410, "cursor_expired"),
             lambda: next(iter(admin.watch(cursor=5))), errors.CursorExpiredError, context=ctx)

    def stream_error(ctx_, fixture):
        text = fixture.echo_text(fixture.echo_items(ctx_))
        line = json.dumps({"error": {"code": "invalid", "message": "echo: " + text,
                                     "request_id": ctx_.bearer.split(".")[-1]}}) + "\n"
        return fx.Reply(200, {}, line.encode(), content_type="application/x-ndjson")
    injected("fixture stream error line on events", "/v3/events", stream_error,
             lambda: next(iter(admin.watch(cursor=5))), errors.ValidationError, context=ctx)
    injected("fixture stream error line on logs", f"/v3/apps/{S.app.id}/logs", stream_error,
             lambda: logs_of(admin.apps.logs(S.app.id)), errors.ValidationError, context=ctx)

    def plain(status, content_type="text/plain"):
        def action(ctx_, fixture):
            return fx.Reply(status, {"X-Request-Id": ctx_.bearer.split(".")[-1]},
                            ("echo: " + fixture.echo_text(fixture.echo_items(ctx_))).encode(), content_type=content_type)
        return action
    injected("fixture non-JSON 200 echo", f"/v3/apps/{p}-f-plain", plain(200),
             lambda: admin.apps.get(f"{p}-f-plain"), errors.TransportError, context=ctx)
    injected("fixture non-JSON 502 echo", f"/v3/apps/{p}-f-html", plain(502, "text/html"),
             lambda: admin.apps.get(f"{p}-f-html"), errors.ContainerAppsError, context=ctx)

    def wrong_shape(ctx_, fixture):
        text = fixture.echo_text(fixture.echo_items(ctx_))
        return fx.Reply(200, {}, json.dumps({"id": text, "image": text, "files": {text: text}}).encode())
    injected("fixture wrong-shape 200 echo", f"/v3/apps/{p}-f-shape", wrong_shape,
             lambda: admin.apps.get(f"{p}-f-shape"), errors.TransportError, context=ctx)

    def redirect(ctx_, fixture):
        parts = ctx_.bearer.split(".")
        return fx.Reply(307, {"Location": f"https://127.0.0.1/{parts[1]}/{parts[2]}"}, b"")
    injected("fixture redirect echo", f"/v3/apps/{p}-f-redirect", redirect,
             lambda: admin.apps.get(f"{p}-f-redirect"), errors.TransportError, context=ctx)
    injected("fixture truncated body", f"/v3/apps/{p}-f-trunc",
             lambda c, f: fx.Reply(200, {}, b'{"id":"x"', action="truncate"),
             lambda: admin.apps.get(f"{p}-f-trunc"), errors.TransportError, context=ctx)
    injected("fixture dropped connection", f"/v3/apps/{p}-f-drop", lambda c, f: fx.Reply(action="drop"),
             lambda: admin.apps.get(f"{p}-f-drop"), errors.TransportError, context=ctx)
    with client(timeout=0.5) as quick:
        injected("fixture response timeout", f"/v3/apps/{p}-f-slow", lambda c, f: fx.Reply(200, {}, b"{}", delay=2.0),
                 lambda: quick.apps.get(f"{p}-f-slow"), errors.TransportError, context=ctx)
    # write bodies echoed
    ctx = "echo bundle (write bodies)"
    sw = f"{p}-sw"
    injected("fixture secret write echo", f"/v3/secrets/{sw}", fx.echo_bundle(400, "invalid"),
             lambda: admin.secrets.set(sw, S.s1.value), errors.ValidationError, method="PUT", count=1, context=ctx)
    check("echoed secret write was not applied", not any(i.id == sw for i in admin.secrets.list()))

    def applied(action):
        def wrap(c, f):
            reply = action(c, f)
            reply.forward_first = True
            return reply
        return wrap
    injected("fixture secret write applied then echo", f"/v3/secrets/{sw}", applied(fx.echo_bundle(400, "invalid")),
             lambda: admin.secrets.set(sw, S.s2.value), errors.ValidationError, method="PUT", count=1, context=ctx)
    check("applied write is visible in the cluster", admin.secrets.get(sw).version == 1)
    injected("fixture registry write echo", f"/v3/registries/{S.host}", fx.echo_bundle(400, "invalid"),
             lambda: admin.registries.set(S.host, username="pyv3-user", password=S.pw1.value),
             errors.ValidationError, method="PUT", count=1, context=ctx)
    injected("fixture registry write applied then echo", f"/v3/registries/{S.host}", applied(fx.echo_bundle(400, "invalid")),
             lambda: admin.registries.set(S.host, username="pyv3-user", password=S.pw2.value),
             errors.ValidationError, method="PUT", count=1, context=ctx)
    probe = App(f"{p}-echo", image=IMAGE, command=["sleep", "1"], port=None, requires={p: "m3"},
                files={LITERAL: S.lit.value, SECRET_FILE: Secret(S.sa)})
    injected("fixture deploy preview echo", "/v3/deploy", fx.echo_bundle(400, "invalid"),
             lambda: admin.deploy(probe, dry_run=True), errors.ValidationError, method="POST", count=1, context=ctx)
    preview = admin.deploy(probe, dry_run=True)
    injected("fixture deploy commit echo", "/v3/deploy", fx.echo_bundle(400, "invalid"),
             lambda: admin.deploy(preview), errors.ValidationError, method="POST", count=1, context=ctx)
    check("echoed deploy was not applied", not any(a.id == probe.id for a in admin.apps.list()))
    injected("fixture issuance create echo", "/v3/tokens", fx.echo_bundle(400, "invalid"),
             lambda: admin.tokens.create(scope="read"), errors.ValidationError, method="POST", count=1, context=ctx)
    # echo of both issued values and their parts at confirmation
    ctx = "echo bundle (issuance confirmation)"

    def confirm_bundle(ctx_, fixture):
        token_id = ctx_.path.split("/")[-1].removesuffix(":confirm")
        answer = fixture.issuances[token_id]
        items = [answer.get("value"), answer.get("bootstrap")]
        value = answer.get("value") or ""
        items += value.split(".")[1:] if value.startswith("nca_v1.") else [value.split("_", 1)[-1]]
        text = fixture.echo_text([item for item in items if item])
        return fx.envelope(400, "invalid", "echo: " + text, path=value.split(".")[1] if "." in value else None,
                           request_id=value.split(".")[-1] if "." in value else None)
    for label, call in (("api key", lambda: admin.tokens.create(scope="read")), ("join token", admin.machines.invite)):
        injected(f"fixture confirmation echo of issued {label}", r"/v3/tokens/[^/]+:confirm", confirm_bundle,
                 call, errors.ValidationError, method="POST", count=1, context=ctx)
        for answer in list(FX.issuances.values())[-1:]:
            register_issuance(answer, f"bundle-{label.split()[0]}")


def register_issuance(answer, tag):
    value = answer.get("value")
    if not value:
        return
    if value.startswith("nca_v1."):
        M.add_key(f"issued-{tag}", value)
    else:
        payload = value.split("_", 1)[1]
        M.add(f"join-token-{tag}", value, f"join-{tag}")
        M.add(f"join-payload-{tag}", payload, f"join-{tag}")
        M.add(f"join-bearer-{tag}", json.loads(fx.unb64url(payload))["bearer"], f"join-{tag}")
    script = answer.get("bootstrap")
    if script:
        M.add(f"bootstrap-script-{tag}", script, f"bootstrap-{tag}")
        M.add(f"bootstrap-head-{tag}", script[:240], f"bootstrap-{tag}")
        M.add(f"bootstrap-tail-{tag}", script[-240:], f"bootstrap-{tag}")


FIELDS = ("message", "path", "request_id", "code", "header")


def ascii_line(text):
    return json.dumps(text)[1:-1]


def isolated(label, context, path, method, call, targets, *, client_label="", count=1):
    """One request per (target, field): the peer echoes exactly that value in exactly that field."""
    mismatches = []
    total = 0
    for target, text in targets:
        for where in FIELDS:
            echoed = ascii_line(text) if where == "header" else text
            kind = errors.ContainerAppsError if where == "code" else errors.ValidationError
            rule = FX.arm(f"{label}:{target}:{where}", path, fx.echo_isolated(400, "invalid", echoed, where),
                          method=method, count=count)
            try:
                error = expect(f"{label} {target} in {where}", call, kind, context=context, quiet=True)
            finally:
                FX.disarm(rule)
            total += 1
            if error is None or type(error) is not kind:
                mismatches.append((target, where, type(error).__name__ if error else None))
    emit("isolated echo matrix", label=label, context=context, requests=total, type_mismatches=mismatches)
    return total


def label_texts(*labels):
    return [(label, M.text[label]) for label in labels]


@phase
def echo_matrices():
    admin, A, p = S.admin, S.A, S.prefix
    iso = f"{p}-iso"
    own_init = label_texts("init-fixture-key", "init-fixture-metadata", "init-secret", "init-secret-hex",
                           "init-secret-b64std")
    own_issued = label_texts("issued-fixture-key", "issued-fixture-metadata", "issued-secret", "issued-secret-hex",
                             "issued-secret-b64std")
    isolated("own key (init)", "isolated echo: own credential", f"/v3/apps/{iso}", "GET",
             lambda: admin.apps.get(iso), own_init)
    isolated("own key (issued)", "isolated echo: own credential", f"/v3/apps/{iso}", "GET",
             lambda: A.apps.get(iso), own_issued)
    sw = f"{p}-sw"
    for name, value in (("secret-1", S.s1), ("secret-2", S.s2), ("secret-3", S.s3)):
        isolated(f"secret write {name}", "isolated echo: write body", f"/v3/secrets/{sw}", "PUT",
                 lambda v=value: admin.secrets.set(sw, v.value), [(name, value.value)])
    for name, value in (("password-1", S.pw1), ("password-2", S.pw2)):
        isolated(f"registry write {name}", "isolated echo: write body", f"/v3/registries/{S.host}", "PUT",
                 lambda v=value: admin.registries.set(S.host, username="pyv3-user", password=v.value), [(name, value.value)])
    probe = App(f"{p}-echo", image=IMAGE, command=["sleep", "1"], port=None, requires={p: "m3"},
                files={LITERAL: S.lit.value, SECRET_FILE: Secret(S.sa)})
    isolated("deploy literal", "isolated echo: write body", "/v3/deploy", "POST",
             lambda: admin.deploy(probe), [("literal", S.lit.value)])
    # issuance confirmation: the peer echoes one issued value or one of its parts in one field
    cases = [("api", "value"), ("api", "metadata"), ("api", "secret"), ("api", "secret-hex"),
             ("join", "value"), ("join", "payload"), ("join", "bearer"), ("join", "bootstrap"),
             ("join", "bootstrap-head"), ("join", "bootstrap-tail")]
    total = 0
    mismatches = []
    for family, part in cases:
        for where in ("message", "path", "request_id", "code"):
            def action(ctx_, fixture, family=family, part=part, where=where):
                token_id = ctx_.path.split("/")[-1].removesuffix(":confirm")
                answer = fixture.issuances[token_id]
                value = answer.get("value")
                if part == "value":
                    text = value
                elif part == "metadata":
                    text = value.split(".")[1]
                elif part == "secret":
                    text = value.split(".")[2]
                elif part == "secret-hex":
                    text = fx.unb64url(value.split(".")[2]).hex()
                elif part == "payload":
                    text = value.split("_", 1)[1]
                elif part == "bearer":
                    text = json.loads(fx.unb64url(value.split("_", 1)[1]))["bearer"]
                elif part == "bootstrap":
                    text = answer["bootstrap"]
                elif part == "bootstrap-head":
                    text = answer["bootstrap"][:240]
                else:
                    text = answer["bootstrap"][-240:]
                return fx.echo_isolated(400, "invalid", text, where)(ctx_, fixture)
            call = (lambda: admin.tokens.create(scope="read")) if family == "api" else admin.machines.invite
            rule = FX.arm(f"confirm {family} {part} {where}", r"/v3/tokens/[^/]+:confirm", action, method="POST", count=1)
            kind = errors.ContainerAppsError if where == "code" else errors.ValidationError
            try:
                error = expect(f"confirmation {family} {part} in {where}", call, kind,
                               context="isolated echo: issuance confirmation", quiet=True)
            finally:
                FX.disarm(rule)
            total += 1
            if error is None or type(error) is not kind:
                mismatches.append((family, part, where))
            answer = list(FX.issuances.values())[-1]
            register_issuance(answer, f"c{total}")
    emit("isolated echo matrix", label="issuance confirmation", requests=total, type_mismatches=mismatches)
    foreign = label_texts("init-key", "init-metadata", "issued-key", "issued-metadata", "issued-secret", "join-token", "join-payload", "join-bearer",
                          "bootstrap-script", "secret-1", "secret-2", "secret-3", "password-1", "password-2", "literal")
    isolated("foreign credential or value", "isolated echo: value the request did not carry", f"/v3/apps/{iso}", "GET",
             lambda: admin.apps.get(iso), foreign)


@phase
def transport_and_local_errors():
    import ssl
    admin, p = S.admin, S.prefix
    ctx = "transport failures"
    # TLS: certificate not signed by the key's CA, host name mismatch, interrupted handshake, offline endpoint
    with client(S.wrong_ca_key, timeout=3) as wrong:
        expect("TLS failure: certificate from another CA", wrong.status, errors.TransportError, context=ctx)
    with client(timeout=3, endpoint=f"https://localhost:{FX.port}") as named:
        expect("TLS failure: host name does not match the certificate", named.status, errors.TransportError, context=ctx)
    with loopback.interrupted_handshake() as (local, hellos):
        with client(timeout=0.5, endpoint=local) as cut:
            expect("TLS failure: interrupted handshake", cut.status, errors.TransportError, context=ctx)
    import socket
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        with client(timeout=0.5, endpoint=f"https://127.0.0.1:{sock.getsockname()[1]}") as offline:
            expect("offline endpoint", offline.status, errors.TransportError, context=ctx)
    closed = client()
    closed.close()
    expect("closed client", closed.status, errors.TransportError, context=ctx)
    # malformed keys that carry real credential parts
    ctx = "malformed keys"
    _, meta_part, secret = S.init_key.split(".")
    meta = dict(S.meta)
    bad = {
        "four parts": S.fixture_key + ".extra",
        "metadata not base64url with real secret": f"nca_v1.***.{secret}",
        "real metadata with invalid secret": f"nca_v1.{meta_part}.***",
        "invalid CA with real secret": f"nca_v1.{fx.b64url(json.dumps({**meta, 'ca_certificate': 'YQ'}).encode())}.{secret}",
        "version 2 with real secret": f"nca_v1.{fx.b64url(json.dumps({**meta, 'version': 2}).encode())}.{secret}",
        "missing token_id with real secret": f"nca_v1.{fx.b64url(json.dumps({k: v for k, v in meta.items() if k != 'token_id'}).encode())}.{secret}",
        "wrong prefix with real parts": f"nca_v2.{meta_part}.{secret}",
        "non-ASCII after real key": S.init_key + "é",
        "trailing garbage after real key": S.init_key + ".invalid",
        "fixture key with corrupted tail": S.fixture_key[:-3] + "***",
    }
    for name, key in bad.items():
        expect(f"malformed key: {name}", lambda key=key: Cluster(S.endpoint, api_key=key), errors.ValidationError,
               context=ctx)
    with patch.dict(os.environ, {"NCA_ENDPOINT": S.endpoint, "NCA_API_KEY": S.init_key + ".invalid"}, clear=True):
        expect("malformed key from environment", Cluster.from_env, errors.ValidationError, context=ctx)
    # local validation errors that carry sentinel values in the call
    ctx = "local validation"
    expect("validation: secret name", lambda: admin.secrets.set("Bad_Name", S.s3.value), errors.ValidationError, context=ctx)
    expect("validation: empty secret value", lambda: admin.secrets.set(S.sa, ""), errors.ValidationError, context=ctx)
    expect("validation: non-string secret value", lambda: admin.secrets.set(S.sa, 5), errors.ValidationError, context=ctx)
    expect("validation: registry host", lambda: admin.registries.set("bad host", username="u", password=S.pw1.value),
           errors.ValidationError, context=ctx)
    expect("validation: registry user", lambda: admin.registries.set(S.host, username="", password=S.pw2.value),
           errors.ValidationError, context=ctx)
    expect("validation: relative file path", lambda: App(f"{p}-bad", image=IMAGE, files={"relative": S.lit.value}),
           errors.ValidationError, context=ctx)
    expect("validation: secret file name", lambda: App(f"{p}-bad", image=IMAGE, files={SECRET_FILE: Secret("Bad_Name")}),
           errors.ValidationError, context=ctx)
    expect("validation: environment name", lambda: App(f"{p}-bad", image=IMAGE, env={"1 bad": S.pw1.value}),
           errors.ValidationError, context=ctx)
    expect("validation: empty deployment", admin.deploy, errors.ValidationError, context=ctx)
    expect("validation: key scope", lambda: admin.tokens.create(scope="join-as-worker"), errors.ValidationError, context=ctx)
    expect("validation: deploy key without allowlist", lambda: admin.tokens.create(scope="deploy"),
           errors.ValidationError, context=ctx)


@phase
def revoke_and_authentication():
    admin, A = S.admin, S.A
    admin.tokens.revoke(S.issued.id)
    expect("real revoked key", A.status, errors.AuthenticationError, source="cluster", context="real cluster errors")
    expect("real revoked key write", lambda: A.secrets.set(S.sa, S.s3.value), errors.AuthenticationError,
           source="cluster", context="real cluster errors")
    emit("revoked issued key", token=S.issued.id)


@phase
def teardown_normal():
    admin, p = S.admin, S.prefix
    started = time.monotonic()
    admin.apps.remove(S.app.id)
    admin.jobs.remove(S.job.id)
    wait(lambda: not containers("m3", S.app.id, all=True) and not containers("m3", S.job.id), 90,
         what="workload containers removed")
    wait(lambda: not stages("m3"), 60, what="stage directories removed")
    seconds = round(time.monotonic() - started, 2)
    listing = {m: stages(m) for m in MACHINES}
    found = hunt([S.s1.base, S.s2.base, S.s3.base, S.lit.base, S.pw1.base, S.pw2.base])
    emit("normal teardown", seconds=seconds, stage_dirs=listing, sentinel_files=found)
    check("no materialized file after normal teardown", all(not v for v in listing.values())
          and all(not v for v in found.values()), seconds=seconds)
    present = [name for name in S.stage_names if mx("m3", "test", "-e", f"{ROOT}/{name}", check=False).returncode == 0]
    check("every stage directory observed during the run is gone", not present, observed=len(S.stage_names),
          still_present=len(present))


@phase
def crash_reconciliation():
    admin, p = S.admin, S.prefix
    crash = App(f"{p}-crash", image=IMAGE, command=["sh", "-ec", SHELL + "exec sleep 3600"], port=None,
                requires={p: "m3"}, stop_timeout="1s", files={LITERAL: S.lit.value, SECRET_FILE: Secret(S.sa)})
    receipt = admin.deploy(crash)
    receipt.wait_ready(timeout="120s")
    cid = wait(lambda: (containers("m3", crash.id) or [None])[0], 60, what="crash app container")
    stage_set = observe_mounts("m3", cid, {LITERAL: sha(S.lit.value), SECRET_FILE: sha(S.s2.value)}, "crash app")
    before = mx("m3", "systemctl", "show", "nca", "-p", "NRestarts,MainPID,ActiveState").stdout.split()
    mx("m3", "systemctl", "kill", "--signal=SIGKILL", "--kill-whom=main", "nca")
    mx("m3", "systemctl", "stop", "nca", check=False)
    state = mx("m3", "systemctl", "is-active", "nca", check=False).stdout.strip()
    running = containers("m3", crash.id)
    still = stages("m3")
    emit("worker crashed", before=before, daemon_state=state, container_still_running=bool(running), stages=still)
    check("worker daemon is down with the workload still materialized", state != "active" and bool(running) and bool(still))
    admin.apps.remove(crash.id)
    time.sleep(3)
    emit("removed while worker down", container_running=bool(containers("m3", crash.id)), stages=stages("m3"))
    started = time.monotonic()
    mx("m3", "systemctl", "start", "nca")
    wait(lambda: mx("m3", "test", "-S", "/run/nca/nca.sock", check=False).returncode == 0, 60, what="worker socket")
    wait(lambda: not containers("m3", crash.id, all=True), 120, what="container removed after restart")
    wait(lambda: not stages("m3"), 60, what="stages removed after restart")
    seconds = round(time.monotonic() - started, 2)
    found = hunt([S.s1.base, S.s2.base, S.s3.base, S.lit.base, S.pw1.base, S.pw2.base])
    listing = {m: stages(m) for m in MACHINES}
    wait(lambda: admin.machines.get("0000000000000003").state == "active", 60, what="worker active")
    emit("reconciliation after crash", seconds=seconds, stage_dirs=listing, sentinel_files=found,
         observed_stage_dirs=len(stage_set))
    check("no materialized file after worker crash and restart reconciliation",
          all(not v for v in listing.values()) and all(not v for v in found.values()), seconds=seconds)


@phase
def cleanup_and_scan():
    admin, p = S.admin, S.prefix
    C.context = "NCA diagnostics"
    for machine in MACHINES:
        journal = mx(machine, "journalctl", "-u", "nca", "--no-pager", "-o", "cat", timeout=120).stdout
        C.add(f"journal {machine}", "nca journal", journal)
        emit("journal", machine=machine, lines=len(journal.splitlines()))
    C.add("fixture log", "fixture log", (WORK / "fixture.log").read_text())
    C.context = "success"
    for event in list(EVENTS):
        snap("event", event)
    emit("events", count=len(EVENTS), types=Counter(e.type for e in EVENTS), watch_errors=[type(e).__name__ for e in WATCH_ERRORS])
    try:
        S.watch.close()
    except Exception:
        pass
    for name in (S.sa, S.sb, f"{p}-sw"):
        try:
            admin.secrets.remove(name)
        except errors.ContainerAppsError:
            pass
    try:
        admin.registries.remove(S.host)
    except errors.ContainerAppsError:
        pass
    for item in admin.tokens.list():
        if item.id not in S.token_ids and item.scope.startswith("join"):
            admin.tokens.revoke(item.id)
    admin.tokens.revoke(S.join.id)
    admin.machines.label("0000000000000003", {p: None})
    leftovers = [a.id for a in admin.apps.list() if a.id.startswith(p)] + [j.id for j in admin.jobs.list() if j.id.startswith(p)]
    check("no app or job of this run is left", not leftovers, leftovers=leftovers)


def negative_controls():
    controls = {}
    real = next(i for i in C.items if i.label == "real not found" and i.kind == "chained traceback")
    injected_header = real.text + "\nInjected control: Authorization: Bearer " + S.fixture_key + "\n"
    controls["header sentinel in a captured chained error"] = M.scan(injected_header)
    component_only = real.text + "\nInjected control: " + S.init_key.split(".")[2] + "\n"
    controls["secret component in a captured chained error"] = M.scan(component_only)
    preview = next(i for i in C.items if i.label == "preview" and i.kind == "public")
    data = json.loads(preview.text)
    data[0]["diff"]["pod_spec"]["after"]["files"] = {SECRET_FILE: S.s2.value}
    controls["secret-file sentinel in a preview diff"] = M.scan(json.dumps(data))
    controls["secret-file sentinel in a preview diff (ASCII-escaped JSON)"] = M.scan(json.dumps(data, ensure_ascii=True))
    controls["unmodified preview"] = M.scan(preview.text)
    controls["unmodified chained error"] = M.scan(real.text)
    emit("negative controls", **{name: found for name, found in controls.items()})
    check("scanner flags the header sentinel in a chained error", {"init-fixture-key", "init-fixture-metadata", "init-secret"}
          <= set(controls["header sentinel in a captured chained error"]))
    check("scanner flags a secret component in a chained error",
          "init-secret" in controls["secret component in a captured chained error"])
    check("scanner flags the secret-file sentinel in a preview diff (both encodings)",
          "secret-2" in controls["secret-file sentinel in a preview diff"]
          and "secret-2" in controls["secret-file sentinel in a preview diff (ASCII-escaped JSON)"])
    check("scanner stays silent on the unmodified captures",
          not controls["unmodified preview"] and not controls["unmodified chained error"])


def final_scan(output_prefix):
    C.context = "success"
    C.add("debug logs", "log", LOGS.getvalue())
    messages = [f"{w.category.__name__}: {w.message}" for w in CAUGHT]
    C.add("warnings", "warning", "\n".join(messages))
    emit("logging", debug_log_lines=len(LOGS.getvalue().splitlines()), warnings=len(messages),
         logger_names=sorted({line.split()[0] for line in LOGS.getvalue().splitlines() if line}))
    negative_controls()
    hits, counts = C.scan_all()
    derived = lambda label: label.endswith(("-secret-hex", "-secret-b64std"))
    derived_only = [h for h in hits if all(derived(m) for m in h["markers"])]
    hits = [h for h in hits if not all(derived(m) for m in h["markers"])]
    kinds = Counter(item.kind for item in C.items)
    wire_hits, wire_total = FX.scan_wire()
    foreign = [h for h in hits if h["context"] == "isolated echo: value the request did not carry"]
    others = [h for h in hits if h["context"] != "isolated echo: value the request did not carry"]
    emit("derived-encoding hits", total=len(derived_only), by_kind=Counter(h["kind"] for h in derived_only),
         by_marker=Counter(m for h in derived_only for m in h["markers"]),
         by_context=Counter(h["context"] for h in derived_only))
    emit("scan summary", captures=len(C.items), by_kind=kinds, by_context=counts, markers=len(M.forms),
         marker_groups=sorted(set(M.group.values())), hits_outside_foreign_context=len(others),
         hits_foreign_context=len(foreign), wire_responses_scanned=wire_total, wire_hits=wire_hits)
    for hit in others:
        emit("HIT", **hit)
    by_marker = Counter()
    for hit in foreign:
        for label in hit["markers"]:
            by_marker[(hit["kind"], label)] += 1
    emit("foreign-context hits", total=len(foreign), by_kind=Counter(h["kind"] for h in foreign),
         groups=Counter(g for h in foreign for g in h["groups"]))
    check("zero hits outside the explicit issuance fields (all contexts except foreign values)", not others,
          hit_count=len(others))
    check("zero hits for hex and standard-base64 re-encodings of a key secret", not derived_only,
          hit_count=len(derived_only))
    check("zero hits in the daemon responses seen by the fixture", not wire_hits, responses=wire_total)
    check("the foreign-value context has zero hits", not foreign, hit_count=len(foreign))
    Path(f"{output_prefix}.captures.json.gz").write_bytes(gzip.compress(json.dumps(
        [item.__dict__ for item in C.items]).encode()))
    classes = {name: dict(count) for name, count in SEEN.items()}
    emit("exception classes reached", classes=classes, missing=sorted(set(errors.__all__) - set(classes)))
    check("all twelve exported exception types were reached", set(errors.__all__) <= set(classes))
    # the emitted lines themselves must not carry any sentinel
    text = "\n".join(OUT)
    check("emitted trace carries no marker", not M.scan(text) and not M.scan(json.dumps(text)[1:-1]))
    fixture_errors = FX.errors
    check("fixture handler raised no exception", not fixture_errors, errors=len(fixture_errors))
    failed = [name for name, ok in CHECKS if not ok]
    emit("summary", checks=len(CHECKS), passed=len(CHECKS) - len(failed), failed=failed, requests=len(FX.log),
         requests_faulted=sum(1 for e in FX.log if e["fault"]), requests_forwarded=sum(1 for e in FX.log if not e["fault"]))
    return not failed


LOGS = StringIO()
CAUGHT = []


def main():
    wheel, output_prefix = sys.argv[1], sys.argv[2]
    handler = logging.StreamHandler(LOGS)
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.DEBUG)
    global CAUGHT
    recorder = warnings.catch_warnings(record=True)
    CAUGHT = recorder.__enter__()
    warnings.simplefilter("always")
    setup(wheel)
    with TemporaryDirectory(prefix="pyv003-") as directory:
        start_fixture(Path(directory))
        try:
            baseline()
            issuance()
            registries_and_secrets()
            deploy_flow()
            rollout()
            real_errors()
            echo_bundles()
            echo_matrices()
            transport_and_local_errors()
            revoke_and_authentication()
            teardown_normal()
            crash_reconciliation()
            cleanup_and_scan()
        finally:
            ok = final_scan(output_prefix)
            for item in (getattr(S, "admin", None), getattr(S, "A", None)):
                if item is not None:
                    item.close()
            FX.stop()
    recorder.__exit__(None, None, None)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
