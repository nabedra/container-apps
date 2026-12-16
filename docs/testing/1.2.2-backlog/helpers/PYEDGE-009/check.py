#!/usr/bin/env python3
"""PYEDGE-009: missing names raise NotFoundError (Python SDK 1.2.2, admin API v3), on a live cluster.

    python3 check.py [--out DIR]

Run on the WSL host against the live cluster named by LIVE_PREFIX and LIVE_SUBNET_PREFIX (as ``~/nca123/bin/live``): three
``Cluster`` objects with the admin key, on m1, m2 and m4. $NCA_SDK_SRC selects the SDK under test (the negative control
points it at a mutated copy). Expectations: expectations.md, written before the first run. The API key stays in memory:
nothing here prints or writes a key, a token value or a private key.
"""

from __future__ import annotations

import argparse
import dataclasses
import inspect
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src"))

import live  # noqa: E402  (helpers/shared/live.py)
import nabedra_container_apps as nca  # noqa: E402
import nabedra_container_apps._transport as _T  # noqa: E402
from nabedra_container_apps import (  # noqa: E402
    App, Job, MachineScale, Price, PriceSheet, Secret, Volume, Webhook,
)

FAILS: list[str] = []
ROWS: list[dict] = []
WIRE: list[tuple] = []
TAG = os.urandom(3).hex()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}
HTTPD = ["httpd", "-f", "-p", "8080", "-h", "/tmp"]
EXPECTED_GETS = {"apps", "machines", "secrets", "certificates", "volumes", "jobs", "jobs.runs", "webhooks", "prices",
                 "machine_scale"}
LOGS_BOUND_MS = 5000


def say(text: str) -> None:
    print(text, flush=True)


def expect(cond: bool, what: str) -> bool:
    if cond:
        say(f"ok   {what}")
    else:
        FAILS.append(what)
        say(f"FAIL {what}")
    return bool(cond)


def desc(value) -> str:
    text = repr(value)
    return f"{type(value).__name__} {text[:90]}"


def install_hook() -> None:
    """Record what the SDK is handed for every error answer: (status, decoded body, X-Request-Id header)."""
    original = _T.error_from_wire

    def hooked(status, body, *, request_id=None):
        WIRE.append((status, body, request_id))
        return original(status, body, request_id=request_id)

    _T.error_from_wire = hooked


def call(fn):
    WIRE.clear()
    start = time.monotonic()
    value = exc = None
    try:
        value = fn()
    except Exception as error:  # noqa: BLE001 - the class is what is observed
        exc = error
    ms = (time.monotonic() - start) * 1000
    return value, exc, ms, list(WIRE)


def until(fn, seconds: float, every: float = 1.0):
    end = time.monotonic() + seconds
    while True:
        try:
            got = fn()
            if got:
                return got
        except Exception:  # noqa: BLE001
            pass
        if time.monotonic() >= end:
            return None
        time.sleep(every)


def notfound_conditions(value, exc, wire) -> list[str]:
    """N1 to N6 of expectations.md."""
    if exc is None:
        return [f"N6 returned {desc(value)} instead of raising"]
    if type(exc) is not nca.NotFoundError:
        return [f"N1 raised {type(exc).__name__}: {str(exc)[:120]}"]
    bad = []
    if exc.status != 404 or exc.code != "not_found":
        bad.append(f"N2 status {exc.status} code {exc.code}")
    if len(wire) != 1:
        bad.append(f"N5 the server answered {len(wire)} times")
        return bad
    _, body, header = wire[0]
    envelope = body.get("error") if isinstance(body, dict) else None
    envelope = envelope if isinstance(envelope, dict) else {}
    message = envelope.get("message")
    if not exc.message or exc.message != message or exc.message.startswith("HTTP "):
        bad.append(f"N3 message {exc.message!r} vs wire {message!r}")
    wanted = envelope.get("request_id") or header
    if not isinstance(exc.request_id, str) or not exc.request_id or exc.request_id != wanted:
        bad.append(f"N4 request_id {exc.request_id!r} vs wire {wanted!r}")
    return bad


def record(section, coll, case, ctl, what, value, exc, ms, wire, verdict, reasons) -> dict:
    row = {
        "n": len(ROWS) + 1, "section": section, "collection": coll, "case": case, "controller": ctl, "call": what,
        "outcome": ("returned " + type(value).__name__) if exc is None else type(exc).__name__,
        "status": getattr(exc, "status", ""), "code": getattr(exc, "code", ""),
        "request_id": getattr(exc, "request_id", "") or "", "ms": f"{ms:.0f}",
        "message": (getattr(exc, "message", "") or "").replace("\t", " ").replace("\n", " ")[:160],
        "verdict": verdict, "reasons": "; ".join(reasons),
    }
    ROWS.append(row)
    return row


def nf(section, coll, case, ctl, what, fn, *, extra=False, bound_ms=None) -> dict:
    """One call that must raise NotFoundError with N1 to N6."""
    value, exc, ms, wire = call(fn)
    if value is not None and hasattr(value, "close"):
        value.close()
    reasons = notfound_conditions(value, exc, wire)
    if bound_ms is not None and ms > bound_ms:
        reasons.append(f"took {ms:.0f} ms, bound {bound_ms} ms")
    row = record(section, coll, case, ctl, what, value, exc, ms, wire, "ok" if not reasons else "FAIL", reasons)
    expect(not reasons, f"{'[extra] ' if extra else ''}{section} {coll} {case} {ctl} {what}: "
                        f"{row['outcome']} {row['status']} {row['request_id']} {ms:.0f} ms"
                        + ("" if not reasons else f" -- {'; '.join(reasons)}"))
    return row


# ------------------------------------------------------------------------------------------------ snapshots (X6)
def norm(item):
    if isinstance(item, nca.Machine):
        return (item.id, item.address, item.role, item.ingress, item.zone, dict(item.labels), item.state)
    if hasattr(item, "to_dict"):
        return (item.to_dict(), getattr(item, "version", None))
    if dataclasses.is_dataclass(item):
        return dataclasses.asdict(item)
    return item


def snapshot(c) -> dict:
    snap = {
        "apps": [norm(x) for x in c.apps.list()], "jobs": [norm(x) for x in c.jobs.list()],
        "runs": [norm(x) for x in c.jobs.runs.list()], "secrets": [norm(x) for x in c.secrets.list()],
        "webhooks": [norm(x) for x in c.webhooks.list()], "certificates": [norm(x) for x in c.certificates.list()],
        "volumes": [norm(x) for x in c.volumes.list()], "machines": [norm(x) for x in c.machines.list()],
        "tokens": [norm(x) for x in c.tokens.list()],
    }
    for name, get in (("prices", c.prices.get), ("machine_scale", c.machine_scale.get)):
        try:
            snap[name] = norm(get())
        except nca.NotFoundError:
            snap[name] = "absent"
    return snap


def snap_diff(a: dict, b: dict) -> list[str]:
    return [k for k in a if a[k] != b[k]]


def revision(c) -> int:
    return c.status().revision


# ------------------------------------------------------------------------------------------------ fixtures
def openssl(*args, cwd) -> None:
    done = subprocess.run(["openssl", *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"openssl {args[0]} failed: {done.stderr[-200:]}")


def make_cert(directory: Path, domain: str) -> list[Path]:
    (directory / "ext").write_text(f"subjectAltName=DNS:{domain}\n")
    openssl("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "ca.key",
            "-out", "ca.pem", "-subj", "/CN=pyedge9-ca", "-days", "30", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign", cwd=directory)
    openssl("req", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-keyout", "leaf.key",
            "-out", "leaf.csr", "-subj", f"/CN={domain}", cwd=directory)
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", "leaf.pem",
            "-days", "30", "-extfile", "ext", cwd=directory)
    return [directory / "leaf.pem", directory / "ca.pem", directory / "leaf.key"]


def ready(c, *resources, seconds="3m") -> None:
    state = c.deploy(*resources).wait_ready(timeout=seconds).state
    if state != "ready":
        raise RuntimeError(f"deployment {state}")


def web(app_id: str, **kw) -> App:
    return App(app_id, image=IMAGE, port=8080, command=HTTPD, **SMALL, **kw)


# ------------------------------------------------------------------------------------------------ the check
def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYEDGE-009"))
    parser.add_argument("--part", choices=("all", "wf"), default="all")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="nca-bl-pyedge009."))
    say(f"sdk {nca.__file__} version {nca.__version__}; python {sys.version.split()[0]}; image {IMAGE}; tag {TAG}")
    say(f"load {os.getloadavg()}")
    install_hook()
    key = live.api_key()
    A = nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=key)
    B = nca.Cluster(f"https://{live.ip_of('m2')}:{live.ADMIN_PORT}", api_key=key)
    C = nca.Cluster(f"https://{live.ip_of('m4')}:{live.ADMIN_PORT}", api_key=key)
    try:
        (well_formed if args.part == "wf" else run)(A, B, C, work)
    finally:
        for cluster in (A, B, C):
            cluster.close()
        shutil.rmtree(work, ignore_errors=True)
        header = ["n", "section", "collection", "case", "controller", "call", "outcome", "status", "code", "request_id", "ms",
                  "message", "verdict", "reasons"]
        with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
            handle.write("\t".join(header) + "\n")
            for row in ROWS:
                handle.write("\t".join(str(row[k]) for k in header) + "\n")
    say(f"load {os.getloadavg()}")
    say(f"rows {len(ROWS)}; failures {len(FAILS)}")
    for item in FAILS:
        say(f"  FAILED: {item}")
    say("PASS: 0 failures" if not FAILS else f"FAIL: {len(FAILS)} failures")
    return 1 if FAILS else 0


def well_formed(A, B, C, work: Path) -> None:
    """Part ``wf`` (X8 of expectations.md): the names that never existed, in the shapes the cluster issues."""
    ctl = {"A": "m1", "B": "m2", "C": "m4"}
    clients = {"A": A, "B": B, "C": C}
    machine, volume, run_id, token = "00000000000000ff", "v-00000000000000ff", "r-00000000000000ff", "0123456789ab"
    say("== wf: never existed, well-formed unknown IDs (read on A, B and C) ==")
    for coll, get, ident in (("machines", lambda c, i: c.machines.get(i), machine),
                             ("volumes", lambda c, i: c.volumes.get(i), volume),
                             ("jobs.runs", lambda c, i: c.jobs.runs.get(i), run_id)):
        for who in "ABC":
            nf("wf", coll, "never existed (well-formed)", ctl[who], f"get({ident})", lambda g=get, c=clients[who], i=ident: g(c, i))

    def removal(label, fn):
        rev_a, snap_a = revision(A), snapshot(A)
        value, exc, ms, wire = call(fn)
        rev_b, snap_b = revision(A), snapshot(A)
        record("wf", label.split(".")[0], "missing name (well-formed)", "m1", label, value, exc, ms, wire,
               "ok" if exc is None else "FAIL", [] if exc is None else [f"{type(exc).__name__}: {exc}"])
        expect(exc is None, f"wf {label}: no error ({'none' if exc is None else type(exc).__name__ + ' ' + str(exc)[:100]})")
        expect(value is None, f"wf {label}: returns None (returned {desc(value)})")
        expect(rev_a == rev_b, f"wf {label}: revision {rev_a} == {rev_b}")
        expect(snap_diff(snap_a, snap_b) == [], f"wf {label}: every list equal (differing {snap_diff(snap_a, snap_b)})")

    say("== wf: removals of a well-formed unknown name ==")
    removal("machines.remove", lambda: A.machines.remove(machine))
    removal("machines.remove(force=True)", lambda: A.machines.remove(machine, force=True))
    removal("tokens.revoke", lambda: A.tokens.revoke(token))
    nf("wf", "volumes", "missing name (well-formed)", "m1", "volumes.remove", lambda: A.volumes.remove(volume), extra=True)
    nf("wf", "jobs.runs", "missing name (well-formed)", "m1", "jobs.runs.cancel", lambda: A.jobs.runs.cancel(run_id), extra=True)


def run(A, B, C, work: Path) -> None:
    ctl = {"A": "m1", "B": "m2", "C": "m4"}
    clients = {"A": A, "B": B, "C": C}

    # ---- X1 inventory -------------------------------------------------------------------------------------------
    say("== X1 inventory ==")
    gets = set()
    for name in dir(A):
        if name.startswith("_"):
            continue
        obj = getattr(A, name)
        if callable(getattr(obj, "get", None)):
            gets.add(name)
        runs = getattr(obj, "runs", None)
        if runs is not None and callable(getattr(runs, "get", None)):
            gets.add(f"{name}.runs")
    expect(gets == EXPECTED_GETS, f"X1 collections with get: {sorted(gets)} == the expected 10")
    expect(not any(hasattr(A, n) for n in ("registries", "connections", "crons")), "X1 no registries, connections, crons")
    app_methods = {n for n, m in inspect.getmembers(A.apps, inspect.ismethod)
                   if not n.startswith("_") and next(iter(inspect.signature(m).parameters), None) == "app_id"}
    table = {"get", "status", "pods", "history", "logs", "stop", "start", "restart", "rollback", "metrics", "metrics_push",
             "sources", "set_max_runtime", "remove"}
    expect(app_methods == table, f"X1 app calls taking an app_id: {sorted(app_methods)} == the table of X3 and remove")

    st = A.status()
    expect(len(st.voter_ids) == 3 and st.machine_count == 4 and st.quorum_available,
           f"setup: 3 controllers, 4 machines, quorum (voters {len(st.voter_ids)}, machines {st.machine_count})")
    machines = {m.id: m for m in A.machines.list()}
    worker = next(m for m in machines.values() if m.role == "worker")
    controller = next(m for m in machines.values() if m.role == "controller")

    # ---- fixtures: one resource of every kind --------------------------------------------------------------------
    say("== fixtures ==")
    hexapp = "ab12cd34ef56"
    A.secrets.set("ek-sec", "value-one")
    A.secrets.set("ek-hooksec", "value-two")
    ready(A, web("ek-app", volumes={"/data": Volume("data", type="local", size="1Gi", retain=True)}), web(hexapp))
    A.deploy(Job("ek-job", image=IMAGE, command=["echo", "hi"], **SMALL))
    A.deploy(Webhook("ek-hook", url="https://hook.example.test/x", events=["app.degraded"], secret=Secret("ek-hooksec")))
    run1 = A.jobs.run("ek-job")
    run_id = A.jobs.runs.wait(run1.id, timeout="3m").id
    certdir = work / "cert"
    certdir.mkdir()
    files = make_cert(certdir, f"pyedge9-{TAG}.example.test")
    cert_id = A.certificates.add(*files).id
    vol = until(lambda: A.volumes.list(app_id="ek-app"), 90)
    expect(bool(vol), "setup: the volume of ek-app is listed")
    vol_id = vol[0].id
    say(f"fixture ids: app ek-app, app {hexapp}, job ek-job, webhook ek-hook, secret ek-sec, machines {len(machines)}, "
        f"volume {vol_id}, certificate {cert_id}, run {run_id}")
    others = {  # kind -> identifiers that exist as that kind
        "app": ["ek-app", hexapp], "job": ["ek-job"], "webhook": ["ek-hook"], "secret": ["ek-sec", "ek-hooksec"],
        "machine": [controller.id, worker.id], "volume": [vol_id], "certificate": [cert_id], "run": [run_id],
    }

    colls = {  # collection -> (kind, get)
        "apps": ("app", lambda c, i: c.apps.get(i)), "jobs": ("job", lambda c, i: c.jobs.get(i)),
        "secrets": ("secret", lambda c, i: c.secrets.get(i)), "webhooks": ("webhook", lambda c, i: c.webhooks.get(i)),
        "machines": ("machine", lambda c, i: c.machines.get(i)), "volumes": ("volume", lambda c, i: c.volumes.get(i)),
        "certificates": ("certificate", lambda c, i: c.certificates.get(i)),
        "jobs.runs": ("run", lambda c, i: c.jobs.runs.get(i)),
    }
    singles = {"prices": lambda c: c.prices.get(), "machine_scale": lambda c: c.machine_scale.get()}

    # ---- X2 never existed -----------------------------------------------------------------------------------------
    say("== X2 never existed (read on A, B and C) ==")
    for coll, (kind, get) in colls.items():
        name = os.urandom(6).hex() if coll == "certificates" else f"never-{TAG}-{coll.replace('.', '-')}"
        for who in "ABC":
            nf("X2", coll, "never existed", ctl[who], f"get({name})", lambda g=get, c=clients[who], n=name: g(c, n))
    for coll, get in singles.items():
        for who in "ABC":
            nf("X2", coll, "never existed", ctl[who], "get()", lambda g=get, c=clients[who]: g(c))

    # ---- X2 exists as another kind --------------------------------------------------------------------------------
    say("== X2 exists as another kind (read on A) ==")
    for coll, (kind, get) in colls.items():
        reached = 0
        for other_kind, idents in others.items():
            if other_kind == kind:
                continue
            for ident in idents:
                value, exc, ms, wire = call(lambda g=get, i=ident: g(A, i))
                if isinstance(exc, nca.ValidationError) and exc.request_id is None and exc.status is None:
                    record("X2", coll, f"other kind ({other_kind})", "m1", f"get({ident})", value, exc, ms, wire, "local",
                           ["refused locally: nothing was sent"])
                    say(f"info {coll} get({other_kind} id {ident}): refused locally ({exc.message[:60]})")
                    continue
                reached += 1
                reasons = notfound_conditions(value, exc, wire)
                row = record("X2", coll, f"other kind ({other_kind})", "m1", f"get({ident})", value, exc, ms, wire,
                             "ok" if not reasons else "FAIL", reasons)
                expect(not reasons, f"X2 {coll} other kind {other_kind} {ident}: {row['outcome']} {row['request_id']}"
                                    + ("" if not reasons else f" -- {'; '.join(reasons)}"))
        expect(reached >= 1, f"X2 {coll}: {reached} identifiers of other kinds reached the server")

    say("== X2 singletons, extra: the other singleton exists ==")
    A.deploy(MachineScale(min=0, max=4))
    expect(A.machine_scale.get().max == 4, "extra: a machine scale is deployed")
    nf("X2", "prices", "extra: machine scale exists", "m1", "get()", lambda: A.prices.get(), extra=True)
    A.machine_scale.remove()
    A.deploy(PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")]))
    expect(A.prices.get().currency == "USD", "extra: a price sheet is deployed")
    nf("X2", "machine_scale", "extra: price sheet exists", "m1", "get()", lambda: A.machine_scale.get(), extra=True)
    A.prices.remove()

    # ---- X3 calls that name a missing app ------------------------------------------------------------------------
    say("== X3 calls that name a missing app ==")
    ghost = f"ghost-{TAG}"
    time.sleep(5)
    rev0 = revision(A)
    snap0 = snapshot(A)
    calls = [
        ("get", lambda: A.apps.get(ghost), None), ("status", lambda: A.apps.status(ghost), None),
        ("pods", lambda: A.apps.pods(ghost), None), ("history()", lambda: A.apps.history(ghost), None),
        ("history(limit=1)", lambda: A.apps.history(ghost, limit=1), None),
        ("logs()", lambda: A.apps.logs(ghost), LOGS_BOUND_MS),
        ("logs(follow=True)", lambda: A.apps.logs(ghost, follow=True), LOGS_BOUND_MS),
        ("logs(pod_id, tail=5, stderr)", lambda: A.apps.logs(ghost, pod_id="never", tail=5, stream="stderr"), LOGS_BOUND_MS),
        ("stop", lambda: A.apps.stop(ghost), None), ("start", lambda: A.apps.start(ghost), None),
        ("restart", lambda: A.apps.restart(ghost), None), ("rollback(1)", lambda: A.apps.rollback(ghost, 1), None),
        ("rollback(0, if_version=1)", lambda: A.apps.rollback(ghost, 0, if_version=1), None),
        ("metrics", lambda: A.apps.metrics(ghost), None),
        ("metrics_push", lambda: A.apps.metrics_push(ghost, "q", 1.0), None),
        ("metrics_push(pod_id)", lambda: A.apps.metrics_push(ghost, "q", 1.0, pod_id="never"), None),
        ("sources", lambda: A.apps.sources(ghost), None),
        ("set_max_runtime('1h')", lambda: A.apps.set_max_runtime(ghost, "1h"), None),
        ("set_max_runtime(None)", lambda: A.apps.set_max_runtime(ghost, None), None),
    ]
    for what, fn, bound in calls:
        row = nf("X3", "apps", "missing app", "m1", what, fn, bound_ms=bound)
        if what.startswith("logs"):
            expect(row["outcome"] == "NotFoundError",
                   f"X3 {what}: raised by the call itself, before any iterator exists ({row['outcome']} after {row['ms']} ms)")
        r = revision(A)
        expect(r == rev0, f"X3 {what}: revision {r} == {rev0}")
    snap1 = snapshot(A)
    expect(snap_diff(snap0, snap1) == [], f"X3 every list equal before and after the {len(calls)} calls "
                                          f"(differing: {snap_diff(snap0, snap1)})")

    # ---- X4 removals of a missing name ----------------------------------------------------------------------------
    say("== X4 removals of a name that does not exist ==")
    never = f"never-{TAG}"

    def removal(label, fn, *, via=A):
        rev_a, snap_a = revision(via), snapshot(via)
        value, exc, ms, wire = call(fn)
        rev_b, snap_b = revision(via), snapshot(via)
        record("X4", label.split(".")[0], "missing name", "m1", label, value, exc, ms, wire,
               "ok" if exc is None else "FAIL", [] if exc is None else [f"{type(exc).__name__}: {exc}"])
        expect(exc is None, f"X4 {label}: no error ({'none' if exc is None else type(exc).__name__ + ' ' + str(exc)[:100]})")
        expect(value is None, f"X4 {label}: returns None (returned {desc(value)})")
        expect(rev_a == rev_b, f"X4 {label}: revision {rev_a} == {rev_b}")
        expect(snap_diff(snap_a, snap_b) == [], f"X4 {label}: every list equal (differing {snap_diff(snap_a, snap_b)})")

    removal("apps.remove", lambda: A.apps.remove(never))
    removal("apps.remove(disconnect=True)", lambda: A.apps.remove(never, disconnect=True))
    removal("jobs.remove", lambda: A.jobs.remove(never))
    removal("webhooks.remove", lambda: A.webhooks.remove(never))
    removal("secrets.remove", lambda: A.secrets.remove(never))
    removal("prices.remove", lambda: A.prices.remove())
    removal("machine_scale.remove", lambda: A.machine_scale.remove())
    removal("certificates.remove", lambda: A.certificates.remove(os.urandom(6).hex()))
    removal("certificates.remove(force=True)", lambda: A.certificates.remove(os.urandom(6).hex(), force=True))
    removal("machines.remove", lambda: A.machines.remove(never))
    removal("machines.remove(force=True)", lambda: A.machines.remove(never, force=True))
    removal("tokens.revoke", lambda: A.tokens.revoke(never))
    say("== X4 not made idempotent by any text: NotFoundError expected ==")
    nf("X4", "volumes", "missing name", "m1", "volumes.remove", lambda: A.volumes.remove(f"never-{TAG}-vol"), extra=True)
    nf("X4", "jobs.runs", "missing name", "m1", "jobs.runs.cancel", lambda: A.jobs.runs.cancel(f"never-{TAG}-run"), extra=True)

    say("== X3 follow-up: the missing app's calls left nothing behind ==")
    ready(A, web(ghost))
    status = A.apps.status(ghost)
    expect(status.stopped is False, f"X3 follow-up: the app deployed later is not stopped ({status.state})")
    expect(len(A.apps.history(ghost)) == 1, f"X3 follow-up: history of the new app has {len(A.apps.history(ghost))} revision")
    expect(not A.apps.metrics(ghost).custom, f"X3 follow-up: no custom metric sample {dict(A.apps.metrics(ghost).custom)}")
    A.apps.remove(ghost)

    # ---- extra: other calls that name a missing resource ----------------------------------------------------------
    say("== extra: other calls that name a missing resource ==")
    nj, nm, nw, nr = f"never-{TAG}-j", f"never-{TAG}-m", f"never-{TAG}-w", f"never-{TAG}-r"
    for what, fn in (
        ("jobs.run", lambda: A.jobs.run(nj)), ("jobs.pause", lambda: A.jobs.pause(nj)), ("jobs.resume", lambda: A.jobs.resume(nj)),
        ("jobs.runs.logs", lambda: A.jobs.runs.logs(nr)), ("jobs.runs.wait", lambda: A.jobs.runs.wait(nr, timeout="10s")),
        ("webhooks.test", lambda: A.webhooks.test(nw)), ("webhooks.deliveries", lambda: A.webhooks.deliveries(nw)),
        ("machines.pods", lambda: A.machines.pods(nm)), ("machines.metrics", lambda: A.machines.metrics(nm)),
        ("machines.drain_status", lambda: A.machines.drain_status(nm)), ("machines.label", lambda: A.machines.label(nm, {"a": "b"})),
        ("machines.drain", lambda: A.machines.drain(nm, timeout="10s")),
    ):
        nf("extra", what.split(".")[0], "missing name", "m1", what, fn, extra=True)

    # ---- X2 deleted by a second Cluster just before ---------------------------------------------------------------
    say("== X2 deleted through B (m2), read at once on A (m1), C (m4) and B ==")

    def deleted(coll, make, get, delete, *, again=None):
        make()
        _, exc, _, _ = call(get(A))
        expect(exc is None, f"X2 {coll} deleted: the resource exists before the deletion ({'yes' if exc is None else type(exc).__name__})")
        value, exc, ms, wire = call(lambda: delete())
        expect(exc is None, f"X2 {coll} deleted: B removed it ({'ok' if exc is None else type(exc).__name__ + ' ' + str(exc)[:100]})")
        t0 = time.monotonic()
        for who in "ACB":
            nf("X2", coll, "deleted by B", ctl[who], f"get after {(time.monotonic() - t0) * 1000:.0f} ms", get(clients[who]))
        if again is not None:
            removal(f"{coll} remove again (deleted name)", again)

    deleted("apps", lambda: ready(A, web("del-app")), lambda c: (lambda: c.apps.get("del-app")),
            lambda: B.apps.remove("del-app"), again=lambda: A.apps.remove("del-app"))
    deleted("jobs", lambda: A.deploy(Job("del-job", image=IMAGE, command=["true"], **SMALL)), lambda c: (lambda: c.jobs.get("del-job")),
            lambda: B.jobs.remove("del-job"), again=lambda: A.jobs.remove("del-job"))
    deleted("secrets", lambda: A.secrets.set("del-sec", "v"), lambda c: (lambda: c.secrets.get("del-sec")),
            lambda: B.secrets.remove("del-sec"), again=lambda: A.secrets.remove("del-sec"))
    deleted("webhooks", lambda: A.deploy(Webhook("del-hook", url="https://hook.example.test/y", events=["app.degraded"],
                                                 secret=Secret("ek-hooksec"))),
            lambda c: (lambda: c.webhooks.get("del-hook")), lambda: B.webhooks.remove("del-hook"),
            again=lambda: A.webhooks.remove("del-hook"))
    cdir2 = work / "cert2"
    cdir2.mkdir()
    files2 = make_cert(cdir2, f"pyedge9-del-{TAG}.example.test")
    box = {}

    def add_cert():
        box["id"] = A.certificates.add(*files2).id

    deleted("certificates", add_cert, lambda c: (lambda: c.certificates.get(box["id"])),
            lambda: B.certificates.remove(box["id"]), again=lambda: A.certificates.remove(box["id"]))
    deleted("prices", lambda: A.deploy(PriceSheet(rules=[Price(cpu_core_hour="0.04", memory_gib_hour="0.005")])),
            lambda c: (lambda: c.prices.get()), lambda: B.prices.remove(), again=lambda: A.prices.remove())
    deleted("machine_scale", lambda: A.deploy(MachineScale(min=0, max=4)), lambda c: (lambda: c.machine_scale.get()),
            lambda: B.machine_scale.remove(), again=lambda: A.machine_scale.remove())

    say("== X2 jobs.runs: no deleted case; the run stays after its job is removed ==")
    A.deploy(Job("del-runjob", image=IMAGE, command=["echo", "x"], **SMALL))
    rr = A.jobs.runs.wait(A.jobs.run("del-runjob").id, timeout="3m")
    B.jobs.remove("del-runjob")
    for who in "AC":
        got, exc, ms, wire = call(lambda c=clients[who]: c.jobs.runs.get(rr.id))
        record("X2", "jobs.runs", "extra: job removed, run read", ctl[who], "get", got, exc, ms, wire,
               "ok" if exc is None and got.id == rr.id else "FAIL", [])
        expect(exc is None and got.id == rr.id, f"extra: run {rr.id} still readable on {ctl[who]} after its job was removed "
                                                f"({'yes' if exc is None else type(exc).__name__})")
    record("X2", "jobs.runs", "deleted by B", "-", "-", None, None, 0, [], "cannot exist", ["a run is never deleted by itself"])
    record("X2", "prices", "exists as another kind", "-", "-", None, None, 0, [], "cannot exist", ["one sheet, no name"])
    record("X2", "machine_scale", "exists as another kind", "-", "-", None, None, 0, [], "cannot exist", ["one scale, no name"])

    say("== X2 volumes: deleted by disposal through B ==")
    ready(A, web("del-vol", volumes={"/data": Volume("data", type="local", size="1Gi", retain=True)}))
    B.apps.remove("del-vol")
    retained = until(lambda: [v for v in A.volumes.list(app_id="del-vol") if v.state == "retained"], 120)
    expect(bool(retained), "X2 volumes deleted: the volume of the removed app is retained")
    if retained:
        volume = retained[0].id
        refused = [0]

        def dispose():
            try:
                B.volumes.remove(volume)
            except nca.ConflictError:
                refused[0] += 1
                return False
            return True

        expect(bool(until(dispose, 180, every=3)), f"X2 volumes deleted: B disposed it ({refused[0]} refusals before)")
        t0 = time.monotonic()
        pending = []
        for who in "ACB":
            value, exc, ms, wire = call(lambda c=clients[who]: c.volumes.get(volume))
            if exc is None:
                pending.append(who)
                record("X2", "volumes", "deleted by B", ctl[who], "get at once", value, exc, ms, wire, "state " + value.state, [])
                say(f"info volumes get at once on {ctl[who]}: returned {value.state}")
            else:
                reasons = notfound_conditions(value, exc, wire)
                record("X2", "volumes", "deleted by B", ctl[who], "get at once", value, exc, ms, wire, "ok" if not reasons else "FAIL", reasons)
                expect(not reasons, f"X2 volumes deleted at once on {ctl[who]}: {type(exc).__name__} {exc.request_id}")
        if pending:
            say(f"info volumes: {len(pending)} of 3 reads at once returned the volume; polling every 1 s up to 120 s")
            ok = until(lambda: all(call(lambda c=clients[w]: c.volumes.get(volume))[1] is not None for w in "ACB"), 120)
            expect(bool(ok), f"X2 volumes deleted: all three reads raise within 120 s (after {time.monotonic() - t0:.1f} s)")
            if ok:
                for who in "ACB":
                    nf("X2", "volumes", "deleted by B (after wait)", ctl[who], f"get after {time.monotonic() - t0:.1f} s",
                       lambda c=clients[who]: c.volumes.get(volume))

    # ---- X2 machines: last step -----------------------------------------------------------------------------------
    say("== X2 machines: the worker, drained and removed through B ==")
    for app in A.apps.list():
        A.apps.remove(app.id, disconnect=True)
    for job in A.jobs.list():
        A.jobs.remove(job.id)
    # A retained local volume on the worker would make the drain refuse (v2.md): dispose of every volume first.
    for volume_status in A.volumes.list():
        def dispose_one(vid=volume_status.id):
            try:
                A.volumes.remove(vid)
            except nca.ConflictError:
                return False
            except nca.NotFoundError:
                return True
            return True
        until(dispose_one, 180, every=3)
    until(lambda: not [v for v in A.volumes.list() if v.machine_id == worker.id], 120, every=3)
    emptied = until(lambda: not A.machines.pods(worker.id), 180, every=3)
    expect(bool(emptied), f"X2 machines deleted: no pod left on the worker before the drain ({len(A.machines.pods(worker.id))})")
    _, exc, _, _ = call(lambda: B.machines.drain(worker.id, timeout="2m"))
    expect(exc is None, f"X2 machines deleted: B drained the worker ({'ok' if exc is None else type(exc).__name__ + ' ' + str(exc)[:120]})")
    value, exc, ms, wire = call(lambda: B.machines.remove(worker.id))
    expect(exc is None, f"X2 machines deleted: B removed the worker ({'ok' if exc is None else type(exc).__name__ + ' ' + str(exc)[:120]})")
    if exc is None:
        t0 = time.monotonic()
        for who in "ACB":
            nf("X2", "machines", "deleted by B", ctl[who], f"get after {(time.monotonic() - t0) * 1000:.0f} ms",
               lambda c=clients[who]: c.machines.get(worker.id))
        removal("machines.remove again (deleted name)", lambda: A.machines.remove(worker.id))

    # ---- summary of the matrix -----------------------------------------------------------------------------------
    cells = {}
    for row in ROWS:
        if row["section"] == "X2":
            cells.setdefault(row["collection"], {}).setdefault(row["case"].split(" (")[0].split(":")[0], []).append(row["verdict"])
    say("== X2 matrix (collection: case -> verdicts) ==")
    for coll in sorted(cells):
        say(f"  {coll}: " + "; ".join(f"{case} {len(v)}x {sorted(set(v))}" for case, v in sorted(cells[coll].items())))


if __name__ == "__main__":
    sys.exit(main())
