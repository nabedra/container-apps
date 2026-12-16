#!/usr/bin/env python3
"""PYSEC-009: the cluster that answers must be the key's cluster (Python SDK, 1.2.2, scripted part).

    python3 check.py [--out DIR]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. Endpoint: shared/endpoint.py (a scripted HTTPS server
with a test CA; it logs every request). Reading table of the backlog README: `apps.deploy` is `cluster.deploy(App(...))`,
`crons.runs.trigger` is `cluster.jobs.run(...)`. Keys are built by sdk/python/tests/support/keys.py; no key is printed.

Expectations, fixed before the first run. E is the id the endpoint reports, K the id in the key (K != E).

  S1 match     K == E. As the FIRST call of a fresh Cluster each of status(), cluster.deploy(App), apps.list(), jobs.run,
               apps.logs (open and read), cluster.watch() through `for` and through `async for` returns its result and the
               log is exactly [GET /v3/info, <the call's own request>] (2 requests). One Cluster making status(), deploy,
               apps.list() in turn logs info once and 3 calls: 4 requests.
  S2 mismatch  K != E. As the FIRST call of a fresh Cluster each of the same 7 calls raises an error whose class is exactly
               AuthenticationError (type(e) is ...), code "unauthenticated", message naming both K and E, and no part of
               the key (whole key, secret part, metadata part) in str, repr, args, message, the traceback text, __cause__ and
               __context__; returns no result (no value, no line, no event); the log holds exactly 1 request, GET /v3/info
               (with an Authorization header); then cluster.deploy(App) raises the same error (same class, code, status,
               message, request id, path) and the log still holds exactly 1 request.
  S3 later     After a mismatch that was the first call of status(), each of the LATER calls (every collection method, a
               stream, a watch through `for` and through `async for`, a dry-run deploy; 68) raises the same error (same
               class, code, status, message) and the log stays at 1 request.
               (The first version of this part also made two watches before the mismatch and read them after. That was a
               wrong assumption of the harness: `Watch.__init__` opens its stream, so the watch made first is itself the
               first call and the one made next already finds the cluster refused. The part was changed to the lines above
               and rerun once, on the SDK and on the control; S1, S2, S4 and S5 were not rerun.)
  S4 extras    Where the identity is read (not asked by the pass line; the SDK compares the answer's X-NCA-Cluster-Id header
               too): header removed and body id differs: AuthenticationError, 1 request. Header differs and body id equals K:
               AuthenticationError, 1 request. Header removed and body id equals K: the call succeeds.
  S5 sanity    K == E and the LATER calls above on a Cluster whose endpoint answers 404 for them: every call sends at least one
               request after /v3/info and raises neither AuthenticationError nor ValidationError, so the arguments of S3 are
               valid and what stops them in S3 is the error and not their validation.

The check fails (exit 1) when any expectation is not met. Output: one line per case; with --out also cases.tsv and
requests.tsv (method, path, connection, has Authorization header; never a header value).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import datetime
import sys
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E_  # noqa: E402
from endpoint import CLUSTER_ID, Endpoint, error, ok, stream, use_sdk  # noqa: E402

nca = use_sdk()
AuthenticationError = nca.errors.AuthenticationError
ValidationError = nca.errors.ValidationError

E = CLUSTER_ID  # what the endpoint reports
K = "9a1e5d33-4c7b-4f0e-8a21-5b6c7d8e9f01"  # what the key says in the mismatch cases
FAILURES: list[str] = []
ROWS: list[tuple] = []
REQS: list[tuple] = []
KEYS = E_._load_keys()


def fail(where, why):
    FAILURES.append(f"{where}: {why}")
    print(f"FAIL {where}: {why}", flush=True)


def say(text):
    print(text, flush=True)


# -- bodies of valid answers ---------------------------------------------------------------------------------
STATUS = {"id": E, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}
DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": None, "revision": 3, "action": "created",
              "changes": []}
APP_DOC = {"id": "web", "image": "nginx", "port": 80}
RUN = {"id": "report:1", "job_id": "report", "trigger": "manual", "revision": 2, "attempt": 1, "state": "pending",
       "created_at": 1765275243000, "attempts": []}
LOG_LINE = {"timestamp": 1765275243000, "app_id": "web", "pod_id": "web:0:4711", "stream": "stdout", "message": "hi"}
EVENT = {"id": 1, "cursor": 1, "type": "app.created", "timestamp": 1700000000001, "cluster_id": E,
         "app_id": "web", "machine_id": None, "data": {}}
M1, V1, R1 = "00000000000000a1", "v-3f9a0c1e5b7d2a46", "req-3f9a0c1e5b7d"


def script(ep):
    ep.on("GET", "/v3/cluster/status", ok(STATUS))
    ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
    ep.on("GET", "/v3/apps", ok({"items": [APP_DOC], "next_page_token": None}))
    ep.on("POST", "/v3/jobs/report/runs", ok(RUN))
    ep.on("GET", "/v3/apps/web/logs", stream([LOG_LINE]))
    ep.on("GET", "/v3/events", stream([EVENT], end=False, hold=1.5))


APP = lambda: nca.App("web", image="nginx", port=80)  # noqa: E731


def _logs(c):
    with c.apps.logs("web") as lines:
        return list(lines)


def _run_logs(c):
    with c.jobs.runs.logs("report:1") as lines:
        return list(lines)


def _watch_for(c):
    w = c.watch(cursor=0)
    try:
        return [next(iter(w))]
    finally:
        w.close()


def _watch_async(c):
    w = c.watch(cursor=0)

    async def first():
        async for event in w:
            return [event]
        return []

    try:
        return asyncio.run(first())
    finally:
        w.close()


# the 7 first calls of S1 and S2: name -> (call, path of its own request)
FIRST = {
    "status": (lambda c: c.status(), "/v3/cluster/status"),
    "deploy": (lambda c: c.deploy(APP()), "/v3/deploy"),
    "apps.list": (lambda c: c.apps.list(), "/v3/apps"),
    "jobs.run": (lambda c: c.jobs.run("report"), "/v3/jobs/report/runs"),
    "apps.logs": (_logs, "/v3/apps/web/logs"),
    "watch (for)": (_watch_for, "/v3/events"),
    "watch (async for)": (_watch_async, "/v3/events"),
}

D1, D2 = datetime.date(2026, 12, 1), datetime.date(2026, 12, 2)
LATER = [
    ("status", lambda c: c.status()),
    ("resources", lambda c: c.resources()),
    ("metrics", lambda c: c.metrics()),
    ("deploy", lambda c: c.deploy(APP())),
    ("deploy(dry_run)", lambda c: c.deploy(APP(), dry_run=True)),
    ("apps.list", lambda c: c.apps.list()),
    ("apps.get", lambda c: c.apps.get("web")),
    ("apps.remove", lambda c: c.apps.remove("web")),
    ("apps.sources", lambda c: c.apps.sources("web")),
    ("apps.set_max_runtime", lambda c: c.apps.set_max_runtime("web", "3h")),
    ("apps.start", lambda c: c.apps.start("web")),
    ("apps.stop", lambda c: c.apps.stop("web")),
    ("apps.restart", lambda c: c.apps.restart("web")),
    ("apps.rollback", lambda c: c.apps.rollback("web", 3)),
    ("apps.status", lambda c: c.apps.status("web")),
    ("apps.metrics", lambda c: c.apps.metrics("web")),
    ("apps.pods", lambda c: c.apps.pods("web")),
    ("apps.history", lambda c: c.apps.history("web")),
    ("apps.logs (stream)", _logs),
    ("apps.metrics_push", lambda c: c.apps.metrics_push("web", "m", 1.0)),
    ("jobs.list", lambda c: c.jobs.list()),
    ("jobs.get", lambda c: c.jobs.get("report")),
    ("jobs.run", lambda c: c.jobs.run("report")),
    ("jobs.remove", lambda c: c.jobs.remove("report")),
    ("jobs.pause", lambda c: c.jobs.pause("report")),
    ("jobs.resume", lambda c: c.jobs.resume("report")),
    ("jobs.runs.list", lambda c: c.jobs.runs.list()),
    ("jobs.runs.get", lambda c: c.jobs.runs.get("report:1")),
    ("jobs.runs.cancel", lambda c: c.jobs.runs.cancel("report:1")),
    ("jobs.runs.wait", lambda c: c.jobs.runs.wait("report:1", timeout="5s")),
    ("jobs.runs.logs (stream)", _run_logs),
    ("machines.list", lambda c: c.machines.list()),
    ("machines.get", lambda c: c.machines.get(M1)),
    ("machines.drain_status", lambda c: c.machines.drain_status(M1)),
    ("machines.metrics", lambda c: c.machines.metrics(M1)),
    ("machines.pods", lambda c: c.machines.pods(M1)),
    ("machines.invite", lambda c: c.machines.invite()),
    ("machines.label", lambda c: c.machines.label(M1, {"a": "b"})),
    ("machines.drain", lambda c: c.machines.drain(M1, timeout="1m")),
    ("machines.remove", lambda c: c.machines.remove(M1)),
    ("machine_scale.get", lambda c: c.machine_scale.get()),
    ("machine_scale.remove", lambda c: c.machine_scale.remove()),
    ("secrets.list", lambda c: c.secrets.list()),
    ("secrets.get", lambda c: c.secrets.get("db-password")),
    ("secrets.set", lambda c: c.secrets.set("db-password", "test-value-not-a-secret")),
    ("secrets.remove", lambda c: c.secrets.remove("db-password")),
    ("certificates.list", lambda c: c.certificates.list()),
    ("certificates.get", lambda c: c.certificates.get("0123456789ab")),
    ("certificates.remove", lambda c: c.certificates.remove("0123456789ab")),
    ("volumes.list", lambda c: c.volumes.list()),
    ("volumes.get", lambda c: c.volumes.get(V1)),
    ("volumes.remove", lambda c: c.volumes.remove(V1)),
    ("volumes.done", lambda c: c.volumes.done(R1, external_id="vol-0def456")),
    ("volumes.failed", lambda c: c.volumes.failed(R1, "no disk")),
    ("tokens.create", lambda c: c.tokens.create(scope="read")),
    ("tokens.list", lambda c: c.tokens.list()),
    ("tokens.revoke", lambda c: c.tokens.revoke("4b1d0c9e7a21")),
    ("usage.query", lambda c: c.usage.query(D1, D2)),
    ("usage.costs", lambda c: c.usage.costs(D1, D2)),
    ("prices.get", lambda c: c.prices.get()),
    ("prices.remove", lambda c: c.prices.remove()),
    ("webhooks.list", lambda c: c.webhooks.list()),
    ("webhooks.get", lambda c: c.webhooks.get("ops")),
    ("webhooks.remove", lambda c: c.webhooks.remove("ops")),
    ("webhooks.test", lambda c: c.webhooks.test("ops")),
    ("webhooks.deliveries", lambda c: c.webhooks.deliveries("ops")),
    ("watch() (for)", _watch_for),
    ("watch() (async for)", _watch_async),
]


# -- helpers -------------------------------------------------------------------------------------------------
@contextlib.contextmanager
def endpoint(key_id=E, **kw):
    """An endpoint reporting E, a key for K=key_id of its CA, and a Cluster on them (closed at the end)."""
    with Endpoint(**kw) as ep:
        script(ep)
        key = KEYS.make_key(ep.ca_pem, cluster_id=key_id)
        cluster = nca.Cluster(ep.url, api_key=key.text, timeout="10s")
        try:
            yield ep, cluster, key
        finally:
            cluster.close()


def run(call, cluster):
    """(result, error): exactly one of them is not the marker."""
    try:
        return call(cluster), None
    except Exception as exc:  # noqa: BLE001
        return None, exc


def leak_text(exc):
    parts = [str(exc), repr(exc), repr(exc.args), getattr(exc, "message", ""), "".join(traceback.format_exception(exc))]
    for chained in (exc.__cause__, exc.__context__):
        if chained is not None:
            parts += [str(chained), repr(chained)]
    return "\n".join(parts)


def signature(exc):
    return (type(exc), exc.code, exc.status, exc.message, exc.request_id, exc.path, str(exc))


def request_rows(ep, case):
    for r in ep.log:
        REQS.append((case, r.method, r.path, r.conn, r.header("authorization") is not None))


def paths(ep):
    return [(r.method, r.path) for r in ep.log]


# -- S1 ------------------------------------------------------------------------------------------------------
def part_match():
    for name, (call, path) in FIRST.items():
        case = f"S1 match / first call {name}"
        with endpoint() as (ep, cluster, key):
            result, exc = run(call, cluster)
            request_rows(ep, case)
            got = paths(ep)
            if exc is not None:
                fail(case, f"raised {type(exc).__name__}: {exc}")
            elif result is None or result == [] or result == "":
                fail(case, f"returned {result!r}")
            if len(got) != 2 or got[0] != ("GET", "/v3/info") or got[1][1] != path:
                fail(case, f"log is {got}, expected [GET /v3/info, {path}]")
            ROWS.append((case, "ok" if exc is None else type(exc).__name__, len(ep.log), "|".join(f"{m} {p}" for m, p in got)))
            say(f"{case}: {'ok' if exc is None else type(exc).__name__}, {len(ep.log)} requests {got}")
    case = "S1 match / one Cluster, status + deploy + apps.list"
    with endpoint() as (ep, cluster, key):
        errs = [run(lambda c: f(c), cluster)[1] for f in (lambda c: c.status(), lambda c: c.deploy(APP()), lambda c: c.apps.list())]
        request_rows(ep, case)
        got = paths(ep)
        want = [("GET", "/v3/info"), ("GET", "/v3/cluster/status"), ("POST", "/v3/deploy"), ("GET", "/v3/apps")]
        if any(errs) or got != want:
            fail(case, f"errors {errs}, log {got}, expected {want}")
        ROWS.append((case, "ok" if not any(errs) else "error", len(ep.log), "|".join(f"{m} {p}" for m, p in got)))
        say(f"{case}: {len(ep.log)} requests {got}")


# -- S2 ------------------------------------------------------------------------------------------------------
def check_error(case, exc, key, ep=None):
    """The shape of the error of a mismatch (expectation S2)."""
    if exc is None:
        fail(case, "no error was raised")
        return
    if type(exc) is not AuthenticationError:
        fail(case, f"class is {type(exc).__module__}.{type(exc).__qualname__}, not exactly AuthenticationError: {exc}")
    if getattr(exc, "code", None) != "unauthenticated":
        fail(case, f"code is {getattr(exc, 'code', None)!r}, not 'unauthenticated'")
    text = str(exc)
    if K not in text or E not in text:
        fail(case, f"message does not name both ids: {text}")
    for label, secret in (("the key", key.text), ("its secret part", key.secret_part), ("its metadata part", key.meta_part)):
        if secret in leak_text(exc):
            fail(case, f"{label} appears in the error")


def part_mismatch():
    for name, (call, path) in FIRST.items():
        case = f"S2 mismatch / first call {name}"
        with endpoint(key_id=K) as (ep, cluster, key):
            result, exc = run(call, cluster)
            request_rows(ep, case + " (first)")
            n_first = len(ep.log)
            check_error(case, exc, key)
            if result is not None:
                fail(case, f"returned a result: {type(result).__name__}")
            got = paths(ep)
            if got != [("GET", "/v3/info")]:
                fail(case, f"{n_first} requests {got}, expected exactly [GET /v3/info]")
            elif ep.log[0].header("authorization") is None:
                fail(case, "the identity request carries no Authorization header")
            second, exc2 = run(lambda c: c.deploy(APP()), cluster)
            n_second = len(ep.log)
            check_error(case + " / later deploy", exc2, key)
            if second is not None:
                fail(case, f"the later deploy returned {type(second).__name__}")
            if exc is not None and exc2 is not None and signature(exc) != signature(exc2):
                fail(case, f"the later deploy raised a different error: {signature(exc2)} vs {signature(exc)}")
            if n_second != n_first:
                fail(case, f"the later deploy sent {n_second - n_first} more request(s): {paths(ep)}")
            ROWS.append((case, type(exc).__name__ if exc else "no error", n_first, f"later deploy: {type(exc2).__name__ if exc2 else 'no error'}, "
                         f"{n_second - n_first} more requests"))
            say(f"{case}: first {type(exc).__name__ if exc else 'NO ERROR'} with {n_first} request(s) {got}; later deploy "
                f"{type(exc2).__name__ if exc2 else 'NO ERROR'}, {n_second - n_first} more")
            if exc is not None and name == "status":
                say(f"    message: {exc}")


# -- S3 ------------------------------------------------------------------------------------------------------
def part_later():
    case = "S3 later calls"
    with endpoint(key_id=K) as (ep, cluster, key):
        _, first = run(lambda c: c.status(), cluster)
        check_error(case + " / status", first, key)
        n0 = len(ep.log)
        if n0 != 1:
            fail(case, f"{n0} requests after the first call, expected 1")
        bad = 0
        for name, call in LATER:
            result, exc = run(call, cluster)
            same = exc is not None and first is not None and signature(exc) == signature(first)
            more = len(ep.log) - n0
            if not same or more or result is not None:
                bad += 1
                fail(f"{case} / {name}", f"{'returned ' + repr(result) if result is not None else type(exc).__name__ if exc else 'no error'}"
                     f", same error: {same}, {more} more request(s)")
            ROWS.append((f"{case} / {name}", type(exc).__name__ if exc else "no error", len(ep.log), f"same error {same}"))
        say(f"{case}: {len(LATER)} calls, {bad} not refused with the same error, requests in the log {len(ep.log)}")
        request_rows(ep, case)


# -- S4 ------------------------------------------------------------------------------------------------------
def part_identity_variants():
    cases = [
        ("header removed, body id differs", K, {"X-NCA-Cluster-Id": None}, "error"),
        ("header differs, body id equals the key's", K, {"X-NCA-Cluster-Id": E}, "error"),
        ("header removed, body id equals the key's", E, {"X-NCA-Cluster-Id": None}, "ok"),
    ]
    for label, key_id, hdr, want in cases:
        case = f"S4 extra / {label}"
        with Endpoint() as ep:
            body_id = key_id if "header differs" in label else E  # the id the BODY reports
            ep.on("GET", "/v3/info", ok({"cluster_id": body_id, "daemon_version": "1.2.2", "api_version": 3}, headers=hdr))
            ep.on("GET", "/v3/cluster/status", ok(STATUS, headers=hdr))
            key = KEYS.make_key(ep.ca_pem, cluster_id=key_id)
            cluster = nca.Cluster(ep.url, api_key=key.text, timeout="10s")
            try:
                result, exc = run(lambda c: c.status(), cluster)
            finally:
                cluster.close()
            request_rows(ep, case)
            got = paths(ep)
            if want == "error":
                check_error(case, exc, key)
                if got != [("GET", "/v3/info")]:
                    fail(case, f"log {got}, expected exactly [GET /v3/info]")
            elif exc is not None or result is None or len(got) != 2:
                fail(case, f"expected success with 2 requests; error {exc!r}, log {got}")
            ROWS.append((case, type(exc).__name__ if exc else "ok", len(got), "|".join(f"{m} {p}" for m, p in got)))
            say(f"{case}: {type(exc).__name__ if exc else 'ok'}, {len(got)} request(s)")


# -- S5 ------------------------------------------------------------------------------------------------------
def part_sanity():
    case0 = "S5 sanity / later calls reach the endpoint with a matching key"
    skip = {"watch() (for)", "watch() (async for)"}  # their path is S1; an unscripted /v3/events would be retried
    reached = 0
    with Endpoint() as ep:  # nothing scripted: every route but /v3/info answers 404
        key = KEYS.make_key(ep.ca_pem, cluster_id=E)
        cluster = nca.Cluster(ep.url, api_key=key.text, timeout="10s")
        try:
            for name, call in LATER:
                if name in skip:
                    continue
                n = len(ep.log)
                _, exc = run(call, cluster)
                sent = len(ep.log) - n - (1 if n == 0 else 0)  # the first call also makes /v3/info
                bad = isinstance(exc, (AuthenticationError, ValidationError))
                if sent < 1 or bad:
                    fail(f"{case0} / {name}", f"{sent} request(s) after the handshake, error {type(exc).__name__ if exc else None}: {exc}")
                else:
                    reached += 1
        finally:
            cluster.close()
    ROWS.append((case0, f"{reached} of {len(LATER) - len(skip)} reached", "", ""))
    say(f"{case0}: {reached} of {len(LATER) - len(skip)} calls sent a request and raised neither AuthenticationError nor ValidationError")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out")
    parser.add_argument("--parts", default="S1,S2,S3,S4,S5")
    args = parser.parse_args()
    say(f"SDK: {nca.__file__}")
    for title, part in (("S1", part_match), ("S2", part_mismatch), ("S3", part_later), ("S4", part_identity_variants), ("S5", part_sanity)):
        if title not in args.parts.split(","):
            continue
        say(f"== {title} ==")
        try:
            part()
        except Exception:  # noqa: BLE001
            fail(title, "the part crashed:\n" + traceback.format_exc())
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / "cases.tsv").write_text("case\toutcome\trequests\tnote\n" + "".join("\t".join(str(c) for c in r) + "\n" for r in ROWS))
        (out / "requests.tsv").write_text("case\tmethod\tpath\tconnection\thas_authorization\n"
                                          + "".join("\t".join(str(c) for c in r) + "\n" for r in REQS))
    if FAILURES:
        say(f"FAILED: {len(FAILURES)} expectation(s) not met")
        return 1
    say(f"PASS: {len(ROWS)} cases, 0 expectations not met")
    return 0


if __name__ == "__main__":
    sys.exit(main())
