#!/usr/bin/env python3
"""PYCOR-016: each method makes one call to its route (Python SDK 1.2.2, admin API v3). Scripted part.

    python3 check.py [--out DIR]          SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone

Expectations: expectations.md and the table routes.py, both committed before the first run. This file only runs them.
Scripted HTTPS endpoint of helpers/shared/endpoint.py (test CA, answers from a script, logs every request).

  S0  the public methods of Cluster and of its collections found by introspection equal the rows of the table, both ways;
  S1  every row, every variant, called on a new client (first call: handshake + the table's requests) and once more on the
      same client (the table's requests only); method, path and the listed query items equal; nothing else is sent;
  S2  no answer from a cache: the second call returns the second scripted answer;
  S3  legal ids arrive as one percent-encoded segment;
  S4  ids the local rules refuse raise ValidationError and send nothing;
  S5  repr, str, == and every attribute of every result object send nothing;
  B   (beyond the record, not gating) a 404 answer is not retried; the methods of a Deployment.
Exit code 0 when S0 to S5 hold.
"""
from __future__ import annotations

import argparse
import collections
import copy
import gzip
import json
import os
import re
import socket
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE))
from endpoint import Endpoint, error, ok, stream, use_sdk  # noqa: E402

import routes as R  # noqa: E402

nca = use_sdk()
ROOT = HERE.parents[4]
REC = ROOT / "docs/testing/1.2.2-backlog/evidence/assets/PYEDGE-010/recordings"
IMG = "nginx:1.27"
ISSUED = "ba008a7ec5f1"
BAD_IDS = ["a/b", "a b", "%41", "a b/c", "a%41", "api->db/tcp"]
ValidationError = nca.errors.ValidationError

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ARGS = ap.parse_args()
OUT = Path(ARGS.out) if ARGS.out else None
LOG = open(OUT / "check.log", "w") if OUT else None
ROWS: list[tuple] = []
FAILS: list[str] = []
WARN: list[str] = []
RESULTS: list = []


def say(text: str = "") -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def expect(cond, what: str, gating: bool = True) -> bool:
    if cond:
        say(f"ok   {what}")
    else:
        (FAILS if gating else WARN).append(what)
        say(f"{'FAIL' if gating else 'note'} {what}")
    return bool(cond)


# ---- scripted answers (the recorded bodies of PYEDGE-010 plus the small ones the contract gives) --------------------------
def rec(name: str) -> bytes:
    return (REC / f"{name}.json").read_bytes()


def jb(obj) -> bytes:
    return json.dumps(obj).encode()


def lines(name: str, ext: str = "ndjson") -> list[str]:
    return (REC / f"{name}.{ext}").read_text().splitlines()


def issue_answer(scope: str, bootstrap):
    body = json.loads(rec("w_token_create"))
    body.update(id=ISSUED, scope=scope, value="value-" + ISSUED, bootstrap=bootstrap, uses_left=1 if bootstrap else None)
    return ok(jb(body), status=201)


def drain_body(state: str) -> dict:
    body = json.loads(rec("machine_drain"))
    body["state"] = state
    return body


S = r"[^/]+"
TABLE: list[tuple] = []


def route(method, pattern, fn):
    TABLE.append((method, re.compile("^" + pattern + "$"), fn))


def body(raw, status=200):
    return lambda req, n, st: ok(raw() if callable(raw) else raw, status=status)


def _deploy(req, n, st):
    doc = json.loads(req.body or b"{}")
    if doc.get("dry_run"):
        return ok(rec("w_deploy_preview"))
    out = json.loads(rec("w_deploy"))
    out["id"] = st.get("deployment", out["id"])
    return ok(jb(out))


def _run(req, n, st):
    return ok(rec("w_job_run")) if n == 0 else ok(rec("run_get"))


route("GET", "/v3/cluster/status", body(lambda: rec("cluster_status")))
route("GET", "/v3/cluster/resources", body(lambda: rec("cluster_resources")))
route("GET", "/v3/cluster/metrics", body(lambda: rec("cluster_metrics")))
route("POST", "/v3/deploy", _deploy)
route("GET", "/v3/events", lambda req, n, st: stream(json.loads(rec("events_page"))["items"]))
route("GET", "/v3/apps", body(lambda: rec("apps_list")))
route("GET", f"/v3/apps/{S}", body(lambda: rec("app_get")))
route("DELETE", f"/v3/apps/{S}", body(jb({"revision": 18, "removed": True, "changes": []})))
route("POST", f"/v3/apps/{S}:start", body(b"{}"))
route("POST", f"/v3/apps/{S}:stop", body(b"{}"))
route("POST", f"/v3/apps/{S}:restart", body(lambda: rec("w_restart")))
route("POST", f"/v3/apps/{S}:rollback", body(lambda: rec("w_rollback")))
route("POST", f"/v3/apps/{S}:set-max-runtime", body(b"{}"))
route("POST", f"/v3/apps/{S}/metrics", body(b"{}"))
route("GET", f"/v3/apps/{S}/status", body(lambda: rec("app_status")))
route("GET", f"/v3/apps/{S}/metrics", body(lambda: rec("app_metrics")))
route("GET", f"/v3/apps/{S}/pods", body(lambda: rec("app_pods")))
route("GET", f"/v3/apps/{S}/history", body(lambda: rec("app_history")))
route("GET", f"/v3/apps/{S}/sources", body(lambda: rec("app_sources")))
route("GET", f"/v3/apps/{S}/logs", lambda req, n, st: stream(lines("app_logs")))
route("GET", "/v3/machines", body(lambda: rec("machines_list")))
route("GET", f"/v3/machines/{S}", body(lambda: rec("machine_get")))
route("GET", f"/v3/machines/{S}/metrics", body(lambda: rec("machine_metrics")))
route("GET", f"/v3/machines/{S}/pods", body(lambda: rec("machine_pods")))
route("GET", f"/v3/machines/{S}/drain", lambda req, n, st: ok(jb(drain_body("completed" if n >= 0 else "running"))))
route("POST", f"/v3/machines/{S}:label", body(lambda: rec("machine_get")))
route("POST", f"/v3/machines/{S}:drain", lambda req, n, st: ok(jb(drain_body("running")), status=202))
route("DELETE", f"/v3/machines/{S}", body(jb({"removed": True})))
route("POST", "/v3/machines:invite", lambda req, n, st: issue_answer("join-as-worker", "#!/bin/sh\nexit 0\n"))
route("GET", "/v3/secrets", body(lambda: rec("secrets_list")))
route("GET", f"/v3/secrets/{S}", body(lambda: rec("secret_get")))
route("PUT", f"/v3/secrets/{S}", body(lambda: rec("w_secret_set")))
route("DELETE", f"/v3/secrets/{S}", body(jb({"removed": True})))
route("GET", "/v3/volumes", body(lambda: rec("volumes_list")))
route("GET", f"/v3/volumes/{S}", body(lambda: rec("volume_get")))
route("DELETE", f"/v3/volumes/{S}", body(jb({"removed": True})))
route("POST", f"/v3/volumes/{S}:done", body(jb({"applied": True})))
route("POST", f"/v3/volumes/{S}:failed", body(jb({"applied": True})))
route("GET", "/v3/jobs", body(lambda: rec("jobs_list")))
route("GET", f"/v3/jobs/{S}", body(lambda: rec("job_get")))
route("POST", f"/v3/jobs/{S}/runs", body(lambda: rec("w_job_run"), status=201))
route("DELETE", f"/v3/jobs/{S}", body(jb({"revision": 12, "removed": True})))
route("POST", f"/v3/jobs/{S}:pause", body(b"{}"))
route("POST", f"/v3/jobs/{S}:resume", body(b"{}"))
route("GET", "/v3/runs", body(lambda: rec("runs_list")))
route("GET", f"/v3/runs/{S}", _run)
route("POST", f"/v3/runs/{S}:cancel", body(lambda: rec("run_get")))
route("GET", f"/v3/runs/{S}/logs", lambda req, n, st: stream(lines("run_logs")))
route("POST", "/v3/tokens", lambda req, n, st: issue_answer(json.loads(req.body or b"{}").get("scope", "read"), None))
route("POST", f"/v3/tokens/{S}:confirm", lambda req, n, st: ok(jb({"id": req.path.split("/")[-1].removesuffix(":confirm"), "active": True})))
route("GET", "/v3/tokens", body(lambda: rec("tokens_list")))
route("DELETE", f"/v3/tokens/{S}", body(jb({"revoked": True})))
route("GET", "/v3/usage", body(lambda: rec("usage_query")))
route("POST", "/v3/usage:costs", body(lambda: rec("usage_costs")))
route("GET", "/v3/prices", body(lambda: rec("prices_get")))
route("DELETE", "/v3/prices", body(jb({"revision": 5, "removed": True})))
route("GET", "/v3/webhooks", body(lambda: rec("webhooks_list")))
route("GET", f"/v3/webhooks/{S}", body(lambda: rec("webhook_get")))
route("DELETE", f"/v3/webhooks/{S}", body(jb({"revision": 6, "removed": True})))
route("POST", f"/v3/webhooks/{S}:test", body(lambda: rec("w_webhook_test")))
route("GET", f"/v3/webhooks/{S}/deliveries", body(lambda: rec("webhook_deliveries")))
route("POST", "/v3/certificates", body(lambda: rec("certificate_get"), status=201))
route("GET", "/v3/certificates", body(lambda: rec("certificates_list")))
route("GET", f"/v3/certificates/{S}", body(lambda: rec("certificate_get")))
route("DELETE", f"/v3/certificates/{S}", body(jb({"removed": True})))
route("GET", "/v3/machine-scale", body(lambda: rec("machine_scale")))
route("DELETE", "/v3/machine-scale", body(jb({"revision": 9, "removed": True})))
route("GET", f"/v3/deployments/{S}", body(lambda: rec("deployment_get_ready")))


def router(state=None, override=None):
    """The scripted daemon: one function answering every request of a case from TABLE (or from ``override``)."""
    counts: collections.Counter = collections.Counter()
    st = state if state is not None else {}

    def handler(req):
        key = (req.method, req.path)
        n = counts[key]
        counts[key] += 1
        if override:
            got = override(req, n)
            if got is not None:
                return got
        for method, rx, fn in TABLE:
            if method == req.method and rx.match(req.path):
                return fn(req, n, st)
        return error(404, "not_found", f"no script for {req.method} {req.path}")

    return handler


# ---- the rig ---------------------------------------------------------------------------------------------------------
EP = Endpoint(names=["cluster.example.com"]).start()


def new_client():
    return nca.Cluster(EP.url, api_key=EP.api_key, timeout="10s")


def reset(state=None, override=None):
    EP.clear()
    EP.on("*", "*", router(state, override))


def fill(template: str, ids: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda m: ISSUED if m.group(1) == "issued" else quote(ids[m.group(1)], safe=""), template)


def fmt(req) -> str:
    return f"{req.method} {req.path}" + (f"?{req.query}" if req.query else "")


def kinds_of(v) -> set:
    found = set(v.ids_of())
    for values in v.query.values():
        for value in values:
            found |= set(re.findall(r"\{(\w+)\}", value))
    return found


def evaluate(v, ids, first: bool, log) -> tuple[bool, str, str]:
    """(passed, expected text, observed text)"""
    hs = [("GET", "/v3/info")] if first and v.mode != "zero" else []
    want = [(m, fill(p, ids)) for m, p in v.reqs]
    obs = [(r.method, r.path) for r in log]
    exp_text = " ; ".join(f"{m} {p}" for m, p in hs + want) + (f" ; then >=1 x {v.repeat[0]} {fill(v.repeat[1], ids)}" if v.repeat else "")
    obs_text = " ; ".join(fmt(r) for r in log)
    if v.mode == "zero":
        return (not log), "0 requests", obs_text or "0 requests"
    if v.mode == "poll":
        head = hs + want
        rest = obs[len(head):]
        rep = (v.repeat[0], fill(v.repeat[1], ids))
        good = obs[:len(head)] == head and len(rest) >= 1 and all(r == rep for r in rest)
    else:  # one, two, two_calls, stream
        good = obs == hs + want
    if good and v.query:
        first_req = [r for r in log if r.path != "/v3/info"][0]
        got = parse_qs(first_req.query, keep_blank_values=True)
        for key, values in v.query.items():
            exp = [re.sub(r"\{(\w+)\}", lambda m: ids[m.group(1)], x) for x in values]
            if got.get(key) != exp:
                good = False
                obs_text += f"  [query {key}: got {got.get(key)}, want {exp}]"
        if "pod" in v.ids_of() or any("{pod}" in x for xs in v.query.values() for x in xs):
            if f"pod_id={quote(ids['pod'], safe='')}" not in first_req.query:
                good = False
                obs_text += "  [pod_id not percent-encoded]"
    return good, exp_text, obs_text


def run_variant(label, v, ids, phases=("first", "second"), state=None, note=""):
    """Calls ``v`` on a new client and again on the same client. Returns the list of (phase, passed)."""
    out = []
    c = new_client()
    try:
        for phase in phases:
            reset(state)
            first = phase == "first"
            exc = None
            result = None
            try:
                if v.mode == "zero":
                    if label == "cluster.close":
                        c.status()
                        EP.log.clear()
                    if label == "cluster.from_env":
                        os.environ["NCA_ENDPOINT"], os.environ["NCA_API_KEY"] = EP.url, EP.api_key
                        result = nca.Cluster.from_env()
                    else:
                        result = v.call(c, ids)
                else:
                    result = v.call(c, ids)
            except BaseException as e:  # noqa: BLE001
                exc = e
            if v.mode == "stream":
                time.sleep(0.25)
            log = list(EP.log)
            good, exp_text, obs_text = evaluate(v, ids, first, log)
            if v.mode == "zero" and (EP.failed_connections or EP.lookups):
                good = False
                obs_text += f" [failed connections {EP.failed_connections}, lookups {len(EP.lookups)}]"
            name = f"{label}" + (f" [{v.name}]" if v.name else "")
            ROWS.append((label, v.name, phase + note, v.mode, exp_text, obs_text, "ok" if good else "FAIL",
                         type(exc).__name__ if exc else ""))
            if result is not None:
                RESULTS.append((label, result))
            if exc is not None and v.mode != "zero" and not isinstance(exc, nca.errors.NotFoundError):
                WARN.append(f"{name} {phase}: raised {type(exc).__name__}: {str(exc)[:120]}")
            expect(good, f"S1 {name}, {phase} call{note}: {obs_text if not good else obs_text.replace(chr(10), ' ')[:150]}"
                         + ("" if good else f"  (expected {exp_text})"))
            out.append((phase, good))
            if label == "cluster.close" and phase == "first":
                break
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass
    return out


# ---- S0 ---------------------------------------------------------------------------------------------------------------
def find_public(cluster) -> dict:
    found: dict[str, object] = {}

    def is_collection(obj):
        return type(obj).__module__.startswith("nabedra_container_apps") and not callable(obj)

    def walk(obj, prefix, top=False):
        for name in dir(obj):
            if name.startswith("_"):
                continue
            try:
                attr = getattr(obj, name)
            except Exception:  # noqa: BLE001
                continue
            if callable(attr):
                found[("cluster." if top else prefix) + name] = attr
            elif is_collection(attr):
                walk(attr, f"{prefix}{name}." if not top else f"{name}.")

    walk(cluster, "", top=True)
    return found


def section_s0(table):
    say("== S0 introspection ==")
    c = new_client()
    found = find_public(c)
    c.close()
    expect(set(found) == set(table), f"S0 the {len(found)} public methods found by introspection equal the {len(table)} rows of the table "
           f"(missing from the table: {sorted(set(found) - set(table))}; rows without a method: {sorted(set(table) - set(found))})")
    say(f"S0 methods: {len(found)}: " + ", ".join(sorted(found)))


# ---- S1 ---------------------------------------------------------------------------------------------------------------
def section_s1(table):
    say("== S1 every row, first call and second call ==")
    n = 0
    for label, variants in table.items():
        for v in variants:
            run_variant(label, v, dict(R.LEGAL), state={"deployment": R.LEGAL["deployment"]})
            n += 1
    say(f"S1 {n} variants of {len(table)} methods, {len(ROWS)} calls")
    bad = [r for r in ROWS if r[6] != "ok"]
    expect(not bad, f"S1 all {len(ROWS)} calls (first and second call of {n} variants) have exactly the requests of the table ({len(bad)} differ)")


# ---- S2 ---------------------------------------------------------------------------------------------------------------
def section_s2():
    say("== S2 no answer from a cache ==")

    def status_override(req, n):
        if req.method == "GET" and req.path.endswith("/status") and req.path.startswith("/v3/apps/"):
            doc = json.loads(rec("app_status"))
            doc["desired_pods"] = [1, 3, 5][min(n, 2)]
            doc["revision"] += n
            return ok(jb(doc))

    def cluster_override(req, n):
        if req.path == "/v3/cluster/status":
            doc = json.loads(rec("cluster_status"))
            doc["revision"] += n * 7
            return ok(jb(doc))
        if req.method == "GET" and req.path == "/v3/apps/web":
            doc = json.loads(rec("app_get"))
            doc["version"] = doc.get("version", 1) + n * 3
            return ok(jb(doc))
        if req.method == "GET" and req.path == "/v3/apps":
            doc = json.loads(rec("apps_list"))
            if n:
                doc["items"] = doc["items"][:-1] or doc["items"]
            return ok(jb(doc))

    c = new_client()
    reset(override=status_override)
    a = c.apps.status("web")
    b = c.apps.status("web")
    cc = c.apps.status("web")
    reqs = [(r.method, r.path) for r in EP.log if r.path != "/v3/info"]
    expect(reqs == [("GET", "/v3/apps/web/status")] * 3, f"S2 apps.status three times in a row: {len(reqs)} status requests (1 each)")
    expect((a.desired_pods, b.desired_pods, cc.desired_pods) == (1, 3, 5), f"S2 apps.status returns the 1st, 2nd and 3rd scripted answer: desired pods {(a.desired_pods, b.desired_pods, cc.desired_pods)} (scripted 1, 3, 5)")
    reset(override=cluster_override)
    s1, s2 = c.status(), c.status()
    expect(s2.revision == s1.revision + 7, f"S2 cluster.status returns the new answer: revision {s1.revision} then {s2.revision}")
    g1, g2 = c.apps.get("web"), c.apps.get("web")
    expect(g2.version == g1.version + 3, f"S2 apps.get returns the new answer: version {g1.version} then {g2.version}")
    l1, l2 = c.apps.list(), c.apps.list()
    expect(len(l2) == max(1, len(l1) - 1) and len(l1) != len(l2), f"S2 apps.list returns the new answer: {len(l1)} apps then {len(l2)}")
    reqs = [(r.method, r.path) for r in EP.log if r.path != "/v3/info"]
    expect(len(reqs) == 6, f"S2 6 calls, 6 requests ({len(reqs)})")
    c.close()


# ---- S3 ---------------------------------------------------------------------------------------------------------------
def section_s3(table):
    say("== S3 legal ids arrive as one percent-encoded segment ==")
    cases = 0
    bad = []
    for label, variants in table.items():
        for v in variants:
            kinds = kinds_of(v)
            opaque = kinds & set(R.OPAQUE_KINDS)
            dns = kinds & set(R.DNS_KINDS)
            if opaque:
                for value in (R.COLON, R.COLON2):
                    ids = {**R.LEGAL, **{k: value for k in R.OPAQUE_KINDS}}
                    r = run_variant(label, v, ids, phases=("first",), note=f" (opaque id {value})")
                    cases += 1
                    bad += [(label, value) for _p, g in r if not g]
            if dns:
                for value in ("a", "a" * 63, "a-b", "web-1"):
                    ids = {**R.LEGAL, **{k: value for k in R.DNS_KINDS}}
                    r = run_variant(label, v, ids, phases=("first",), note=f" (id {value[:8]}{'...' if len(value) > 8 else ''}, {len(value)} characters)")
                    cases += 1
                    bad += [(label, value) for _p, g in r if not g]
    expect(not bad, f"S3 {cases} calls with ids that need no or one encoding (`a:b` as `a%3Ab`, `A.b_c-D:E` as `A.b_c-D%3AE`, DNS ids of 1, 3, 5, 63 characters): "
                    f"each exactly 1 request on the encoded path ({len(bad)} differ)")
    seen = collections.Counter()
    for label, variants in table.items():
        for v in variants:
            for k in kinds_of(v) & set(R.OPAQUE_KINDS):
                seen[(label, k)] += 1
    say(f"S3 opaque id parameters covered: {len(seen)} (method, kind) pairs: " + ", ".join(f"{a}:{k}" for (a, k) in sorted(seen)))


# ---- S4 ---------------------------------------------------------------------------------------------------------------
EXTRA_KINDS = {("cluster.deploy", "adopt"): {"volume"}}


def section_s4(table):
    say("== S4 ids the local rules refuse never reach the endpoint ==")
    params = 0
    cases = 0
    bad = []
    covered = collections.defaultdict(set)
    for label, variants in table.items():
        for v in variants:
            kinds = (kinds_of(v) | EXTRA_KINDS.get((label, v.name), set())) - {"cert", "deployment"}
            for k in sorted(kinds):
                covered[k].add(label)
                for value in BAD_IDS:
                    ids = {**R.LEGAL, k: value}
                    reset()
                    c = new_client()
                    exc = None
                    try:
                        v.call(c, ids)
                    except BaseException as e:  # noqa: BLE001
                        exc = e
                    c.close()
                    cases += 1
                    good = isinstance(exc, ValidationError) and not EP.log and EP.failed_connections == 0 and not EP.lookups
                    ROWS.append((label, v.name, f"S4 {k}={value!r}", "refuse", "ValidationError, 0 requests, 0 connections",
                                 f"{type(exc).__name__ if exc else 'returned'}, {len(EP.log)} requests, {EP.failed_connections} failed connections",
                                 "ok" if good else "FAIL", ""))
                    if not good:
                        bad.append((label, v.name, k, value, type(exc).__name__ if exc else "returned", len(EP.log)))
    for k, labels in sorted(covered.items()):
        say(f"S4 id kind {k}: {len(labels)} methods: {', '.join(sorted(labels))}")
    expect(not bad, f"S4 {cases} calls with the 6 refused values over {sum(len(v) for v in covered.values())} (kind, method) pairs: ValidationError, 0 requests, 0 connections, not even the handshake ({len(bad)} differ)")
    for b in bad[:25]:
        say(f"     differs: {b}")
    # the certificate id: no document states its rule
    say("-- certificate id (no document states its rule): ValidationError with 0 requests, or exactly 1 request with one encoded segment --")
    outcomes = {}
    for label, make in (("certificates.get", lambda c, x: c.certificates.get(x)), ("certificates.remove", lambda c, x: c.certificates.remove(x))):
        for value in BAD_IDS + ["a:b"]:
            reset()
            c = new_client()
            exc = None
            try:
                make(c, value)
            except BaseException as e:  # noqa: BLE001
                exc = e
            c.close()
            reqs = [r for r in EP.log if r.path != "/v3/info"]
            if isinstance(exc, ValidationError) and not EP.log:
                outcome, good = "ValidationError, 0 requests", True
            elif len(reqs) == 1:
                tail = reqs[0].path.split("/v3/certificates/", 1)[-1] if reqs[0].path.startswith("/v3/certificates/") else None
                good = tail == quote(value, safe="")
                outcome = f"1 request {reqs[0].method} {reqs[0].path}"
            else:
                outcome, good = f"{type(exc).__name__ if exc else 'returned'}, {len(EP.log)} requests", False
            outcomes[(label, value)] = outcome
            ROWS.append((label, "", f"S4 cert id {value!r}", "refuse-or-encode", "ValidationError and 0 requests, or 1 request with one encoded segment", outcome, "ok" if good else "FAIL", ""))
            expect(good, f"S4 {label}({value!r}): {outcome}")
    say("S4 the record's examples with no method left: `api->db/tcp` (connection id), `a b/c` as `a%20b%2Fc`, `a%41` as `a%2541`: "
        "every id parameter above refuses them, so none arrives encoded; only `a:b` as `a%3Ab` stays (S3)")


# ---- probes -----------------------------------------------------------------------------------------------------------
def section_probes():
    say("== probes (not gating) ==")
    for value in (".", ".."):
        reset()
        c = new_client()
        exc = None
        try:
            c.machines.get(value)
        except BaseException as e:  # noqa: BLE001
            exc = e
        c.close()
        say(f"probe machines.get({value!r}): {type(exc).__name__ if exc else 'returned'}; sent {[fmt(r) for r in EP.log if r.path != '/v3/info']}")


# ---- S5 ---------------------------------------------------------------------------------------------------------------
PKG = "nabedra_container_apps"


def read_all(obj, depth=0, seen=None, counter=None):
    """Reads every public non-callable attribute, recursively into the package's objects, lists, tuples and maps."""
    seen = seen if seen is not None else set()
    counter = counter if counter is not None else [0]
    if id(obj) in seen or depth > 6:
        return counter[0]
    seen.add(id(obj))
    if isinstance(obj, dict):
        for k, v in obj.items():
            counter[0] += 1
            read_all(v, depth + 1, seen, counter)
        return counter[0]
    if isinstance(obj, (list, tuple, set, frozenset)):
        for v in obj:
            read_all(v, depth + 1, seen, counter)
        return counter[0]
    if not type(obj).__module__.startswith(PKG):
        return counter[0]
    for name in dir(obj):
        if name.startswith("_"):
            continue
        attr = getattr(obj, name)
        if callable(attr):
            continue
        counter[0] += 1
        read_all(attr, depth + 1, seen, counter)
    return counter[0]


def section_s5():
    say("== S5 printing, comparing and reading result objects ==")
    objects: list = []
    seen_ids: set = set()
    for _label, result in RESULTS:
        items = list(result) if isinstance(result, (list, tuple)) else [result]
        for item in items:
            if type(item).__module__.startswith(PKG) and id(item) not in seen_ids:
                seen_ids.add(id(item))
                objects.append(item)
    classes = collections.Counter(type(o).__name__ for o in objects)
    reset()
    before = (len(EP.log), EP.failed_connections, len(EP.lookups))
    connects = [0]
    real_connect, real_cc, real_gai = socket.socket.connect, socket.create_connection, socket.getaddrinfo

    def counting_connect(self, *a, **k):
        connects[0] += 1
        return real_connect(self, *a, **k)

    def counting_cc(*a, **k):
        connects[0] += 1
        return real_cc(*a, **k)

    def counting_gai(*a, **k):
        connects[0] += 1
        return real_gai(*a, **k)

    socket.socket.connect, socket.create_connection, socket.getaddrinfo = counting_connect, counting_cc, counting_gai
    attrs = prints = compares = errors = 0
    try:
        for o in objects:
            try:
                r, s = repr(o), str(o)
                prints += 2
                assert o == o and not (o != o)  # noqa: PLR0124
                compares += 1
                try:
                    twin = copy.deepcopy(o)
                    assert twin == o
                    compares += 1
                except TypeError:
                    pass
                try:
                    hash(o)
                except TypeError:
                    pass
                attrs += read_all(o)
            except Exception as e:  # noqa: BLE001
                errors += 1
                WARN.append(f"S5 {type(o).__name__}: {type(e).__name__}: {str(e)[:100]}")
    finally:
        socket.socket.connect, socket.create_connection, socket.getaddrinfo = real_connect, real_cc, real_gai
    after = (len(EP.log), EP.failed_connections, len(EP.lookups))
    say(f"S5 {len(objects)} result objects of {len(classes)} classes: {dict(classes)}")
    expect(len(objects) >= 50, f"S5 at least 50 distinct result objects were returned by the scripted calls ({len(objects)})")
    expect(errors == 0, f"S5 {prints} prints, {compares} comparisons and {attrs} attribute reads of {len(objects)} objects without an exception ({errors} errors)")
    expect(before == after and connects[0] == 0, f"S5 0 requests, 0 failed connections, 0 lookups and 0 socket connects during them (log {before} -> {after}, connects {connects[0]})")


# ---- B ----------------------------------------------------------------------------------------------------------------
def section_b(table):
    say("== B beyond the record (not gating): a 404 is not retried; Deployment methods ==")
    n = bad = 0
    for label, variants in table.items():
        v = variants[0]
        if v.mode != "one":
            continue
        c = new_client()
        EP.clear()
        EP.on("*", "*", lambda req: error(404, "not_found", "scripted") if req.path != "/v3/info" else None)
        exc = None
        try:
            v.call(c, dict(R.LEGAL))
        except BaseException as e:  # noqa: BLE001
            exc = e
        c.close()
        non_hs = [r for r in EP.log if r.path != "/v3/info"]
        n += 1
        if len(non_hs) != 1:
            bad += 1
            say(f"note B {label}: {len(non_hs)} requests after a 404 ({type(exc).__name__ if exc else 'returned'})")
    expect(bad == 0, f"B {n} single-request methods answered with 404 after the handshake log 1 request each ({bad} differ)", gating=False)
    dep = R.build_deployment(nca, IMG)
    for label, variants in dep.items():
        for v in variants:
            run_variant(label, v, dict(R.LEGAL), state={"deployment": R.LEGAL["deployment"]})


def main() -> int:
    say(f"sdk {os.environ.get('NCA_SDK_SRC') or ROOT / 'sdk/python/src'}  python {sys.version.split()[0]}  load {open('/proc/loadavg').read().split()[:3]}")
    table = R.build(nca, IMG)
    section_s0(table)
    section_s1(table)
    section_s2()
    section_s3(table)
    section_s4(table)
    section_probes()
    section_s5()
    section_b(table)
    EP.stop()
    if OUT:
        with gzip.open(OUT / "table.tsv.gz", "wt") as f:
            f.write("method\tvariant\tphase\tmode\texpected\tobserved\tverdict\traised\n")
            for row in ROWS:
                f.write("\t".join(str(x).replace("\t", " ").replace("\n", " ") for x in row) + "\n")
    say(f"\n{len(ROWS)} table rows; {len(FAILS)} gating failures; {len(WARN)} notes")
    for w in WARN[:60]:
        say(f"  note: {w}")
    for f in FAILS[:60]:
        say(f"  FAIL: {f[:300]}")
    say("RESULT " + ("PASS" if not FAILS else "FAIL"))
    return 0 if not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
