#!/usr/bin/env python3
"""PYEDGE-005: a stale version condition raises ConflictError and commits nothing. One run against a live cluster.

    NCA_ENDPOINT=https://<m2> NCA_API_KEY=... NCA_FIXTURE_IMAGE=... PYTHONPATH=<sdk src> \
        python3 check.py TAG OUTDIR CLI_BIN CLI_ENDPOINT

TAG       short id for every resource this run makes ("r" for the real run, "c" for the control)
OUTDIR    cases.jsonl, summary.json and inventory.json are written here
CLI_BIN   the `nca` binary used as "the other client" (a separate process with its own HOME and context)
CLI_ENDPOINT   the controller the CLI talks to

The SDK under test is whatever `import nabedra_container_apps` finds on PYTHONPATH (the clone's `sdk/python/src`, or the
patched copy of it for the negative control). Nothing here prints a key, a token or a secret value.

READING (fixed before the run; the table of the backlog README maps `expected_revision` to `if_version` (`If-Match`)):
  * Today's SDK has no `expected_revision` anywhere. `if_version` (sent as `If-Match`) exists on `apps.remove`,
    `apps.rollback`, `jobs.remove`, `webhooks.remove` and `prices.remove`. `machine_scale.remove` has none in the SDK (the CLI
    has `nca machine-scale remove --if-version`). `Cluster.deploy` has none: docs/api/v3.md "Declarations" and
    plans/1.2.0/cluster.md ("Direct deploy uses the same validation with no user-supplied precondition ... Drop global
    expected_revision"). The daemon checks `If-Match` against the resource's own `version` (daemon/src/state/deploy.rs
    `check_version`), not against the cluster revision.
  * The record's `apps.deploy`, `cluster.deploy`, `crons.deploy`, `webhooks.deploy`, `prices.deploy` are `cluster.deploy`. Their
    place in 1.2 for "a stale precondition raises ConflictError" is the reviewed preview: `cluster.deploy(preview)` after another
    client touched the same resource ("A touched resource ... invalidates the preview with ConflictError"). The "deploy" cases
    below use it. This is a reading the README table does not list; it is named in the note.
  * `connections.deploy` and `connections.remove` are gone (the connections collection was removed in 1.2): left out.
  * `ClusterStatus.revision` counts commits; "the value to pass" is the fetched resource's `.version` (status.py docstring).

EXPECTATIONS (every one fixed before the run; "case" = one numbered line in cases.jsonl):
  S  inventory: the methods of the SDK whose signature has `if_version` or `expected_revision` are exactly apps.remove,
     apps.rollback, jobs.remove, webhooks.remove, prices.remove (all `if_version`, none `expected_revision`). `deploy` and
     `machine_scale.remove` have neither. Passing `expected_revision=1` or `if_version=1` to deploy and to machine_scale.remove,
     and `expected_revision=1` to each of the five, raises TypeError and writes 0 request lines.
  D  deploy with a stale reviewed preview (A previews, the other client commits a change to the same resource, A commits the
     preview). 20 cases on an app (10 other = second Cluster on another controller, 10 other = the CLI), 10 on a job (5/5),
     3 each on a webhook, a price sheet and a machine scale (2 Cluster, 1 CLI).
  R  apps.rollback(if_version=stale): 10 cases (5/5).     M  apps.remove(if_version=stale): 10 cases (5/5).
  MD apps.remove(disconnect=True, if_version=stale): 3.   J  jobs.remove(...): 3.   W webhooks.remove(...): 3.
  P  prices.remove(...): 3.                               (each of the 3-case groups: 2 Cluster, 1 CLI)
  For every case of D, R, M, MD, J, W, P:
    1. the call raises an exception whose class is exactly nabedra_container_apps.errors.ConflictError, status 409, code "conflict";
    2. the cluster revision read after the call equals the revision the other client's commit returned, and equals the one read
       between the other client's commit and the call;
    3. a snapshot of the whole cluster (apps, jobs, webhooks, prices, machine scale, secrets, each with its version and
       declaration) is identical before and after the failed call, and for an app its history (list of revision ids) is identical
       (history grows by 0);
    4. the failed call wrote exactly 1 request line on the TLS socket of the SDK process (counted below the SDK, by wrapping
       ssl.SSLSocket.send): the method and path expected for the call, `If-Match` equal to the stale version for the five
       `if_version` calls and no `If-Match` for deploy; no other request between the call's start and its end;
    5. the same call with the current version (a fresh `.version` read, or a fresh preview) succeeds: no exception, the effect
       happened (rollback: the app's declaration is the old one and its history is one longer; remove: the resource is gone and
       get raises NotFoundError; deploy: the resource has the declaration of A's preview), and the cluster revision is larger
       than the other client's.
  V1 5 cases: an unrelated write by the other client moves the cluster revision but not the resource's version; the remove with
     the version read earlier succeeds. (What the contract means by a revision.)
  V2 3 cases: apps.remove(if_version=<cluster revision from status()>) when the cluster revision is not the app's version raises
     ConflictError with the snapshot unchanged and 1 request line.
  C  concurrency, 10 rounds: A (controller m1) and B (controller m4) both read the app's current version and call apps.rollback to the
     same old revision with it at the same moment (a barrier): exactly 1 returns a Deployment and exactly 1 raises exactly ConflictError;
     the history grows by exactly 1 and the cluster revision by exactly 1; each client wrote exactly 1 request line for the call;
     the winner's Deployment.revision equals the revision read afterwards.
  X  CLI on the machine scale, 3 cases: `nca machine-scale remove --if-version <stale>` exits 1, prints an `error: conflict` line on
     stderr, nothing on stdout, and the snapshot is unchanged; with the current version it exits 0 and the scale is gone. (The SDK has
     no such parameter, so this is not an SDK call; request counts are not observed for the CLI.)
  Q  daemon probes, 3 cases each, `POST /v3/deploy` with a stale `If-Match: 0` header, and with a body field `expected_revision: 0`
     (neither is sent by the SDK): neither raises ConflictError. The header case commits (the daemon has no deploy precondition). The
     body case is either refused with a ValidationError (nothing committed) or committed; either is recorded and neither is a pass
     or a fail of the record.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback

import nabedra_container_apps as nca
from nabedra_container_apps import (
    App, Job, MachineScale, Price, PriceSheet, Secret, Webhook,
)

E = nca.errors
TAG = sys.argv[1]
OUT = sys.argv[2]
CLI_BIN = sys.argv[3]
CLI_ENDPOINT = sys.argv[4]
os.makedirs(OUT, exist_ok=True)

IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
KEY = os.environ["NCA_API_KEY"]
BASE = os.environ["NCA_ENDPOINT"].rsplit(".", 1)[0]  # https://172.31.253
EP = {"m1": f"{BASE}.11:7400", "m2": f"{BASE}.12:7400", "m4": f"{BASE}.14:7400"}
SMALL = {"reserved_cpu": 0.05, "reserved_memory": "32Mi"}

# ── request lines below the SDK ─────────────────────────────────────────────────────────────

WIRE: list[tuple[int, str, str | None]] = []  # (thread, "METHOD /path", If-Match value)
_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
_send = ssl.SSLSocket.send


def _wrapped(self, data, flags=0):
    head = bytes(memoryview(data)[:4096])
    if head.startswith(_METHODS):
        lines = head.split(b"\r\n\r\n", 1)[0].decode("latin-1").split("\r\n")
        match = None
        for line in lines[1:]:  # only If-Match is kept; no other header is stored
            if line.lower().startswith("if-match:"):
                match = line.split(":", 1)[1].strip()
        WIRE.append((threading.get_ident(), " ".join(lines[0].split(" ")[:2]), match))
    return _send(self, data, flags)


ssl.SSLSocket.send = _wrapped


def attempt(fn):
    """(result, exception, request lines written by this thread during the call)."""
    me, mark = threading.get_ident(), len(WIRE)
    try:
        result, exc = fn(), None
    except Exception as e:  # noqa: BLE001
        result, exc = None, e
    return result, exc, [w for w in WIRE[mark:] if w[0] == me]


# ── clients ─────────────────────────────────────────────────────────────────────────────────

A = nca.Cluster(EP["m1"], api_key=KEY)   # the client under test, on controller m1
B = nca.Cluster(EP["m2"], api_key=KEY)   # the other client when it is a second Cluster, on controller m2
HOME = tempfile.mkdtemp(prefix="pe5-cli-")
ENV = dict(os.environ, HOME=HOME)
ENV.pop("NCA_API_KEY", None)
r = subprocess.run([CLI_BIN, "--json", "context", "add", "cli", "--endpoint", CLI_ENDPOINT, "--api-key-stdin"],
                   input=KEY, capture_output=True, text=True, env=ENV)
if r.returncode:
    print("cli context add failed", r.returncode, r.stderr.replace(KEY, "<key>")[:300])
    sys.exit(2)


def cli(*args, as_json=True):
    r = subprocess.run([CLI_BIN, "--context", "cli", *(["--json"] if as_json else []), *args], capture_output=True, text=True, env=ENV, timeout=120)
    return r.returncode, r.stdout.replace(KEY, "<key>"), r.stderr.replace(KEY, "<key>")


# ── declarations: v is the version of the content, so two values of v differ ─────────────────

SECRET = f"pe5{TAG}-hook-secret"


def rid(group, n):
    return f"pe5{TAG}-{group}-{n:02d}"


def mk_app(i, v):
    return App(i, image=IMAGE, command=["sleep", "3600"], port=None, scale=0, env={"V": str(v)}, **SMALL)


def mk_job(i, v):
    return Job(i, image=IMAGE, command=["true"], env={"V": str(v)}, **SMALL)


def mk_hook(i, v):
    return Webhook(i, url=f"https://hook.example.test/pe5/{v}", events=["app.degraded"], secret=Secret(SECRET))


def mk_prices(i, v):
    return PriceSheet(rules=[Price(cpu_core_hour=f"0.0{v}")])


def mk_scale(i, v):
    return MachineScale(min=0, max=3 + v)


KINDS = {
    "app": (mk_app, "app", lambda c: c.apps, "apps"),
    "job": (mk_job, "job", lambda c: c.jobs, "jobs"),
    "webhook": (mk_hook, "webhook", lambda c: c.webhooks, "webhooks"),
    "prices": (mk_prices, "prices", lambda c: c.prices, "prices"),
    "machine_scale": (mk_scale, "machine_scale", lambda c: c.machine_scale, "machine_scale"),
}


def fetch(c, kind, i):
    if kind == "app": return c.apps.get(i)
    if kind == "job": return c.jobs.get(i)
    if kind == "webhook": return c.webhooks.get(i)
    if kind == "prices": return c.prices.get()
    return c.machine_scale.get()


def version_of(c, kind, i):
    return fetch(c, kind, i).version


def remove_kind(c, kind, i, **kw):
    if kind == "app": return c.apps.remove(i, **kw)
    if kind == "job": return c.jobs.remove(i, **kw)
    if kind == "webhook": return c.webhooks.remove(i, **kw)
    if kind == "prices": return c.prices.remove(**kw)
    return c.machine_scale.remove()


def has_content(kind, x, v):
    """True when the fetched resource carries the content number v of the mk_* functions."""
    if kind in ("app", "job"):
        return x.env.get("V") == str(v)
    if kind == "webhook":
        return x.url.endswith(f"/{v}")
    if kind == "prices":
        return [str(r.cpu_core_hour) for r in x.rules] in ([f"0.0{v}"], [f"0.0{v}0"])
    return x.max == 3 + v


def canon(x):
    if hasattr(x, "to_dict"):
        return json.dumps(x.to_dict(), sort_keys=True)
    return json.dumps({"min": x.min, "max": x.max, "version": x.version}, sort_keys=True)


def snapshot(c, app_id=None):
    s = {"revision": c.status().revision}
    s["apps"] = sorted((a.id, a.version, canon(a)) for a in c.apps.list())
    s["jobs"] = sorted((a.id, a.version, canon(a)) for a in c.jobs.list())
    s["webhooks"] = sorted((a.id, a.version, canon(a)) for a in c.webhooks.list())
    for name, get in (("prices", c.prices.get), ("machine_scale", c.machine_scale.get)):
        try:
            x = get()
            s[name] = (x.version, canon(x))
        except E.NotFoundError:
            s[name] = None
    s["secrets"] = sorted((x.id, x.version) for x in c.secrets.list())
    if app_id is not None:
        try:
            s["history"] = [h.id for h in c.apps.history(app_id)]
        except E.NotFoundError:
            s["history"] = None
    return s


def diff(a, b):
    return sorted(k for k in set(a) | set(b) if a.get(k) != b.get(k))


# ── the other client ────────────────────────────────────────────────────────────────────────

def other_deploy(who, kind, spec):
    """Deploy `spec` with the other client; returns (revision it reports, action)."""
    if who == "cluster":
        d = B.deploy(spec)
        return d.revision, d.action
    path = os.path.join(HOME, "other.json")
    with open(path, "w") as f:
        json.dump({"resources": [{"kind": KINDS[kind][1], "spec": spec.to_dict()}]}, f)
    code, out, err = cli("deploy", "-f", path)
    if code:
        raise RuntimeError(f"cli deploy exited {code}: {err.strip()[:200]}")
    data = json.loads(out)
    return data["revision"], data.get("action")


def who_for(n, total):
    """Alternate the other client: odd n second Cluster, even n the CLI (3-case groups: 2 Cluster, 1 CLI)."""
    if total == 3:
        return ("cluster", "cluster", "cli")[n - 1]
    return "cluster" if n % 2 == 1 else "cli"


# ── cases ───────────────────────────────────────────────────────────────────────────────────

RECORDS: list[dict] = []
OUTFILE = open(os.path.join(OUT, "cases.jsonl"), "w")


def finish(rec):
    rec["ok"] = not rec["fails"]
    RECORDS.append(rec)
    OUTFILE.write(json.dumps(rec, sort_keys=True, default=str) + "\n")
    OUTFILE.flush()
    print(f"{rec['group']:>3} {rec['n']:>2} {rec.get('other', '-'):>7} {'ok' if rec['ok'] else 'FAIL'} "
          + ("" if rec["ok"] else "; ".join(rec["fails"])[:400]), flush=True)


def stale_checks(rec, exc, wire, expect_line, expect_match, s1, s2, rb, app_hist):
    f = rec["fails"]
    rec["exception"] = None if exc is None else f"{type(exc).__module__}.{type(exc).__qualname__}"
    if exc is None:
        f.append("no exception was raised")
    else:
        if type(exc) is not E.ConflictError:
            f.append(f"class is {type(exc).__module__}.{type(exc).__qualname__}: {exc}")
        else:
            rec["status"], rec["code"], rec["message"] = exc.status, exc.code, exc.message[:160]
            if exc.status != 409 or exc.code != "conflict":
                f.append(f"status {exc.status} code {exc.code!r}")
    rec["wire"] = [[w[1], w[2]] for w in wire]
    if len(wire) != 1:
        f.append(f"{len(wire)} request lines for the call: {rec['wire']}")
    elif wire[0][1] != expect_line or wire[0][2] != expect_match:
        f.append(f"request line {wire[0][1]!r} If-Match {wire[0][2]!r}, expected {expect_line!r} If-Match {expect_match!r}")
    rec["revision_other"], rec["revision_between"], rec["revision_after"] = rb, s1["revision"], s2["revision"]
    if not (s1["revision"] == rb == s2["revision"]):
        f.append(f"revision other client {rb}, between {s1['revision']}, after the failed call {s2['revision']}")
    changed = diff(s1, s2)
    rec["snapshot_changed"] = changed
    if changed:
        f.append(f"the cluster changed in {changed}")
    if app_hist:
        rec["history_before"], rec["history_after"] = len(s1["history"] or []), len(s2["history"] or [])
        if s1["history"] != s2["history"]:
            f.append("history changed")


def new_rec(group, n, who, kind, rid_):
    return {"group": group, "n": n, "other": who, "kind": kind, "id": rid_, "fails": [], "uptime": os.getloadavg()[0]}


def case_deploy(kind, n, total):
    who = who_for(n, total)
    make = KINDS[kind][0]
    i = rid("d" + kind[:3], n) if kind != "app" else rid("dapp", n)
    rec = new_rec("D-" + kind, n, who, kind, i)
    try:
        A.deploy(make(i, 1))
        pv = A.deploy(make(i, 2), dry_run=True)
        rb, act = other_deploy(who, kind, make(i, 3))
        rec["other_action"] = act
        if act not in ("created", "updated"):
            rec["fails"].append(f"harness: the other client's deploy was {act!r}, not a change")
        app_hist = kind == "app"
        s1 = snapshot(A, i if app_hist else None)
        _, exc, wire = attempt(lambda: A.deploy(pv))
        s2 = snapshot(A, i if app_hist else None)
        stale_checks(rec, exc, wire, "POST /v3/deploy", None, s1, s2, rb, app_hist)
        pv2 = A.deploy(make(i, 2), dry_run=True)
        dep = A.deploy(pv2)
        rec["recovery"] = {"revision": dep.revision, "action": dep.action}
        if dep.revision <= rb:
            rec["fails"].append(f"current-revision deploy returned revision {dep.revision}, not above {rb}")
        if not has_content(kind, fetch(A, kind, i), 2):
            rec["fails"].append("the deployed declaration is not the one of the preview")
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        try:
            remove_kind(A, kind, i)
        except Exception:  # noqa: BLE001
            pass
    finish(rec)


def history_len(c, i):
    return len(c.apps.history(i))


def case_rollback(n, total=10):
    who = who_for(n, total)
    i = rid("rb", n)
    rec = new_rec("R", n, who, "app", i)
    try:
        A.deploy(mk_app(i, 1))
        A.deploy(mk_app(i, 2))
        old = A.apps.history(i)[-1].id
        cur = A.apps.get(i).version
        rb, act = other_deploy(who, "app", mk_app(i, 3))
        s1 = snapshot(A, i)
        _, exc, wire = attempt(lambda: A.apps.rollback(i, old, if_version=cur))
        s2 = snapshot(A, i)
        stale_checks(rec, exc, wire, f"POST /v3/apps/{i}:rollback", str(cur), s1, s2, rb, True)
        fresh = A.apps.get(i).version
        dep = A.apps.rollback(i, old, if_version=fresh)
        rec["recovery"] = {"revision": dep.revision, "version_used": fresh, "history": history_len(A, i)}
        if dep.revision <= rb:
            rec["fails"].append(f"rollback with the current version returned revision {dep.revision}, not above {rb}")
        if A.apps.get(i).env.get("V") != "1":
            rec["fails"].append("the rolled back app does not have the old declaration")
        if history_len(A, i) != len(s1["history"]) + 1:
            rec["fails"].append("history did not grow by 1 after the successful rollback")
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        try:
            A.apps.remove(i)
        except Exception:  # noqa: BLE001
            pass
    finish(rec)


def case_remove(group, kind, n, total, disconnect=False):
    who = who_for(n, total)
    make = KINDS[kind][0]
    i = rid(group.lower(), n)
    rec = new_rec(group, n, who, kind, i)
    try:
        A.deploy(make(i, 1))
        cur = version_of(A, kind, i)
        rb, act = other_deploy(who, kind, make(i, 2))
        if act not in ("created", "updated"):
            rec["fails"].append(f"harness: the other client's deploy was {act!r}, not a change")
        app_hist = kind == "app"
        s1 = snapshot(A, i if app_hist else None)
        kw = {"if_version": cur}
        line = {"app": f"DELETE /v3/apps/{i}", "job": f"DELETE /v3/jobs/{i}", "webhook": f"DELETE /v3/webhooks/{i}",
                "prices": "DELETE /v3/prices"}[kind]
        if disconnect:
            kw["disconnect"] = True
            line += "?disconnect=true"
        _, exc, wire = attempt(lambda: remove_kind(A, kind, i, **kw))
        s2 = snapshot(A, i if app_hist else None)
        stale_checks(rec, exc, wire, line, str(cur), s1, s2, rb, app_hist)
        fresh = version_of(A, kind, i)
        kw["if_version"] = fresh
        remove_kind(A, kind, i, **kw)
        try:
            fetch(A, kind, i)
            rec["fails"].append("the resource is still there after the remove with the current version")
        except E.NotFoundError:
            pass
        rec["recovery"] = {"version_used": fresh, "revision": A.status().revision}
        if A.status().revision <= rb:
            rec["fails"].append("the remove with the current version did not advance the revision")
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        try:
            remove_kind(A, kind, i)
        except Exception:  # noqa: BLE001
            pass
    finish(rec)


def case_unrelated(n):
    i, other = rid("v1", n), rid("v1o", n)
    who = "cluster" if n % 2 else "cli"
    rec = new_rec("V1", n, who, "app", i)
    try:
        A.deploy(mk_app(i, 1))
        cur = A.apps.get(i).version
        r0 = A.status().revision
        rb, _ = other_deploy(who, "app", mk_app(other, 1))
        rec["revision_before"], rec["revision_other"] = r0, rb
        if rb <= r0:
            rec["fails"].append("harness: the unrelated write did not move the cluster revision")
        if A.apps.get(i).version != cur:
            rec["fails"].append("an unrelated write changed the app's version")
        _, exc, wire = attempt(lambda: A.apps.remove(i, if_version=cur))
        rec["exception"] = None if exc is None else type(exc).__qualname__
        rec["wire"] = [[w[1], w[2]] for w in wire]
        if exc is not None:
            rec["fails"].append(f"remove with the unchanged version raised {type(exc).__qualname__}: {exc}")
        try:
            A.apps.get(i)
            rec["fails"].append("the app is still there")
        except E.NotFoundError:
            pass
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        for x in (i, other):
            try:
                A.apps.remove(x)
            except Exception:  # noqa: BLE001
                pass
    finish(rec)


def case_cluster_revision(n):
    i, other = rid("v2", n), rid("v2o", n)
    who = "cluster"
    rec = new_rec("V2", n, who, "app", i)
    try:
        A.deploy(mk_app(i, 1))
        rb, _ = other_deploy(who, "app", mk_app(other, 1))
        ver = A.apps.get(i).version
        rev = A.status().revision
        rec["app_version"], rec["cluster_revision"] = ver, rev
        if ver == rev:
            rec["fails"].append("harness: the app's version equals the cluster revision")
        s1 = snapshot(A, i)
        _, exc, wire = attempt(lambda: A.apps.remove(i, if_version=rev))
        s2 = snapshot(A, i)
        stale_checks(rec, exc, wire, f"DELETE /v3/apps/{i}", str(rev), s1, s2, rb, True)
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        for x in (i, other):
            try:
                A.apps.remove(x)
            except Exception:  # noqa: BLE001
                pass
    finish(rec)


def case_race(n):
    i = rid("cc", n)
    rec = new_rec("C", n, "race", "app", i)
    C1 = nca.Cluster(EP["m1"], api_key=KEY)
    C2 = nca.Cluster(EP["m4"], api_key=KEY)
    try:
        C1.status(); C2.status()  # handshakes before the barrier
        A.deploy(mk_app(i, 1))
        A.deploy(mk_app(i, 2))
        old = A.apps.history(i)[-1].id
        cur = A.apps.get(i).version
        before = snapshot(A, i)
        barrier = threading.Barrier(2)
        out = {}

        def run(name, client):
            barrier.wait()
            t0 = time.perf_counter()
            r, exc, wire = attempt(lambda: client.apps.rollback(i, old, if_version=cur))
            out[name] = (r, exc, wire, t0, time.perf_counter())

        ts = [threading.Thread(target=run, args=(k, c)) for k, c in (("m1", C1), ("m4", C2))]
        for t in ts: t.start()
        for t in ts: t.join()
        after = snapshot(A, i)
        wins = [k for k, v in out.items() if v[1] is None]
        confl = [k for k, v in out.items() if v[1] is not None and type(v[1]) is E.ConflictError]
        other = [(k, type(v[1]).__qualname__) for k, v in out.items() if v[1] is not None and type(v[1]) is not E.ConflictError]
        rec["winners"], rec["conflicts"], rec["other_errors"] = wins, confl, other
        rec["wire"] = {k: [[w[1], w[2]] for w in v[2]] for k, v in out.items()}
        starts = sorted(v[3] for v in out.values())
        rec["start_gap_ms"] = round((starts[1] - starts[0]) * 1000, 2)
        rec["overlap"] = all(a[3] < b[4] for a in out.values() for b in out.values() if a is not b)
        if len(wins) != 1 or len(confl) != 1 or other:
            rec["fails"].append(f"winners {wins}, conflicts {confl}, other errors {other}")
        for k, v in out.items():
            if len(v[2]) != 1 or v[2][0][1] != f"POST /v3/apps/{i}:rollback" or v[2][0][2] != str(cur):
                rec["fails"].append(f"{k} wrote {v[2]}")
        rec["history_before"], rec["history_after"] = len(before["history"]), len(after["history"])
        rec["revision_before"], rec["revision_after"] = before["revision"], after["revision"]
        if len(after["history"]) != len(before["history"]) + 1:
            rec["fails"].append("history did not grow by exactly 1")
        if after["revision"] != before["revision"] + 1:
            rec["fails"].append("revision did not grow by exactly 1")
        if wins and out[wins[0]][0].revision != after["revision"]:
            rec["fails"].append("the winner's revision is not the cluster revision")
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        C1.close(); C2.close()
        try:
            A.apps.remove(i)
        except Exception:  # noqa: BLE001
            pass
    finish(rec)


def case_cli_scale(n, total=3):
    who = "cluster"
    rec = new_rec("X", n, "cluster", "machine_scale", "machine_scale")
    try:
        A.deploy(mk_scale("", 1))
        cur = A.machine_scale.get().version
        rb, _ = other_deploy(who, "machine_scale", mk_scale("", 2))
        s1 = snapshot(A)
        code, out, err = cli("machine-scale", "remove", "--if-version", str(cur), as_json=False)  # text form: one "error:" line
        s2 = snapshot(A)
        rec["cli"] = {"exit": code, "stdout_bytes": len(out), "stderr": err.strip()[:200]}
        if code != 1 or out.strip() or not err.startswith("error: conflict"):
            rec["fails"].append(f"exit {code}, stdout {len(out)} bytes, stderr {err.strip()[:100]!r}")
        rec["revision_other"], rec["revision_between"], rec["revision_after"] = rb, s1["revision"], s2["revision"]
        if not (s1["revision"] == rb == s2["revision"]) or diff(s1, s2):
            rec["fails"].append(f"cluster changed: {diff(s1, s2)}")
        fresh = A.machine_scale.get().version
        code, out, err = cli("machine-scale", "remove", "--if-version", str(fresh), as_json=False)
        rec["recovery"] = {"exit": code}
        if code != 0:
            rec["fails"].append(f"the remove with the current version exited {code}: {err.strip()[:100]}")
        try:
            A.machine_scale.get()
            rec["fails"].append("the machine scale is still there")
        except E.NotFoundError:
            pass
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        try:
            A.machine_scale.remove()
        except Exception:  # noqa: BLE001
            pass
    finish(rec)


def case_probe(kind, n):
    i = rid("q" + kind, n)
    rec = new_rec("Q-" + kind, n, "-", "app", i)
    try:
        A.deploy(mk_app(i, 1))
        r0 = A.status().revision
        body = {"resources": [{"kind": "app", "spec": mk_app(i, 2).to_dict()}], "refresh_images": False, "dry_run": False, "adopt": []}
        if kind == "header":
            _, exc, wire = attempt(lambda: A._transport.request("POST", "/v3/deploy", body, write="repeatable", if_match=0))
        else:
            body["expected_revision"] = 0
            _, exc, wire = attempt(lambda: A._transport.request("POST", "/v3/deploy", body, write="repeatable"))
        r1 = A.status().revision
        rec["exception"] = None if exc is None else f"{type(exc).__qualname__}: {str(exc)[:120]}"
        rec["revision_before"], rec["revision_after"], rec["wire"] = r0, r1, [[w[1], w[2]] for w in wire]
        rec["committed"] = r1 > r0
        if exc is not None and type(exc) is E.ConflictError:
            rec["fails"].append("ConflictError from a deploy with a stale condition the contract does not define")
        if kind == "header" and (exc is not None or r1 <= r0):
            rec["fails"].append("the deploy with a stale If-Match did not commit")
        if kind == "body" and exc is None and r1 <= r0:
            rec["fails"].append("no error and no commit")
    except Exception:  # noqa: BLE001
        rec["fails"].append("harness or product error: " + traceback.format_exc()[-600:])
    finally:
        try:
            A.apps.remove(i)
        except Exception:  # noqa: BLE001
            pass
    finish(rec)


def inventory():
    rec = new_rec("S", 1, "-", "-", "-")
    found, rows = [], []
    members = [("cluster", A)]
    for n in dir(A):
        sub = getattr(A, n) if not n.startswith("_") else None
        if sub is not None and not callable(sub) and type(sub).__module__.startswith("nabedra_container_apps"):
            members.append((n, sub))
            for m in dir(sub):
                inner = getattr(sub, m) if not m.startswith("_") else None
                if inner is not None and not callable(inner) and type(inner).__module__.startswith("nabedra_container_apps"):
                    members.append((f"{n}.{m}", inner))
    for owner, obj in members:
        for name in dir(obj):
            if name.startswith("_"):
                continue
            fn = getattr(obj, name)
            if not callable(fn) or inspect.isclass(fn):
                continue
            try:
                params = list(inspect.signature(fn).parameters)
            except (TypeError, ValueError):
                continue
            hit = [p for p in params if p in ("if_version", "expected_revision") or "version" in p or p.endswith("_revision")]
            rows.append({"method": f"{owner}.{name}", "params": params})
            if hit:
                found.append(f"{owner}.{name}({', '.join(hit)})")
    rec["methods_with_a_condition"] = sorted(found)
    expect = sorted(["apps.remove(if_version)", "apps.rollback(if_version)", "jobs.remove(if_version)",
                     "webhooks.remove(if_version)", "prices.remove(if_version)"])
    if rec["methods_with_a_condition"] != expect:
        rec["fails"].append(f"methods with a condition: {rec['methods_with_a_condition']}, expected {expect}")
    json.dump({"methods": rows, "with_condition": rec["methods_with_a_condition"]},
              open(os.path.join(OUT, "inventory.json"), "w"), indent=1, sort_keys=True)
    i = rid("s", 1)
    typeerrors = []
    calls = [
        ("deploy(expected_revision)", lambda: A.deploy(mk_app(i, 1), expected_revision=1)),
        ("deploy(if_version)", lambda: A.deploy(mk_app(i, 1), if_version=1)),
        ("machine_scale.remove(expected_revision)", lambda: A.machine_scale.remove(expected_revision=1)),
        ("machine_scale.remove(if_version)", lambda: A.machine_scale.remove(if_version=1)),
        ("apps.remove(expected_revision)", lambda: A.apps.remove(i, expected_revision=1)),
        ("apps.rollback(expected_revision)", lambda: A.apps.rollback(i, 1, expected_revision=1)),
        ("jobs.remove(expected_revision)", lambda: A.jobs.remove(i, expected_revision=1)),
        ("webhooks.remove(expected_revision)", lambda: A.webhooks.remove(i, expected_revision=1)),
        ("prices.remove(expected_revision)", lambda: A.prices.remove(expected_revision=1)),
    ]
    for label, fn in calls:
        _, exc, wire = attempt(fn)
        typeerrors.append({"call": label, "exception": None if exc is None else type(exc).__qualname__, "request_lines": len(wire)})
        if type(exc) is not TypeError or wire:
            rec["fails"].append(f"{label}: {type(exc).__qualname__ if exc else 'no exception'}, {len(wire)} request lines")
    rec["keyword_calls"] = typeerrors
    finish(rec)


def main():
    print(f"sdk {os.path.dirname(nca.__file__)} version {nca.__version__} python {sys.version.split()[0]} tag {TAG} load {os.getloadavg()}", flush=True)
    A.secrets.set(SECRET, "pe5-" + hashlib.sha256(os.urandom(16)).hexdigest()[:16])
    st = A.status()
    print(f"cluster revision {st.revision} voters {len(st.voter_ids)} machines {st.machine_count} apps {st.app_count}", flush=True)
    inventory()
    k = 1 if os.environ.get("PE5_SMOKE") else None  # PE5_SMOKE=1: one case per group, to try the harness (never the real run)
    for n in range(1, (k or 20) + 1): case_deploy("app", n, 20)
    for n in range(1, (k or 10) + 1): case_deploy("job", n, 10)
    for kind in ("webhook", "prices", "machine_scale"):
        for n in range(1, (k or 3) + 1): case_deploy(kind, n, 3)
    for n in range(1, (k or 10) + 1): case_rollback(n)
    for n in range(1, (k or 10) + 1): case_remove("M", "app", n, 10)
    for n in range(1, (k or 3) + 1): case_remove("MD", "app", n, 3, disconnect=True)
    for n in range(1, (k or 3) + 1): case_remove("J", "job", n, 3)
    for n in range(1, (k or 3) + 1): case_remove("W", "webhook", n, 3)
    for n in range(1, (k or 3) + 1): case_remove("P", "prices", n, 3)
    for n in range(1, (k or 5) + 1): case_unrelated(n)
    for n in range(1, (k or 3) + 1): case_cluster_revision(n)
    for n in range(1, (k or 10) + 1): case_race(n)
    for n in range(1, (k or 3) + 1): case_cli_scale(n)
    for n in range(1, (k or 3) + 1): case_probe("header", n)
    for n in range(1, (k or 3) + 1): case_probe("body", n)
    try:
        A.secrets.remove(SECRET)
    except Exception as e:  # noqa: BLE001
        print("secret cleanup:", type(e).__qualname__)
    groups: dict[str, list[bool]] = {}
    for r in RECORDS:
        groups.setdefault(r["group"], []).append(r["ok"])
    left = A.status()
    summary = {"tag": TAG, "sdk": os.path.dirname(nca.__file__), "load_end": os.getloadavg(),
               "groups": {g: {"cases": len(v), "ok": sum(v)} for g, v in groups.items()},
               "cluster_after": {"revision": left.revision, "apps": left.app_count}}
    json.dump(summary, open(os.path.join(OUT, "summary.json"), "w"), indent=1, sort_keys=True)
    print(json.dumps(summary["groups"], sort_keys=True), flush=True)
    print("cluster after", summary["cluster_after"], flush=True)
    A.close(); B.close()
    shutil.rmtree(HOME, ignore_errors=True)  # the CLI context (it holds the key) is removed with the run
    return 0 if all(r["ok"] for r in RECORDS) else 1


if __name__ == "__main__":
    sys.exit(main())
