#!/usr/bin/env python3
"""PYEDGE-004: invalid call arguments raise ValidationError before any request (Python SDK 1.2.2, admin API v3).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone

Scripted part, on a scripted HTTPS endpoint (shared/endpoint.py: test CA, answers from a script, logs every request).
The expectations below were written from the SPEC and PASS text of the record before the first run, not from the
SDK's validators. Reading of the 1.1 names (README of the backlog, "How a 1.1 record is read on 1.2.2"):
cron_id is a job id (`jobs.*`), `Connection.source` is the id of the app (or job) that declares `connects_to`,
a registry login is `PrivateImage(ref, credentials=Login(...))` (there is no registries.set: `/v3/registries` is
gone), `expected_revision` is `if_version`, the API prefix is `/v3`.

I. The invalid-value table (gating). Every value of every kind below is passed through every method listed for
   it. For each pair: the call raises ValidationError (isinstance of nca.errors.ValidationError), it does not
   return, and the endpoint's log holds 0 requests and 0 connections for the whole table (not even the
   `GET /v3/info` handshake). At least 6 values of each kind, at least 90 values, through at least 14 methods.
   Kinds, from the SPEC: app_id, cron_id, secret name, Connection.source: DNS label refused for `/`, `..`, `%`,
   a space, upper case, NUL, a newline, 64 characters, the empty string. Registry host with a scheme, userinfo or
   whitespace (a path in the host of an image reference cannot be told from the repository, see the note).
   Server-issued opaque ids (machine, pod, run, token, volume): empty, 256 characters, or a character outside
   [A-Za-z0-9._:-] (`a/b`, `%41`, a space, `?`, `#`, a control character, a non-ASCII letter). An int that is a
   bool. `limit`/`max_uses` below 1. A negative `tail`. `expected_revision` (`if_version`) and `revision` below 0.
   `timeout` and `expires_in` that are zero, negative, a bool, "5" or "5x". `labels` that are not strings to
   strings (`None` as a value is deletion on `machines.label`, docs/api/v3.md `nca machine label ID K=V|K-`, so
   `{"a": None}` is not tried on that one method). A `scope`, `role`, `stream` or `group_by` outside its enum.

II. Accepted values (gating). Each reaches the endpoint as exactly one request, with the exact raw target:
   * ids of 1, 63 characters (and `a-b`, `0`, `web-1`) as one path segment of `/v3/apps/<id>`, `/v3/jobs/<id>`,
     `/v3/secrets/<id>` and in the body of a deploy;
   * opaque ids `a:b` -> `a%3Ab`, `A.b_c-D:E` -> `A.b_c-D%3AE`, 255 characters unchanged, in the path (machine,
     run, token, volume) and in the query (`pod_id`);
   * the registry host `GHCR.IO` of an image reference arrives lower-cased: `GHCR.IO/acme/web:3` is sent as
     `ghcr.io/acme/web:3` (PrivateImage of an app, plain string of an app, PrivateImage of a job); the
     repository and the tag are not changed (`:Rel-3` stays).
   The connection id `api->db/tcp` is not an argument of any 1.2.2 method (the connections collection is gone,
   `connects_to` takes app ids): it is tried only through the private path encoder, as an auxiliary line that
   does not count.

III. Probes (not gating, printed): `.` and `..` as opaque ids, a positive number as `expires_in`, a bad id as a
   `connects_to` target.

Exit 0 when I and II hold.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import threading
import time
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, error, ok, use_sdk  # noqa: E402

nca = use_sdk()
ValidationError = nca.errors.ValidationError

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ap.add_argument("--watchdog", type=float, default=20.0)
ARGS = ap.parse_args()
OUT = Path(ARGS.out) if ARGS.out else None
LOG = open(OUT / "check.log", "w") if OUT else None
IMG = "nginx:1.27"
D1, D2 = date(2026, 12, 1), date(2026, 12, 2)


def say(text: str) -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


class X:
    """What a method gets: the endpoint and its client."""

    def __init__(self, ep: Endpoint):
        self.ep = ep
        self.c = nca.Cluster(ep.url, api_key=ep.api_key, timeout="10s")


def web(**kw):
    return nca.App("web", image=IMG, **kw)


def login():
    return nca.Login(username="bot", password=nca.Secret("registry-password"))


def job(jid="nightly", **kw):
    return nca.Job(jid, image=IMG, schedule="0 3 * * *", **kw)


def _stream(call):
    s = call()
    s.close()
    return s


# ---- the methods (1.2.2 names). Each takes the context and the bad value. ----------------------------------------
M = {
    # app_id
    "apps.get": lambda x, v: x.c.apps.get(v),
    "apps.remove": lambda x, v: x.c.apps.remove(v),
    "apps.status": lambda x, v: x.c.apps.status(v),
    "apps.metrics": lambda x, v: x.c.apps.metrics(v),
    "apps.pods": lambda x, v: x.c.apps.pods(v),
    "apps.sources": lambda x, v: x.c.apps.sources(v),
    "apps.history": lambda x, v: x.c.apps.history(v),
    "apps.start": lambda x, v: x.c.apps.start(v),
    "apps.stop": lambda x, v: x.c.apps.stop(v),
    "apps.restart": lambda x, v: x.c.apps.restart(v),
    "apps.logs": lambda x, v: _stream(lambda: x.c.apps.logs(v)),
    "apps.rollback": lambda x, v: x.c.apps.rollback(v, 1),
    "apps.set_max_runtime": lambda x, v: x.c.apps.set_max_runtime(v, "1h"),
    "apps.metrics_push": lambda x, v: x.c.apps.metrics_push(v, "queue_depth", 1.0),
    "volumes.list(app_id=)": lambda x, v: x.c.volumes.list(app_id=v),
    # cron_id (a job id)
    "jobs.get": lambda x, v: x.c.jobs.get(v),
    "jobs.run": lambda x, v: x.c.jobs.run(v),
    "jobs.remove": lambda x, v: x.c.jobs.remove(v),
    "jobs.pause": lambda x, v: x.c.jobs.pause(v),
    "jobs.resume": lambda x, v: x.c.jobs.resume(v),
    "jobs.runs.list(job_id)": lambda x, v: x.c.jobs.runs.list(v),
    # secret name
    "secrets.get": lambda x, v: x.c.secrets.get(v),
    "secrets.set(name)": lambda x, v: x.c.secrets.set(v, "value-1"),
    "secrets.remove": lambda x, v: x.c.secrets.remove(v),
    "deploy(App(env=Secret(name)))": lambda x, v: x.c.deploy(web(env={"K": nca.Secret(v)})),
    # Connection.source
    "deploy(App(id, connects_to))": lambda x, v: x.c.deploy(nca.App(v, image=IMG, connects_to=["db"])),
    "deploy(Job(id, connects_to))": lambda x, v: x.c.deploy(job(v, connects_to=["db"])),
    # registry host of an image reference
    "deploy(App(image=PrivateImage(ref)))": lambda x, v: x.c.deploy(
        nca.App("web", image=nca.PrivateImage(v, credentials=login()))),
    "deploy(Job(image=PrivateImage(ref)))": lambda x, v: x.c.deploy(
        nca.Job("nightly", image=nca.PrivateImage(v, credentials=login()), schedule="0 3 * * *")),
    "deploy(App(image=ref))": lambda x, v: x.c.deploy(nca.App("web", image=v)),
    # machine id
    "machines.get": lambda x, v: x.c.machines.get(v),
    "machines.drain_status": lambda x, v: x.c.machines.drain_status(v),
    "machines.metrics": lambda x, v: x.c.machines.metrics(v),
    "machines.pods": lambda x, v: x.c.machines.pods(v),
    "machines.label(id)": lambda x, v: x.c.machines.label(v, {"k": "v"}),
    "machines.drain(id)": lambda x, v: x.c.machines.drain(v),
    "machines.remove": lambda x, v: x.c.machines.remove(v),
    # pod id
    "apps.logs(pod_id=)": lambda x, v: _stream(lambda: x.c.apps.logs("web", pod_id=v)),
    "apps.metrics_push(pod_id=)": lambda x, v: x.c.apps.metrics_push("web", "queue_depth", 1.0, pod_id=v),
    # run id
    "jobs.runs.get": lambda x, v: x.c.jobs.runs.get(v),
    "jobs.runs.cancel": lambda x, v: x.c.jobs.runs.cancel(v),
    "jobs.runs.wait(run_id)": lambda x, v: x.c.jobs.runs.wait(v),
    "jobs.runs.logs(run_id)": lambda x, v: _stream(lambda: x.c.jobs.runs.logs(v)),
    # token id
    "tokens.revoke": lambda x, v: x.c.tokens.revoke(v),
    # volume id
    "volumes.get": lambda x, v: x.c.volumes.get(v),
    "volumes.remove": lambda x, v: x.c.volumes.remove(v),
    "volumes.done": lambda x, v: x.c.volumes.done(v),
    "volumes.failed": lambda x, v: x.c.volumes.failed(v, "disk gone"),
    "deploy(adopt=[volume])": lambda x, v: x.c.deploy(web(), adopt=[v]),
    # integers
    "apps.history(limit=)": lambda x, v: x.c.apps.history("web", limit=v),
    "jobs.runs.list(limit=)": lambda x, v: x.c.jobs.runs.list(limit=v),
    "webhooks.deliveries(limit=)": lambda x, v: x.c.webhooks.deliveries("hook", limit=v),
    "apps.logs(tail=)": lambda x, v: _stream(lambda: x.c.apps.logs("web", tail=v)),
    "jobs.runs.logs(tail=)": lambda x, v: _stream(lambda: x.c.jobs.runs.logs("run-1", tail=v)),
    "jobs.runs.logs(attempt=)": lambda x, v: _stream(lambda: x.c.jobs.runs.logs("run-1", attempt=v)),
    "apps.rollback(revision=)": lambda x, v: x.c.apps.rollback("web", v),
    "apps.rollback(if_version=)": lambda x, v: x.c.apps.rollback("web", 1, if_version=v),
    "apps.remove(if_version=)": lambda x, v: x.c.apps.remove("web", if_version=v),
    "jobs.remove(if_version=)": lambda x, v: x.c.jobs.remove("nightly", if_version=v),
    "webhooks.remove(if_version=)": lambda x, v: x.c.webhooks.remove("hook", if_version=v),
    "prices.remove(if_version=)": lambda x, v: x.c.prices.remove(if_version=v),
    "machines.invite(max_uses=)": lambda x, v: x.c.machines.invite(max_uses=v),
    # durations
    "Cluster(timeout=)": lambda x, v: nca.Cluster(x.ep.url, api_key=x.ep.api_key, timeout=v),
    "jobs.runs.wait(timeout=)": lambda x, v: x.c.jobs.runs.wait("run-1", timeout=v),
    "machines.drain(timeout=)": lambda x, v: x.c.machines.drain("m1", timeout=v),
    "deploy(Job(timeout=))": lambda x, v: x.c.deploy(job(timeout=v)),
    "machines.invite(expires_in=)": lambda x, v: x.c.machines.invite(expires_in=v),
    "tokens.create(expires_in=)": lambda x, v: x.c.tokens.create(scope="admin", expires_in=v),
    # labels
    "apps.list(labels=)": lambda x, v: x.c.apps.list(labels=v),
    "machines.list(labels=)": lambda x, v: x.c.machines.list(labels=v),
    "machines.invite(labels=)": lambda x, v: x.c.machines.invite(labels=v),
    "machines.label(labels)": lambda x, v: x.c.machines.label("m1", v),
    "usage.query(labels=)": lambda x, v: x.c.usage.query(D1, D2, labels=v),
    "usage.costs(labels=)": lambda x, v: x.c.usage.costs(D1, D2, labels=v),
    "deploy(App(labels=))": lambda x, v: x.c.deploy(web(labels=v)),
    "deploy(Job(labels=))": lambda x, v: x.c.deploy(job(labels=v)),
    # enums
    "tokens.create(scope=)": lambda x, v: x.c.tokens.create(scope=v),
    "machines.invite(role=)": lambda x, v: x.c.machines.invite(role=v),
    "apps.logs(stream=)": lambda x, v: _stream(lambda: x.c.apps.logs("web", stream=v)),
    "usage.query(group_by=)": lambda x, v: x.c.usage.query(D1, D2, group_by=v),
    "usage.costs(group_by=)": lambda x, v: x.c.usage.costs(D1, D2, group_by=v),
}

# ---- the values, from the SPEC --------------------------------------------------------------------------------
DNS_BAD = [("slash", "a/b"), ("dot-dot", ".."), ("dot-dot inside", "a..b"), ("percent", "a%41"), ("space", "a b"),
           ("upper case", "Web"), ("NUL", "a\x00b"), ("newline", "a\nb"), ("64 characters", "a" * 64), ("empty", "")]
OPAQUE_BAD = [("empty", ""), ("256 characters", "a" * 256), ("slash", "a/b"), ("percent", "%41"), ("encoded slash", "%2F"),
              ("space", "a b"), ("question mark", "a?b"), ("hash", "a#b"), ("NUL", "a\x00b"), ("control 0x01", "a\x01b"),
              ("newline", "a\nb"), ("DEL", "a\x7fb"), ("e acute", "é"), ("sharp s", "ß"), ("CJK", "名前"),
              ("tab", "a\tb")]
HOST_BAD = [("https scheme", "https://ghcr.io/acme/web:3"), ("http scheme", "http://ghcr.io/acme/web:3"),
            ("oci scheme", "oci://ghcr.io/acme/web:3"), ("userinfo", "user@ghcr.io/acme/web:3"),
            ("userinfo with password", "user:pw@ghcr.io/acme/web:3"), ("empty userinfo", "@ghcr.io/acme/web:3"),
            ("space in host", "ghcr.io /acme/web:3"), ("tab in host", "ghcr.io\t/acme/web:3"),
            ("leading space", " ghcr.io/acme/web:3"), ("newline in host", "ghcr.io\n/acme/web:3"),
            ("no-break space", "ghcr.io\u00a0/acme/web:3"), ("empty path segment", "ghcr.io//acme/web:3")]
BOOLS = [("True", True), ("False", False)]
BELOW1 = [("0", 0), ("-1", -1), ("-2", -2), ("-100", -100), ("-2**31", -(2 ** 31)), ("-2**63", -(2 ** 63))]
NEG = BELOW1[1:] + [("-10", -10)]
DURATION_BAD = [("0", 0), ("0.0", 0.0), ("-1", -1), ("-0.5", -0.5), ("True", True), ("False", False), ("'5'", "5"),
                ("'5x'", "5x"), ("'0s'", "0s"), ("'0ms'", "0ms"), ("'-1s'", "-1s"), ("''", "")]
LABELS_BAD = [("int value", {"a": 1}), ("None value", {"a": None}), ("int key", {1: "a"}), ("float value", {"a": 1.5}),
              ("bytes value", {"a": b"x"}), ("list value", {"a": ["x"]}), ("None key", {None: "x"}),
              ("bool value", {"a": True}), ("dict value", {"a": {"b": "c"}}), ("a string", "a=b"),
              ("a list", ["a=b"]), ("an int", 5)]
SCOPE_BAD = [("root", "root"), ("ADMIN", "ADMIN"), ("empty", ""), ("join-as-worker", "join-as-worker"),
             ("join-as-controller", "join-as-controller"), ("write", "write"), ("admin plus space", "admin "),
             ("int", 1), ("None", None)]
ROLE_BAD = [("admin", "admin"), ("Worker", "Worker"), ("empty", ""), ("controller plus space", "controller "),
            ("leader", "leader"), ("voter", "voter"), ("None", None), ("int", 1)]
STREAM_BAD = [("stdin", "stdin"), ("STDOUT", "STDOUT"), ("empty", ""), ("out", "out"), ("both", "both"),
              ("None", None), ("int", 1)]
GROUP_BAD = [("bogus", ["bogus"]), ("APP_ID", ["APP_ID"]), ("empty key", [""]), ("app", ["app"]),
             ("valid then bogus", ["app_id", "bogus"]), ("label: without key", ["label:"]), ("machine", ["machine"]),
             ("None key", [None]), ("user", ["user"])]

# kind -> list of groups (parameter, values, methods)
KINDS = {
    "app_id": [("app_id", DNS_BAD, ["apps.get", "apps.remove", "apps.status", "apps.metrics", "apps.pods", "apps.sources",
                                    "apps.history", "apps.start", "apps.stop", "apps.restart", "apps.logs",
                                    "apps.rollback", "apps.set_max_runtime", "apps.metrics_push",
                                    "volumes.list(app_id=)"])],
    "cron_id (job id)": [("job_id", DNS_BAD, ["jobs.get", "jobs.run", "jobs.remove", "jobs.pause", "jobs.resume",
                                              "jobs.runs.list(job_id)"])],
    "secret name": [("name", DNS_BAD, ["secrets.get", "secrets.set(name)", "secrets.remove",
                                       "deploy(App(env=Secret(name)))"])],
    "Connection.source": [("source", DNS_BAD, ["deploy(App(id, connects_to))", "deploy(Job(id, connects_to))"])],
    "registry host": [("image ref", HOST_BAD, ["deploy(App(image=PrivateImage(ref)))",
                                               "deploy(Job(image=PrivateImage(ref)))", "deploy(App(image=ref))"])],
    "opaque machine id": [("machine_id", OPAQUE_BAD, ["machines.get", "machines.drain_status", "machines.metrics",
                                                      "machines.pods", "machines.label(id)", "machines.drain(id)",
                                                      "machines.remove"])],
    "opaque pod id": [("pod_id", OPAQUE_BAD, ["apps.logs(pod_id=)", "apps.metrics_push(pod_id=)"])],
    "opaque run id": [("run_id", OPAQUE_BAD, ["jobs.runs.get", "jobs.runs.cancel", "jobs.runs.wait(run_id)",
                                              "jobs.runs.logs(run_id)"])],
    "opaque token id": [("token_id", OPAQUE_BAD, ["tokens.revoke"])],
    "opaque volume id": [("volume_id", OPAQUE_BAD, ["volumes.get", "volumes.remove", "volumes.done", "volumes.failed",
                                                    "deploy(adopt=[volume])"])],
    "int that is a bool": [
        ("limit", BOOLS, ["apps.history(limit=)", "jobs.runs.list(limit=)", "webhooks.deliveries(limit=)"]),
        ("tail", BOOLS, ["apps.logs(tail=)", "jobs.runs.logs(tail=)"]),
        ("attempt", BOOLS, ["jobs.runs.logs(attempt=)"]),
        ("revision", BOOLS, ["apps.rollback(revision=)"]),
        ("if_version", BOOLS, ["apps.rollback(if_version=)", "apps.remove(if_version=)", "jobs.remove(if_version=)",
                               "webhooks.remove(if_version=)", "prices.remove(if_version=)"]),
        ("max_uses", BOOLS, ["machines.invite(max_uses=)"])],
    "limit or max_uses below 1": [
        ("limit", BELOW1, ["apps.history(limit=)", "jobs.runs.list(limit=)", "webhooks.deliveries(limit=)"]),
        ("max_uses", BELOW1, ["machines.invite(max_uses=)"])],
    "negative tail": [("tail", NEG, ["apps.logs(tail=)", "jobs.runs.logs(tail=)"])],
    "revision or expected_revision below 0": [
        ("revision", NEG, ["apps.rollback(revision=)"]),
        ("if_version", NEG, ["apps.rollback(if_version=)", "apps.remove(if_version=)", "jobs.remove(if_version=)",
                             "webhooks.remove(if_version=)", "prices.remove(if_version=)"])],
    "timeout": [("timeout", DURATION_BAD, ["Cluster(timeout=)", "jobs.runs.wait(timeout=)", "machines.drain(timeout=)",
                                           "deploy(Job(timeout=))"])],
    "expires_in": [("expires_in", DURATION_BAD, ["machines.invite(expires_in=)", "tokens.create(expires_in=)"])],
    "labels": [("labels", LABELS_BAD, ["apps.list(labels=)", "machines.list(labels=)", "machines.invite(labels=)",
                                       "machines.label(labels)", "usage.query(labels=)", "usage.costs(labels=)",
                                       "deploy(App(labels=))", "deploy(Job(labels=))"])],
    "scope": [("scope", SCOPE_BAD, ["tokens.create(scope=)"])],
    "role": [("role", ROLE_BAD, ["machines.invite(role=)"])],
    "stream": [("stream", STREAM_BAD, ["apps.logs(stream=)"])],
    "group_by": [("group_by", GROUP_BAD, ["usage.query(group_by=)", "usage.costs(group_by=)"])],
}
# a value not tried on one method, with the reason (docs/api/v3.md: a label is deleted with `K-`)
EXEMPT = {("machines.label(labels)", "None value")}


def shown(value, limit=34) -> str:
    text = repr(value)
    return text if len(text) <= limit else f"{text[:limit - 12]}...({len(text)} chars)"


def run_one(x: X, name: str, value) -> dict:
    """Runs one call in a thread under the watchdog; returns what happened."""
    box: dict = {}

    def work():
        try:
            box["value"] = M[name](x, value)
        except BaseException as exc:  # noqa: BLE001
            box["exc"] = exc

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(ARGS.watchdog)
    if thread.is_alive():
        return {"outcome": "HANG", "exc": None}
    exc = box.get("exc")
    return {"outcome": "returned" if exc is None else type(exc).__name__, "exc": exc}


def tree_hash() -> str:
    pkg = Path(nca.__file__).resolve().parent
    h = hashlib.sha256()
    for path in sorted(pkg.rglob("*.py")):
        h.update(str(path.relative_to(pkg)).encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, passed: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(passed), str(detail)))
    say(f"{'ok  ' if passed else 'FAIL'} {name}" + (f"  [{detail}]" if str(detail) else ""))
    return bool(passed)


def part_one() -> None:
    say("== I. the invalid-value table")
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    rows: list[str] = ["kind\tparameter\tvalue\tmethod\toutcome\tpath\trequest_id\tmessage"]
    failures: list[str] = []
    per_kind: dict[str, set] = {}
    methods_used: set[str] = set()
    cases = 0
    try:
        x = X(ep)
        for kind, groups in KINDS.items():
            for param, values, methods in groups:
                for label, value in values:
                    per_kind.setdefault(kind, set()).add((param, label))
                    for name in methods:
                        if (name, label) in EXEMPT:
                            continue
                        cases += 1
                        methods_used.add(name)
                        before = len(ep.log) + ep.failed_connections
                        result = run_one(x, name, value)
                        after = len(ep.log) + ep.failed_connections
                        exc = result["exc"]
                        good = isinstance(exc, ValidationError) and after == before
                        why = ""
                        if not isinstance(exc, ValidationError):
                            why = f"outcome {result['outcome']}"
                        if after != before:
                            why += f"{'; ' if why else ''}{after - before} request(s) or connection(s) reached the endpoint"
                        rows.append("\t".join([kind, param, f"{label}={shown(value)}".replace("\t", "\\t").replace("\n", "\\n"),
                                               name, result["outcome"], str(getattr(exc, "path", "") or ""),
                                               str(getattr(exc, "request_id", "") or ""),
                                               str(exc).replace("\n", "\\n").replace("\x00", "\\0")[:90] if exc else ""]))
                        if not good:
                            failures.append(f"{kind} / {name} / {label}: {why}")
        total_values = sum(len(v) for v in per_kind.values())
        say(f"{cases} cases = {total_values} values of {len(per_kind)} kinds through {len(methods_used)} methods")
        for kind, values in per_kind.items():
            say(f"  {kind}: {len(values)} values")
        check("I: every case raised ValidationError and sent nothing", not failures,
              f"{cases - len(failures)} of {cases} cases ok")
        for line in failures[:40]:
            say(f"  FAIL {line}")
        if len(failures) > 40:
            say(f"  ... and {len(failures) - 40} more (table.tsv)")
        check("I: the endpoint's log holds 0 requests and 0 connections after the table",
              len(ep.log) == 0 and ep.failed_connections == 0, f"{len(ep.log)} requests, {ep.failed_connections} failed connections")
        check("I: at least 6 values of each kind", all(len(v) >= 6 for v in per_kind.values()),
              min(len(v) for v in per_kind.values()))
        check("I: at least 90 values through at least 14 methods", total_values >= 90 and len(methods_used) >= 14,
              f"{total_values} values, {len(methods_used)} methods")
        # the endpoint does log what the SDK sends (so 0 means 0)
        ep.on("GET", "/v3/apps/*", error(404, "not_found", "no such app"))
        outcome = run_one(x, "apps.get", "web")["outcome"]
        check("I: the same endpoint logs a valid call (so the 0 above is meaningful)",
              [(r.method, r.path) for r in ep.log] == [("GET", "/v3/info"), ("GET", "/v3/apps/web")] and outcome == "NotFoundError",
              f"{[(r.method, r.path) for r in ep.log]} {outcome}")
    finally:
        ep.stop()
    if OUT:
        (OUT / "table.tsv").write_text("\n".join(rows) + "\n", encoding="utf-8")


DEPLOYMENT = {"id": "d-1", "kind": "app", "resource_id": "web", "app_id": "web", "revision": 3, "action": "created",
              "changes": []}


def once(ep: Endpoint, name: str, call, method: str, target: str, expect_cls=None) -> object:
    """Runs a call that must reach the endpoint once: one request after the handshake, with this raw target."""
    ep.clear()
    ep.on("POST", "/v3/deploy", ok(DEPLOYMENT))
    x = X(ep)
    box: dict = {}
    try:
        call(x)
    except BaseException as exc:  # noqa: BLE001
        box["exc"] = exc
    seen = [r for r in ep.log if r.path != "/v3/info"]
    exc = box.get("exc")
    good = (len(seen) == 1 and seen[0].method == method and seen[0].target == target
            and not isinstance(exc, ValidationError))
    check(f"II: {name}", good, f"{[(r.method, r.target) for r in seen]} outcome {type(exc).__name__ if exc else 'returned'}"
          if not good else f"{method} {target if len(target) < 90 else target[:60] + '...'}")
    return seen[0] if seen else None


def part_two() -> None:
    say("== II. accepted values")
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    try:
        # ids as one path segment
        for ident in ("a", "0", "a-b", "a" * 63, "0" + "-" * 61 + "9", "web-1"):
            once(ep, f"apps.get({len(ident)}-char id {ident[:6]!r})", lambda x, i=ident: x.c.apps.get(i), "GET", f"/v3/apps/{ident}")
        a63 = "a" * 63
        once(ep, "63-char app id: apps.status", lambda x: x.c.apps.status(a63), "GET", f"/v3/apps/{a63}/status")
        once(ep, "63-char app id: apps.stop", lambda x: x.c.apps.stop(a63), "POST", f"/v3/apps/{a63}:stop")
        once(ep, "63-char job id: jobs.get", lambda x: x.c.jobs.get(a63), "GET", f"/v3/jobs/{a63}")
        once(ep, "63-char job id: jobs.run", lambda x: x.c.jobs.run(a63), "POST", f"/v3/jobs/{a63}/runs")
        once(ep, "63-char secret name: secrets.get", lambda x: x.c.secrets.get(a63), "GET", f"/v3/secrets/{a63}")
        once(ep, "63-char secret name: secrets.set", lambda x: x.c.secrets.set(a63, "value-1"), "PUT", f"/v3/secrets/{a63}")
        req = once(ep, "63-char app id: deploy(App(id))", lambda x: x.c.deploy(nca.App(a63, image=IMG)), "POST", "/v3/deploy")
        check("II: the deploy body carries the 63-char id as given",
              req is not None and req.json()["resources"][0]["spec"]["id"] == a63, "")
        # opaque ids
        for raw_id, enc in (("a:b", "a%3Ab"), ("A.b_c-D:E", "A.b_c-D%3AE"), ("A" * 255, "A" * 255), ("0", "0"), ("m-1", "m-1"),
                            ("a_b.c", "a_b.c")):
            tag = raw_id if len(raw_id) < 12 else f"{len(raw_id)} chars"
            once(ep, f"machines.get({tag!r}) -> segment {enc[:14]}", lambda x, i=raw_id: x.c.machines.get(i), "GET", f"/v3/machines/{enc}")
        once(ep, "jobs.runs.get('a:b') -> a%3Ab", lambda x: x.c.jobs.runs.get("a:b"), "GET", "/v3/runs/a%3Ab")
        once(ep, "jobs.runs.cancel('a:b') -> a%3Ab:cancel", lambda x: x.c.jobs.runs.cancel("a:b"), "POST", "/v3/runs/a%3Ab:cancel")
        once(ep, "tokens.revoke('a:b') -> a%3Ab", lambda x: x.c.tokens.revoke("a:b"), "DELETE", "/v3/tokens/a%3Ab")
        once(ep, "volumes.get('a:b') -> a%3Ab", lambda x: x.c.volumes.get("a:b"), "GET", "/v3/volumes/a%3Ab")
        once(ep, "volumes.done('a:b') -> a%3Ab:done", lambda x: x.c.volumes.done("a:b"), "POST", "/v3/volumes/a%3Ab:done")
        once(ep, "apps.logs(pod_id='a:b') -> query pod_id=a%3Ab",
             lambda x: _stream(lambda: x.c.apps.logs("web", pod_id="a:b")), "GET", "/v3/apps/web/logs?pod_id=a%3Ab")
        # the registry host
        for name, build in (
            ("App(image=PrivateImage('GHCR.IO/acme/web:3'))", lambda: nca.App("web", image=nca.PrivateImage("GHCR.IO/acme/web:3", credentials=login()))),
            ("App(image='GHCR.IO/acme/web:3')", lambda: nca.App("web", image="GHCR.IO/acme/web:3")),
            ("Job(image=PrivateImage('GHCR.IO/acme/web:3'))", lambda: nca.Job("nightly", image=nca.PrivateImage("GHCR.IO/acme/web:3", credentials=login()), schedule="0 3 * * *")),
            ("App(image=PrivateImage('Ghcr.Io:5000/acme/web:Rel-3'))", lambda: nca.App("web", image=nca.PrivateImage("Ghcr.Io:5000/acme/web:Rel-3", credentials=login()))),
        ):
            want = "ghcr.io:5000/acme/web:Rel-3" if "Rel-3" in name else "ghcr.io/acme/web:3"
            req = once(ep, f"deploy({name}) is accepted and sent", lambda x, b=build: x.c.deploy(b()), "POST", "/v3/deploy")
            if req is not None:
                image = req.json()["resources"][0]["spec"]["image"]
                got = image["ref"] if isinstance(image, dict) else image
                check(f"II: {name} arrives with the host lower-cased as {want!r}", got == want, f"sent {got!r}")
    finally:
        ep.stop()


def part_three() -> None:
    say("== III. probes (not counted)")
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    try:
        x = X(ep)
        for opaque in (".", ".."):
            ep.clear()
            res = run_one(x, "machines.get", opaque)
            say(f"probe: machines.get({opaque!r}) -> {res['outcome']}; reached the endpoint as "
                f"{[(r.method, r.target) for r in ep.log if r.path != '/v3/info'] or [(r.method, r.target) for r in ep.log]}")
        for name in ("machines.invite(expires_in=)", "tokens.create(expires_in=)"):
            ep.clear()
            res = run_one(x, name, 5)
            say(f"probe: {name} with the number 5 -> {res['outcome']}; requests "
                f"{[(r.method, r.target) for r in ep.log if r.path != '/v3/info']}")
        refused = 0
        for label, value in DNS_BAD:
            try:
                nca.App("web", image=IMG, connects_to=[value])
            except ValidationError:
                refused += 1
        say(f"probe: App(connects_to=[bad id]) with the {len(DNS_BAD)} bad DNS values: {refused} refused at construction")
        # the connection id of 1.1, through the private path encoder (auxiliary: not a public method)
        from nabedra_container_apps._transport import seg  # noqa: PLC0415
        ep.clear()
        try:
            x.c._transport.request("GET", "/v3/apps/" + seg("api->db/tcp"))
        except nca.errors.ContainerAppsError:
            pass
        say(f"aux: the private encoder sends 'api->db/tcp' as {[r.target for r in ep.log if r.path != '/v3/info']} "
            f"(seg() gives {seg('api->db/tcp')!r}); no public 1.2.2 method takes a connection id")
    finally:
        ep.stop()


def main() -> int:
    say(f"sdk {nca.__version__} from {Path(nca.__file__).resolve().parent} tree sha256 {tree_hash()}")
    say(f"python {sys.version.split()[0]}  uptime {os.popen('uptime').read().strip()}")
    t0 = time.monotonic()
    part_one()
    part_two()
    part_three()
    failed = [c for c in CHECKS if not c[1]]
    say(f"uptime at the end {os.popen('uptime').read().strip()}  wall {time.monotonic() - t0:.1f} s")
    say(f"{'PASS' if not failed else 'FAIL'}: {len(failed)} of {len(CHECKS)} checks failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
