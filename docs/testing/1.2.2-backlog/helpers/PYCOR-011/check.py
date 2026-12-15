#!/usr/bin/env python3
"""PYCOR-011: history and rollback per app from Python (Python SDK, 1.2.2).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 check.py [--sdk SRC] [--out DIR] [--part scripted|live|all]

SDK under test: ``--sdk``, else $NCA_SDK_SRC, else ``sdk/python/src`` of this clone. The same command runs the
negative control: ``--sdk`` points at a mutated copy of the package outside the clone.

Reading table (README of this directory's parent): ``apps.history(app_id, limit=None)`` is unchanged;
``apps.rollback(app_id, revision, expected_revision=None)`` is ``apps.rollback(app_id, revision, *, if_version=None)``
(``If-Match`` carries the app's own ``version``, no longer the cluster revision).

Part 1, scripted HTTPS endpoint (``shared/endpoint.py``): a request log of everything the SDK sends.
  history: reads only, ``limit`` as given, the server's order, ``created_at`` timezone-aware UTC, paging.
  rollback: one POST with and without ``if_version``; the answer's revision (40) is the Deployment's.
Part 2, live cluster of ``~/nca123/bin/live`` (Docker machines): 5 distinct revisions R1..R5 of an app and 1
revision of another app; history and ``limit``; rollback to R2; not found cases; the running container.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[4]
sys.path.insert(0, str(HERE.parent / "shared"))

ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC") or str(ROOT / "sdk" / "python" / "src"))
ap.add_argument("--out", default=None)
ap.add_argument("--part", choices=("scripted", "live", "all"), default="all")
ARGS = ap.parse_args()
os.environ["NCA_SDK_SRC"] = ARGS.sdk
from endpoint import Endpoint, error, ok, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors
PKG = os.path.dirname(os.path.realpath(nca.__file__))
OUT = ARGS.out
CHECKS: list[tuple[str, bool, str]] = []
LOG = open(os.path.join(OUT, "run.log"), "w") if OUT and os.path.isdir(OUT) else None
REQLOG = open(os.path.join(OUT, "requests.jsonl"), "w") if OUT and os.path.isdir(OUT) else None


def say(head: str, /, **data: object) -> None:
    line = f"{head} " + json.dumps(data, sort_keys=True, default=str)
    print(line, flush=True)
    if LOG:
        LOG.write(line + "\n")
        LOG.flush()


def check(name: str, passed: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(passed), str(detail)))
    say("CHECK", name=name, ok=bool(passed), detail=detail)
    return bool(passed)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def tree_hash() -> str:
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(PKG):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                h.update(os.path.relpath(path, PKG).encode() + b"\0")
                with open(path, "rb") as fh:
                    h.update(fh.read() + b"\0")
    return h.hexdigest()


# ── part 1: the scripted endpoint ──────────────────────────────────────────────────────────────────

EPOCH = datetime.datetime(1970, 1, 1, tzinfo=datetime.timezone.utc)
SHOWN = ("content-type", "if-match", "idempotency-key", "x-nca-api-version")


def api(ep: Endpoint) -> list:
    """Every request except the one handshake (``GET /v3/info``)."""
    return [r for r in ep.log if r.path != "/v3/info"]


def handshakes(ep: Endpoint) -> int:
    return len([r for r in ep.log if r.path == "/v3/info"])


def record(case: str, ep: Endpoint) -> None:
    if not REQLOG:
        return
    for r in ep.log:
        headers = {k.lower(): v for k, v in r.headers if k.lower() in SHOWN}
        REQLOG.write(json.dumps({"case": case, "method": r.method, "target": r.target, "headers": headers,
                                 "body": r.body.decode("utf-8", "replace")}, sort_keys=True) + "\n")


def rev_json(i: int, app: str, ms: int) -> dict:
    return {"id": i, "kind": "app", "resource_id": app, "created_at": ms,
            "spec": {"id": app, "image": f"registry.test/{app}:v{i}", "port": 8080,
                     "env": {"REV": str(i), "TOKEN": {"secret": "tok"}}, "labels": {"n": str(i)}},
            "resolved_images": {f"registry.test/{app}:v{i}": f"registry.test/{app}@sha256:{i:064x}"}}


def deployment_json(rev: int, app: str, action: str = "updated") -> dict:
    return {"id": f"d-{1000 + rev}", "kind": "app", "resource_id": app, "app_id": app, "revision": rev,
            "action": action,
            "changes": [{"action": "update", "kind": "app", "resource_id": app, "requires_rollout": True,
                         "diff": {"image": {"before": "a", "after": "b"}}}]}


def pager(items: list, cap: int, seen: list):
    """A server that pages honestly: default page 100 (``limit`` absent), at most ``cap`` per page, opaque tokens."""
    def answer(request):
        q = parse_qs(request.query, keep_blank_values=True)
        seen.append({"limit": q.get("limit"), "page_token": q.get("page_token")})
        size = min(int(q["limit"][0]) if "limit" in q else 100, 1000, cap)
        start = int(q["page_token"][0].split("-")[1]) if "page_token" in q else 0
        end = min(start + size, len(items))
        token = f"tok-{end}-{hashlib.sha256(str(end).encode()).hexdigest()[:8]}" if end < len(items) else None
        return ok({"items": items[start:end], "next_page_token": token})
    return answer


def scripted() -> None:
    say("PART", part="scripted", load=load())
    with Endpoint(names=["cluster.example.com"]) as ep:
        def client():
            return nca.Cluster(ep.url, api_key=ep.api_key, timeout="10s")

        # ── history: the answer, in the server's order ─────────────────────────────────────────
        ids = [17, 40, 9, 33, 12]  # the server's order, deliberately not sorted
        times = [1_765_000_000_123, 1_000_000_000_001, 1_765_000_000_999, 1_700_000_000_000, 1_234_567_890_007]
        wire = [rev_json(i, "web", t) for i, t in zip(ids, times)]
        ep.clear()
        ep.on("GET", "/v3/apps/web/history", ok({"items": wire, "next_page_token": None}))
        with client() as c:
            got = c.apps.history("web")
        record("history/order", ep)
        check("H1 history returns one Revision per answer item, in the answer's order (ids 17 40 9 33 12)",
              [r.id for r in got] == ids and len(got) == 5, [r.id for r in got])
        check("H2 every field of every Revision is the answer's (id, kind, resource_id, spec, resolved_images)",
              all(r.id == w["id"] and r.kind == w["kind"] and r.resource_id == w["resource_id"]
                  and r.spec == w["spec"] and r.resolved_images == w["resolved_images"] for r, w in zip(got, wire)),
              "5 revisions")
        check("H3 created_at is timezone-aware UTC and exact to the millisecond for all 5 values",
              all(r.created_at.tzinfo is not None and r.created_at.utcoffset() == datetime.timedelta(0)
                  and r.created_at == EPOCH + datetime.timedelta(milliseconds=w["created_at"])
                  for r, w in zip(got, wire)), [r.created_at.isoformat() for r in got])
        reqs = api(ep)
        check("H4 history sends exactly 1 request, a GET of /v3/apps/web/history, with no body, no limit, no Idempotency-Key, no If-Match",
              len(reqs) == 1 and reqs[0].method == "GET" and reqs[0].target == "/v3/apps/web/history"
              and reqs[0].body == b"" and reqs[0].header("idempotency-key") is None and reqs[0].header("if-match") is None,
              [(r.method, r.target) for r in reqs])
        check("H5 one handshake GET /v3/info and nothing else on the connection", handshakes(ep) == 1 and len(ep.log) == 2, len(ep.log))

        # empty and not found
        ep.clear()
        ep.on("GET", "/v3/apps/web/history", ok({"items": [], "next_page_token": None}))
        with client() as c:
            empty = c.apps.history("web")
        check("H6 an empty answer gives an empty list", empty == [], empty)
        ep.clear()
        ep.on("GET", "/v3/apps/web/history", error(404, "not_found", "app web not found"))
        with client() as c:
            try:
                c.apps.history("web")
                caught = None
            except errors.ContainerAppsError as exc:
                caught = type(exc).__name__
        check("H7 a 404 not_found answer raises NotFoundError after 1 request", caught == "NotFoundError" and len(api(ep)) == 1,
              (caught, len(api(ep))))

        # ── history: paging and limit ───────────────────────────────────────────────────────────
        items = [rev_json(250 - k, "web", 1_700_000_000_000 + k * 1000) for k in range(250)]  # newest first
        for cap, total, label in ((100, 250, "server pages of 100 (250 revisions)"), (2, 7, "server pages of 2 (7 revisions)")):
            data = items[:total]
            for limit in (None, 1, 3, 5, 100, 150, 1000):
                seen: list = []
                ep.clear()
                ep.on("GET", "/v3/apps/web/history", pager(data, cap, seen))
                with client() as c:
                    got = c.apps.history("web", limit=limit)
                want = len(data) if limit is None else min(limit, len(data))
                n_req = len(api(ep))
                sent = [s["limit"] for s in seen]
                expect_sent = [None if limit is None else [str(limit)]] * n_req
                pages = [s["page_token"] is not None for s in seen]
                record(f"history/paging cap {cap} limit {limit}", ep)
                good = (len(got) == want and [r.id for r in got] == [w["id"] for w in data[:want]]
                        and all(r.method == "GET" for r in api(ep)) and sent == expect_sent
                        and pages == [False] + [True] * (n_req - 1))
                check(f"H8 {label}, limit={limit}: {want} revisions in the server's order, every request a GET with limit as given, "
                      f"page_token only after the first page", good, f"returned {len(got)}, {n_req} GETs, limits sent {sent}, tokens {pages}")
        # a limit above the API's page maximum of 1000
        seen = []
        ep.clear()
        ep.on("GET", "/v3/apps/web/history", pager(items, 100, seen))
        with client() as c:
            got = c.apps.history("web", limit=1500)
        say("NOTE", what="history(limit=1500)", returned=len(got), limit_sent=[s["limit"] for s in seen],
            reading="docs/api/v2.md: SDK limit is 'also sent as the page size (capped at 1000)'")
        # a limit that is not a positive integer is refused before any request
        for bad in (0, -1, True, 1.5, "3"):
            ep.clear()
            with client() as c:
                try:
                    c.apps.history("web", limit=bad)  # type: ignore[arg-type]
                    caught = None
                except errors.ContainerAppsError as exc:
                    caught = type(exc).__name__
            check(f"H9 history(limit={bad!r}) raises ValidationError before any request", caught == "ValidationError" and not ep.log, (caught, len(ep.log)))
        # a repeated page token is not followed forever
        ep.clear()
        ep.on("GET", "/v3/apps/web/history", ok({"items": items[:2], "next_page_token": "same"}))
        with client() as c:
            try:
                c.apps.history("web")
                caught = None
            except errors.ContainerAppsError as exc:
                caught = type(exc).__name__
        check("H10 a repeated page token ends in TransportError, not a loop", caught == "TransportError" and len(api(ep)) <= 3, (caught, len(api(ep))))

        # ── rollback ────────────────────────────────────────────────────────────────────────────
        table = [("web", 2, 40), ("web", 12, 13), ("a", 39, 40), ("my-app-2", 40, 41), ("web", 1, 1_000_000_007), ("web", 7, 6)]
        for app, requested, answered in table:
            for cond in (None, 7, 0):
                ep.clear()
                ep.on("POST", f"/v3/apps/{app}:rollback", ok(deployment_json(answered, app)))
                with client() as c:
                    dep = c.apps.rollback(app, requested) if cond is None else c.apps.rollback(app, requested, if_version=cond)
                record(f"rollback/{app}/{requested}/{answered}/{cond}", ep)
                reqs = api(ep)
                r = reqs[0] if reqs else None
                sent_ok = (len(reqs) == 1 and r.method == "POST" and r.target == f"/v3/apps/{app}:rollback"
                           and json.loads(r.body) == {"revision": requested}) if r else False
                match = ((r.header("if-match") is None) if cond is None else (r.header("if-match") == str(cond))) if r else False
                check(f"R1 rollback({app!r}, {requested}, if_version={cond}) sends one POST {app}:rollback with body "
                      f"{{\"revision\":{requested}}} and {'no If-Match' if cond is None else 'If-Match ' + str(cond)}",
                      sent_ok and match, [(x.method, x.target, x.body.decode(), x.header("if-match")) for x in reqs])
                check(f"R2 the answer names revision {answered} (requested {requested}): the Deployment is numbered {answered}, not {requested}",
                      dep.revision == answered and dep.id == f"d-{1000 + answered}" and dep.kind == "app" and dep.app_id == app
                      and dep.resource_id == app and dep.action == "updated" and len(dep.changes) == 1,
                      (dep.revision, dep.id, dep.action))
                check(f"R3 rollback({app!r}, {requested}, if_version={cond}) makes no other request: no preview, no GET of the deployment, no wait",
                      len(ep.log) == 2 and handshakes(ep) == 1, [(x.method, x.target) for x in ep.log])
                if cond is None:
                    say("OBSERVED", what="Idempotency-Key on the rollback write", sent=bool(r and r.header("idempotency-key")), request=f"{app} {requested}")
        # the 1.1 name is gone, not shimmed
        ep.clear()
        with client() as c:
            try:
                c.apps.rollback("web", 2, expected_revision=7)  # type: ignore[call-arg]
                caught = None
            except TypeError:
                caught = "TypeError"
        check("R5 rollback(..., expected_revision=7) raises TypeError and sends nothing (1.2 form is if_version)", caught == "TypeError" and not ep.log, (caught, len(ep.log)))
        # errors of the server: one request each, no retry of a refused write
        for status, code, cls in ((404, "not_found", "NotFoundError"), (409, "conflict", "ConflictError"), (400, "invalid", "ValidationError")):
            ep.clear()
            ep.on("POST", "/v3/apps/web:rollback", error(status, code, f"{code} for the test"))
            with client() as c:
                try:
                    c.apps.rollback("web", 2, if_version=3)
                    caught = None
                except errors.ContainerAppsError as exc:
                    caught = type(exc).__name__
            check(f"R6 a {status} {code} answer to a rollback raises {cls} after exactly 1 request", caught == cls and len(api(ep)) == 1, (caught, len(api(ep))))
        # local validation: nothing is sent
        for bad_rev in (-1, True, 2.0, "2", None):
            ep.clear()
            with client() as c:
                try:
                    c.apps.rollback("web", bad_rev)  # type: ignore[arg-type]
                    caught = None
                except errors.ContainerAppsError as exc:
                    caught = type(exc).__name__
            check(f"R7 rollback('web', {bad_rev!r}) raises ValidationError and sends nothing", caught == "ValidationError" and not ep.log, (caught, len(ep.log)))
        for bad_ver in (-1, True, "7", 1.5):
            ep.clear()
            with client() as c:
                try:
                    c.apps.rollback("web", 2, if_version=bad_ver)  # type: ignore[arg-type]
                    caught = None
                except errors.ContainerAppsError as exc:
                    caught = type(exc).__name__
            check(f"R8 rollback('web', 2, if_version={bad_ver!r}) raises ValidationError and sends no rollback", caught == "ValidationError" and not api(ep), (caught, len(api(ep))))
        # a 200 answer that is not a Deployment: the write was answered, so the outcome is unknown, not retried
        ep.clear()
        ep.on("POST", "/v3/apps/web:rollback", ok({"revision": "forty"}))
        with client() as c:
            try:
                c.apps.rollback("web", 2)
                caught = None
            except errors.ContainerAppsError as exc:
                caught = type(exc).__name__
        check("R9 an unreadable 200 answer raises UnknownOutcomeError after exactly 1 request", caught == "UnknownOutcomeError" and len(api(ep)) == 1, (caught, len(api(ep))))
        record("rollback/unreadable", ep)


# ── part 2: the live cluster ────────────────────────────────────────────────────────────────────────

def live_part() -> None:
    import live  # noqa: PLC0415 - shared/live.py, needs LIVE_PREFIX and LIVE_SUBNET_PREFIX
    say("PART", part="live", load=load(), prefix=live.PREFIX, subnet=live.SUBNET)
    tag = os.urandom(2).hex()
    repo = f"live/{live.PREFIX}"
    push = subprocess.run(["docker", "port", f"{live.PREFIX}-registry", "5000/tcp"], capture_output=True, text=True, check=True).stdout.split()[0]
    local_tags = []

    def image_ref(name: str) -> str:
        return f"{live.SUBNET}.29:5000/{repo}:{name}"

    for name in ("r1", "r2", "r3", "r4", "r5", "o1"):
        local = f"{push}/{repo}:{name}"
        local_tags.append(local)
        subprocess.run(["docker", "build", "-q", "-t", local, "-"], input=f"FROM busybox:stable\nRUN echo {name} > /ver\n",
                       text=True, capture_output=True, check=True)
        subprocess.run(["docker", "push", "-q", local], capture_output=True, check=True)
    say("IMAGES", refs=[image_ref(n) for n in ("r1", "r2", "r3", "r4", "r5", "o1")])

    os.environ["NCA_ENDPOINT"] = f"https://{live.ip_of('m2')}:7400"
    os.environ["NCA_API_KEY"] = live.api_key()
    cluster = nca.Cluster.from_env()
    A, O = f"py11-a-{tag}", f"py11-o-{tag}"
    serve = "mkdir -p /www; cp /ver /www/index.html; exec httpd -f -p 8080 -h /www"

    def app(app_id: str, n: str, env_extra: str) -> object:
        return nca.App(app_id, image=image_ref(n), port=8080, health="/", command=["sh", "-c", serve],
                       env={"REV": n, "APP_TAG": app_id, "EXTRA": env_extra}, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s")

    def containers(app_id: str) -> list[tuple[str, dict]]:
        found = []
        for m in ("m1", "m2", "m3", "m4"):
            ids = live.mx(m, "docker", "ps", "-q").split()
            if not ids:
                continue
            for c in json.loads(live.mx(m, "docker", "inspect", *ids)):
                env = dict(e.split("=", 1) for e in c["Config"]["Env"] if "=" in e)
                if env.get("APP_TAG") == app_id:
                    found.append((m, c))
        return found

    def revision() -> int:
        return cluster.status().revision

    def snapshot(app_id: str) -> dict:
        got = cluster.apps.get(app_id)
        return {"version": got.version, "env": dict(got.env), "image": got.image, "history": [r.id for r in cluster.apps.history(app_id)]}

    try:
        st = cluster.status()
        say("CLUSTER", revision=st.revision, machines=st.machine_count, uptime=load())
        deployed = {}  # n -> Deployment.revision
        exp = {}  # n -> the declaration's canonical wire form, what the stored spec must equal in env and image
        for n in ("r1", "r2", "r3", "r4", "r5"):
            declared = app(A, n, f"extra-{n}")
            exp[n] = declared.to_dict()
            dep = cluster.deploy(declared)
            dep.wait_ready(timeout="5m")
            deployed[n] = dep.revision
            say("DEPLOYED", app="A", rev=n, revision=dep.revision, action=dep.action, load=load())
        dep_o = cluster.deploy(app(O, "o1", "other"))
        dep_o.wait_ready(timeout="5m")
        say("DEPLOYED", app="O", revision=dep_o.revision, action=dep_o.action)
        r_of = deployed
        check("L1 five deploys of A made 5 strictly increasing cluster revisions", list(r_of.values()) == sorted(set(r_of.values())), r_of)

        # history
        hist = cluster.apps.history(A)
        say("HISTORY", ids=[r.id for r in hist], kinds=sorted({r.kind for r in hist}), created_at=[r.created_at.isoformat() for r in hist])
        order = ["r5", "r4", "r3", "r2", "r1"]
        check("L2 history(A) lists the 5 revisions, newest first, ids equal the revisions the five deploys returned",
              [r.id for r in hist] == [r_of[n] for n in order], ([r.id for r in hist], [r_of[n] for n in order]))
        check("L3 each Revision's spec has that revision's env REV, EXTRA and image, kind app and resource_id A",
              len(hist) == 5 and all(r.kind == "app" and r.resource_id == A and r.spec.get("id") == A
                                     and r.spec.get("env", {}).get("REV") == n and r.spec.get("env", {}).get("EXTRA") == f"extra-{n}"
                                     and r.spec.get("image") == exp[n]["image"] and r.spec.get("env") == exp[n]["env"] for r, n in zip(hist, order)),
              [(r.spec.get("env", {}).get("REV"), r.spec.get("image")) for r in hist])
        pin2 = next(iter(hist[3].resolved_images.values()), None)
        digests = [list(r.resolved_images.values()) for r in hist]
        check("L4 each Revision has one resolved image pin and the 5 pins are 5 different digests",
              all(len(d) == 1 and "@sha256:" in d[0] for d in digests) and len({d[0] for d in digests}) == 5, digests)
        check("L5 created_at of every Revision is timezone-aware UTC, not decreasing from the oldest to the newest",
              all(r.created_at.tzinfo is not None and r.created_at.utcoffset() == datetime.timedelta(0) for r in hist)
              and [r.created_at for r in hist] == sorted((r.created_at for r in hist), reverse=True), [r.created_at.isoformat() for r in hist])
        for limit in (1, 3, 100):
            got = cluster.apps.history(A, limit=limit)
            want = [r_of[n] for n in order][:limit]
            check(f"L6 history(A, limit={limit}) returns {len(want)} revisions: the newest {len(want)}", [r.id for r in got] == want, [r.id for r in got])
        hist_o = cluster.apps.history(O)
        check("L7 history(O), the other app, lists exactly 1 revision, its own", [r.id for r in hist_o] == [dep_o.revision] and hist_o[0].resource_id == O, [r.id for r in hist_o])
        try:
            unknown = [r.id for r in cluster.apps.history(f"py11-none-{tag}")]
            say("OBSERVED", what="history of an app that never existed", result=unknown)
        except errors.ContainerAppsError as exc:
            say("OBSERVED", what="history of an app that never existed", error=type(exc).__name__, code=exc.code)

        # rollback to R2, with the 1.2 version condition
        a_before = cluster.apps.get(A)
        check("L8 before the rollback A is R5: env REV r5, image r5", a_before.env.get("REV") == "r5" and a_before.image == exp["r5"]["image"], (a_before.env.get("REV"), a_before.image, a_before.version))
        old_version = a_before.version
        rev_before = revision()
        dep = cluster.apps.rollback(A, r_of["r2"], if_version=old_version)
        say("ROLLBACK", requested=r_of["r2"], returned_revision=dep.revision, id=dep.id, action=dep.action, app_id=dep.app_id,
            kind=dep.kind, changes=[(c.action, c.kind, c.resource_id) for c in dep.changes], if_version=old_version, cluster_before=rev_before, cluster_after=revision())
        check("L9 apps.rollback(A, R2, if_version=A.version) returns a Deployment of app A numbered above R5 and not R2",
              dep.revision > r_of["r5"] and dep.revision != r_of["r2"] and dep.app_id == A and dep.kind == "app",
              (dep.revision, "R5", r_of["r5"], "R2", r_of["r2"]))
        after = cluster.apps.history(A)
        check("L10 the Deployment's revision is the new head of history(A) and the cluster revision; history has 6 revisions",
              len(after) == 6 and after[0].id == dep.revision and revision() == dep.revision, ([r.id for r in after], revision(), dep.revision))
        check("L11 the new head revision has R2's env, image, spec and resolved image pin",
              after[0].spec == hist[3].spec and after[0].resolved_images == hist[3].resolved_images and after[0].spec["env"]["REV"] == "r2",
              (after[0].spec["env"]["REV"], after[0].resolved_images))
        got = cluster.apps.get(A)
        check("L12 apps.get(A) has R2's env (REV r2, EXTRA extra-r2) and image r2",
              got.env.get("REV") == "r2" and got.env.get("EXTRA") == "extra-r2" and got.image == exp["r2"]["image"] and dict(got.env) == exp["r2"]["env"], (got.env.get("REV"), got.env.get("EXTRA"), got.image))
        say("OBSERVED", what="apps.get(A).to_dict() equals the R2 revision spec", equal=got.to_dict() == hist[3].spec, version_before=old_version, version_after=got.version)
        dep.wait_ready(timeout="5m")

        def settled() -> bool:
            cs = containers(A)
            return len(cs) == 1 and dict(e.split("=", 1) for e in cs[0][1]["Config"]["Env"] if "=" in e).get("REV") == "r2"

        live.wait_until("the container of A runs R2 and no other", settled, 180, 3)
        cs = containers(A)
        (m, c), = cs
        env = dict(e.split("=", 1) for e in c["Config"]["Env"] if "=" in e)
        ver = live.mx(m, "docker", "exec", c["Id"], "cat", "/ver").strip()
        pods = cluster.apps.pods(A)
        say("CONTAINER", machine=m, running_containers=len(cs), env_REV=env.get("REV"), env_EXTRA=env.get("EXTRA"), image=c["Config"]["Image"],
            ver_file=ver, pod_images=[p.image for p in pods], pod_states=[(p.state, p.ready) for p in pods])
        check("L13 the one running container of A has env REV r2, EXTRA extra-r2 and, inside, /ver r2 (the image of R2)",
              env.get("REV") == "r2" and env.get("EXTRA") == "extra-r2" and ver == "r2", (env.get("REV"), env.get("EXTRA"), ver))
        check("L14 that container's image is R2's pinned reference, and the pod lists the same",
              c["Config"]["Image"] in (pin2, exp["r2"]["image"]) and bool(pods) and all(p.image == pin2 for p in pods),
              (c["Config"]["Image"], [p.image for p in pods]))

        # a stale if_version
        rev_now, snap = revision(), snapshot(A)
        try:
            stale = cluster.apps.rollback(A, r_of["r4"], if_version=old_version)
            outcome = ("returned", stale.revision, stale.action)
        except errors.ContainerAppsError as exc:
            outcome = (type(exc).__name__, exc.code)
        say("STALE", if_version=old_version, current_version=snap["version"], outcome=outcome, cluster_before=rev_now, cluster_after=revision())
        check("L15 rollback(A, R4, if_version=<the version before the rollback>) raises ConflictError and changes nothing",
              outcome[0] == "ConflictError" and revision() == rev_now and snapshot(A) == snap, (outcome, rev_now, revision()))

        # rollback to R2 again: equals the current state
        try:
            again = cluster.apps.rollback(A, r_of["r2"])
            say("OBSERVED", what="rollback to the revision the app already has", action=again.action, revision=again.revision, cluster_before=rev_now, cluster_after=revision())
        except errors.ContainerAppsError as exc:
            say("OBSERVED", what="rollback to the revision the app already has", error=type(exc).__name__, code=exc.code)

        # not found, nothing changes
        rev_now, snap, snap_o = revision(), snapshot(A), snapshot(O)
        pods_before = [(p.id, p.generation) for p in cluster.apps.pods(A)]
        cases = (("A, R5 + 100", A, r_of["r5"] + 100), ("A, the revision of the other app O", A, dep_o.revision),
                 ("O, R2 of A", O, r_of["r2"]), ("an app that does not exist, R2", f"py11-none-{tag}", r_of["r2"]),
                 ("A, a revision far above the cluster revision", A, revision() + 1000))
        for label, target, rev in cases:
            try:
                cluster.apps.rollback(target, rev)
                caught = "returned"
            except errors.ContainerAppsError as exc:
                caught = type(exc).__name__
                say("NOTFOUND", case=label, error=caught, code=exc.code, status=exc.status, message=str(exc)[:200])
            check(f"L16 rollback({label}) raises NotFoundError", caught == "NotFoundError", caught)
        check("L17 after the 5 refused rollbacks the cluster revision, A, O, their histories and A's pods are unchanged",
              revision() == rev_now and snapshot(A) == snap and snapshot(O) == snap_o and [(p.id, p.generation) for p in cluster.apps.pods(A)] == pods_before,
              (rev_now, revision()))
        with_pods = len(containers(A))
        check("L18 still exactly 1 running container of A", with_pods == 1, with_pods)
    finally:
        for target in (A, O):
            try:
                cluster.apps.remove(target)
            except Exception as exc:  # noqa: BLE001 - tidy-up
                say("CLEANUP", app=target, error=f"{type(exc).__name__}: {str(exc)[:100]}")
        cluster.close()
        for local in local_tags:
            subprocess.run(["docker", "image", "rm", local], capture_output=True)


def main() -> int:
    started = time.time()
    say("START", package=PKG, tree_sha256=tree_hash(), version=nca.__version__, python=sys.version.split()[0], load=load(), part=ARGS.part)
    if ARGS.part in ("scripted", "all"):
        scripted()
    if ARGS.part in ("live", "all"):
        live_part()
    failed = [c for c in CHECKS if not c[1]]
    for name, _, detail in failed:
        print(f"  FAILED: {name} :: {detail}")
    verdict = "PASS" if not failed else "FAIL"
    summary = f"{verdict}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks" if not failed else f"FAIL: {len(failed)} of {len(CHECKS)} checks"
    say("END", seconds=round(time.time() - started, 1), load=load(), summary=summary)
    print(summary)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
