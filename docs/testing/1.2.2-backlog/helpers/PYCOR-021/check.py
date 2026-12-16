#!/usr/bin/env python3
"""PYCOR-021: job and run calls return run snapshots (SDK 1.2.2, admin API v3).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--out DIR] [--parts scripted,live]

``scripted``: the scripted HTTPS endpoint of helpers/shared/endpoint.py plays the daemon (run id ``r-42``).
``live``: a Docker fixture cluster of ``~/nca123/bin/live`` (3 controllers m1, m2, m4 and a worker m3). The SDK under test
reaches the daemon through a recording TLS-terminating proxy on this host; deploys, the cleanup and the independent reads
(``raw_get``, plain ``http.client``) go straight to the daemon. $NCA_SDK_SRC selects the SDK under test.
Expectations: expectations.md, committed before the first run. The admin key is read in memory and never printed or written.
"""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import gzip
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import endpoint as E  # noqa: E402

nca = E.use_sdk()

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-021"))
ap.add_argument("--parts", default="scripted,live")
ap.add_argument("--tag", default="pc21-", help="prefix of the job ids (the control run uses another one: finished runs stay in the history)")
ARGS = ap.parse_args()
PARTS = set(ARGS.parts.split(","))
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)

STATES = ("pending", "running", "succeeded", "failed", "cancelled", "skipped", "unknown")
TERMINAL = ("succeeded", "failed", "cancelled", "skipped")
EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
ROWS: list[dict] = []
FAILS: list[str] = []
PROXY_LOG: list[dict] = []
SCRIPTED_LOG: list[dict] = []


def say(text: str) -> None:
    print(text, flush=True)


def expect(cond, what: str) -> bool:
    ROWS.append({"ok": bool(cond), "what": what})
    if cond:
        say(f"ok   {what}")
    else:
        FAILS.append(what)
        say(f"FAIL {what}")
    return bool(cond)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - the class is what is observed
        return None, exc


def cname(exc) -> str:
    return "none" if exc is None else type(exc).__name__


def guard(name: str, fn) -> None:
    """Runs a group of expectations; an exception that escapes is itself a failed expectation."""
    try:
        fn()
    except Exception as exc:  # noqa: BLE001
        expect(False, f"{name}: raised {cname(exc)}: {str(exc)[:160]}")


def ms_of(value):
    return None if value is None else (value - EPOCH) // dt.timedelta(milliseconds=1)


def matches(run, body: dict) -> list[str]:
    """Differences between a ``JobRun`` and the raw JSON of the run; empty when equal (expectations.md, "Terms")."""
    bad: list[str] = []

    def eq(name, a, b):
        if a != b:
            bad.append(f"{name}: sdk {a!r} raw {b!r}")

    if type(run) is not nca.JobRun:
        return [f"type {type(run).__name__}"]
    for field in ("id", "job_id", "trigger", "job_incarnation", "image", "event_id", "reason", "revision", "attempt", "state",
                  "exit_code", "message"):
        eq(field, getattr(run, field), body.get(field))
    for field in ("created_at", "started_at", "finished_at", "scheduled_at"):
        eq(field, ms_of(getattr(run, field)), body.get(field))
    eq("attempts", list(run.attempts), body.get("attempts") or [])
    usage = body.get("usage")
    if (run.usage is None) != (usage is None):
        bad.append(f"usage: sdk {run.usage!r} raw {usage!r}")
    elif usage is not None:
        eq("usage.pod_ms", run.usage.pod_ms, usage.get("pod_ms"))
        eq("usage.complete", run.usage.complete, usage.get("complete"))
    return bad


def close(cluster) -> None:
    try:
        cluster.close()
    except Exception:  # noqa: BLE001
        pass


# ------------------------------------------------------------------------------------------------------------ scripted
def run_body(run_id: str, job_id: str, state: str, *, exit_code=None, message=None, n: int = 0, trigger: str = "manual") -> dict:
    """A run as the daemon answers it (daemon/src/api/v2/runs.rs ``with_usage``)."""
    t = 1765275243000 + 60000 * n
    started = None if state in ("pending", "skipped") else t + 1500
    finished = t if state == "skipped" else (t + 9000 if state in TERMINAL else None)
    attempts = [] if state == "skipped" else [{
        "attempt": 1, "state": state, "machine_id": "0000000000000003", "pod_id": f"_crons:{job_id}.{run_id}:1",
        "created_at": t, "started_at": started, "pending_ms": 1500 if started else None, "finished_at": finished,
        "message": message, "exit_code": exit_code}]
    return {"id": run_id, "job_id": job_id, "trigger": trigger, "job_incarnation": 1,
            "image": "busybox@sha256:" + "ab" * 32, "event_id": None,
            "scheduled_at": t if trigger == "schedule" else None, "attempts": attempts, "reason": message, "revision": 7,
            "attempt": 1, "state": state, "created_at": t, "started_at": started, "finished_at": finished,
            "exit_code": exit_code, "message": message, "usage": None}


def calls(ep, mark: int = 0) -> list:
    """The requests after ``mark`` without the handshake ``GET /v3/info``."""
    return [r for r in ep.log[mark:] if r.path != "/v3/info"]


def query_of(request) -> dict:
    return parse_qs(request.query, keep_blank_values=True)


def scripted() -> None:
    say("== scripted ==")
    with E.Endpoint() as ep:
        def fresh():
            return nca.Cluster(ep.url, api_key=ep.api_key)

        c = fresh()

        # S1
        created = run_body("r-42", "nightly", "pending")
        ep.on("POST", "/v3/jobs/nightly/runs", E.ok(created, status=201))
        mark = len(ep.log)
        run, exc = attempt(lambda: c.jobs.run("nightly"))
        reqs = calls(ep, mark)
        expect(exc is None and type(run) is nca.JobRun, f"S1 jobs.run returns a JobRun ({cname(exc)})")
        if run is not None:
            expect(run.id == "r-42" and run.job_id == "nightly" and run.id != run.job_id,
                   f"S1 id is the run id r-42 and job_id the job (id {run.id!r}, job_id {run.job_id!r})")
            expect(not matches(run, created), f"S1 the result equals the 201 body ({matches(run, created)})")
        expect(len(reqs) == 1 and reqs[0].method == "POST" and reqs[0].path == "/v3/jobs/nightly/runs"
               and reqs[0].body and json.loads(reqs[0].body) == {} and reqs[0].header("Idempotency-Key"),
               f"S1 exactly one POST /v3/jobs/nightly/runs, body {{}}, with an Idempotency-Key ({[(r.method, r.path) for r in reqs]})")

        # S2: wait on the id the trigger returned
        ep.on("GET", "/v3/runs/r-42", E.ok(run_body("r-42", "nightly", "pending")), E.ok(run_body("r-42", "nightly", "running")),
              E.ok(run_body("r-42", "nightly", "running")),
              E.ok(run_body("r-42", "nightly", "failed", exit_code=3, message="exit 3")))
        mark = len(ep.log)
        final = run_body("r-42", "nightly", "failed", exit_code=3, message="exit 3")
        done, exc = attempt(lambda: c.jobs.runs.wait(run.id if run is not None else "r-42"))
        reqs = calls(ep, mark)
        expect(exc is None and type(done) is nca.JobRun, f"S2 wait returns a JobRun without raising for a failed run ({cname(exc)})")
        if done is not None:
            expect(done.state == "failed" and done.exit_code == 3 and not matches(done, final),
                   f"S2 state failed, exit_code 3, equal to the last body (state {done.state}, exit {done.exit_code}, {matches(done, final)})")
        expect(len(reqs) == 4 and all(r.method == "GET" and r.path == "/v3/runs/r-42" and r.query == "" for r in reqs),
               f"S2 4 requests, all GET /v3/runs/r-42 ({[(r.method, r.target) for r in reqs]})")
        gaps = [round(b.at - a.at, 3) for a, b in zip(reqs, reqs[1:])]
        span = reqs[-1].at - reqs[0].at if reqs else 0.0
        expect(len(gaps) == 3 and min(gaps) >= 0.9 and span <= 8, f"S2 gaps {gaps} s each at least 0.9, span {span:.2f} s at most 8")

        # S3: get sends a request every call
        seq = ["pending", "running", "running", "succeeded", "succeeded"]
        bodies = [run_body("r-42", "nightly", s, exit_code=0 if s == "succeeded" else None) for s in seq]
        ep.on("GET", "/v3/runs/r-42", *[E.ok(b) for b in bodies])
        mark = len(ep.log)
        got = []
        for _ in seq:
            got.append(c.jobs.runs.get("r-42"))
        reqs = calls(ep, mark)
        expect(len(reqs) == 5 and all(r.path == "/v3/runs/r-42" for r in reqs), f"S3 5 get calls make 5 requests ({len(reqs)})")
        expect([g.state for g in got] == seq and all(not matches(g, b) for g, b in zip(got, bodies)),
               f"S3 the 5 results have the 5 states in order and equal their bodies ({[g.state for g in got]})")

        # S4: list arguments
        b42, b41, b40 = (run_body("r-42", "nightly", "running"), run_body("r-41", "nightly", "succeeded", exit_code=0, n=1),
                         run_body("r-40", "other", "failed", exit_code=3, n=2))
        ep.on("GET", "/v3/runs", E.ok({"items": [b42, b41, b40], "next_page_token": None}))
        cases = [
            ("list()", lambda: c.jobs.runs.list(), {}, 3),
            ("list(job_id='nightly')", lambda: c.jobs.runs.list(job_id="nightly"), {"job_id": ["nightly"]}, 3),
            ("list(state='running')", lambda: c.jobs.runs.list(state="running"), {"state": ["running"]}, 3),
            ("list(limit=2)", lambda: c.jobs.runs.list(limit=2), {"limit": ["2"]}, 2),
            ("list('nightly', state='failed', limit=5)", lambda: c.jobs.runs.list("nightly", state="failed", limit=5),
             {"job_id": ["nightly"], "state": ["failed"], "limit": ["5"]}, 3),
        ]
        for label, call, query, want in cases:
            mark = len(ep.log)
            res, exc = attempt(call)
            reqs = calls(ep, mark)
            expect(exc is None and len(reqs) == 1 and query_of(reqs[0]) == query,
                   f"S4 {label} sends exactly {query or 'no query'} ({[r.target for r in reqs]}, {cname(exc)})")
            ids = [r.id for r in res or []]
            expect(ids == ["r-42", "r-41", "r-40"][:want] and all(type(r) is nca.JobRun for r in res or []),
                   f"S4 {label} returns {want} runs in the answer's order, each once ({ids})")
            expect(all(not matches(r, b) for r, b in zip(res or [], (b42, b41, b40))), f"S4 {label} each result equals its body")

        # S5: every state as given, and the refused arguments
        def by_state(request):
            s = query_of(request).get("state", ["succeeded"])[0]
            code = 0 if s == "succeeded" else 3 if s == "failed" else None
            return E.ok({"items": [run_body(f"r-{s}-1", "nightly", s, exit_code=code, n=1),
                                   run_body(f"r-{s}-2", "nightly", s, exit_code=code, n=2)], "next_page_token": None})

        ep.on("GET", "/v3/runs", by_state)
        for s in STATES:
            mark = len(ep.log)
            res, exc = attempt(lambda: c.jobs.runs.list(state=s))
            reqs = calls(ep, mark)
            expect(exc is None and len(reqs) == 1 and query_of(reqs[0]) == {"state": [s]},
                   f"S5 list(state={s!r}) sends exactly state={s} ({[r.target for r in reqs]}, {cname(exc)})")
            expect(res is not None and len(res) == 2 and all(r.state == s and type(r) is nca.JobRun for r in res)
                   and len({r.id for r in res}) == 2, f"S5 list(state={s!r}) returns 2 distinct JobRun in state {s}")
        for label, call in (("state=None", lambda: c.jobs.runs.list(state=None)), ("job_id=None", lambda: c.jobs.runs.list(job_id=None))):
            mark = len(ep.log)
            attempt(call)
            reqs = calls(ep, mark)
            expect(len(reqs) == 1 and query_of(reqs[0]) == {}, f"S5 list({label}) sends no parameter ({[r.target for r in reqs]})")
        bad_calls = [("state='done'", lambda x: x.jobs.runs.list(state="done")), ("state='RUNNING'", lambda x: x.jobs.runs.list(state="RUNNING")),
                     ("state=''", lambda x: x.jobs.runs.list(state="")), ("limit=0", lambda x: x.jobs.runs.list(limit=0)),
                     ("limit=-1", lambda x: x.jobs.runs.list(limit=-1)), ("limit=True", lambda x: x.jobs.runs.list(limit=True)),
                     ("limit='5'", lambda x: x.jobs.runs.list(limit="5")), ("job_id='Bad_Id'", lambda x: x.jobs.runs.list(job_id="Bad_Id"))]
        c2 = fresh()
        mark, failed_before = len(ep.log), ep.failed_connections
        for label, call in bad_calls:
            _, exc = attempt(lambda: call(c2))
            expect(type(exc) is nca.ValidationError, f"S5 list({label}) raises exactly ValidationError ({cname(exc)})")
        expect(len(ep.log) == mark and ep.failed_connections == failed_before,
               f"S5 the {len(bad_calls)} refused calls made 0 requests and 0 failed connections ({len(ep.log) - mark} requests)")
        close(c2)

        # S6: two pages
        pages = [[run_body("r-3", "nightly", "succeeded", exit_code=0, n=3), run_body("r-2", "nightly", "succeeded", exit_code=0, n=2)],
                 [run_body("r-1", "nightly", "succeeded", exit_code=0, n=1)]]

        def paged(request):
            token = query_of(request).get("page_token", [None])[0]
            return E.ok({"items": pages[1] if token == "t2" else pages[0], "next_page_token": None if token == "t2" else "t2"})

        ep.on("GET", "/v3/runs", paged)
        mark = len(ep.log)
        res, exc = attempt(lambda: c.jobs.runs.list())
        reqs = calls(ep, mark)
        expect(exc is None and [r.id for r in res or []] == ["r-3", "r-2", "r-1"] and len(reqs) == 2
               and query_of(reqs[1]).get("page_token") == ["t2"] and "page_token" not in query_of(reqs[0]),
               f"S6 two pages give 3 distinct runs in 2 requests, the second with page_token ({[r.target for r in reqs]})")

        # S7: cancel, pause, resume return None
        ep.on("POST", "/v3/runs/r-42:cancel", E.ok(run_body("r-42", "nightly", "cancelled")))
        ep.on("POST", "/v3/jobs/nightly:pause", E.ok({}))
        ep.on("POST", "/v3/jobs/nightly:resume", E.ok({}))
        mark = len(ep.log)
        out = [attempt(lambda: c.jobs.runs.cancel("r-42")), attempt(lambda: c.jobs.runs.cancel("r-42"))]
        reqs = calls(ep, mark)
        expect(all(v is None and e is None for v, e in out) and len(reqs) == 2
               and all(r.method == "POST" and r.path == "/v3/runs/r-42:cancel" and json.loads(r.body) == {} for r in reqs),
               f"S7 two cancel calls return None, 2 POST /v3/runs/r-42:cancel with body {{}} ({[cname(e) for _, e in out]})")
        for label, call, path in (("pause", lambda: c.jobs.pause("nightly"), "/v3/jobs/nightly:pause"),
                                  ("resume", lambda: c.jobs.resume("nightly"), "/v3/jobs/nightly:resume")):
            mark = len(ep.log)
            value, exc = attempt(call)
            reqs = calls(ep, mark)
            expect(value is None and exc is None and len(reqs) == 1 and reqs[0].path == path and json.loads(reqs[0].body) == {},
                   f"S7 {label} returns None with one POST {path} and body {{}} ({cname(exc)}, {len(reqs)} requests)")

        # S8: wait on each terminal state, and on the states that are not
        for s in ("succeeded", "failed", "cancelled", "skipped"):
            body = run_body("r-42", "nightly", s, exit_code=3 if s == "failed" else 0 if s == "succeeded" else None,
                            message="exit 3" if s == "failed" else None)
            ep.on("GET", "/v3/runs/r-42", E.ok(run_body("r-42", "nightly", "running")), E.ok(body))
            mark = len(ep.log)
            res, exc = attempt(lambda: c.jobs.runs.wait("r-42"))
            reqs = calls(ep, mark)
            expect(exc is None and res is not None and res.state == s and not matches(res, body) and len(reqs) == 2,
                   f"S8 wait returns the {s} run, equal to its body, after 2 requests ({cname(exc)}, {len(reqs)} requests)")
        for s in ("pending", "unknown", "running"):
            ep.on("GET", "/v3/runs/r-42", E.ok(run_body("r-42", "nightly", s)))
            mark = len(ep.log)
            t = time.monotonic()
            res, exc = attempt(lambda: c.jobs.runs.wait("r-42", timeout=2.5))
            took = time.monotonic() - t
            reqs = calls(ep, mark)
            expect(type(exc) is nca.WaitTimeoutError and 2.4 <= took <= 6 and len(reqs) >= 2,
                   f"S8 wait on a {s} run raises exactly WaitTimeoutError after {took:.2f} s with {len(reqs)} requests ({cname(exc)})")
        close(c)
        for r in ep.log:
            SCRIPTED_LOG.append({"method": r.method, "target": r.target, "body": r.body.decode("utf-8", "replace")[:120]})


# ------------------------------------------------------------------------------------------------------------ live
class Proxy:
    """A TLS-terminating proxy on this host in front of one controller (``UP``). Every request is forwarded unchanged with the
    admin key; method, path, query, status and the JSON answer of the run and job routes are recorded. No key is recorded."""

    def __init__(self, ca_pem: str, cluster_id: str, admin_key: str, host_of):
        self.admin_key, self.host_of = admin_key, host_of
        self.ctx = ssl.create_default_context(cadata=ca_pem)
        self.ep = E.Endpoint(cluster_id=cluster_id)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)
        self.events: list[dict] = []
        self.lock = threading.Lock()

    def forward(self, request):
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + self.admin_key
        conn = http.client.HTTPSConnection(self.host_of(), live.ADMIN_PORT, context=self.ctx, timeout=120)
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        event = {"t": round(time.time(), 3), "method": request.method, "path": request.path, "query": request.query, "status": status}
        if request.method == "POST":
            event["request_body"] = request.body.decode("utf-8", "replace")[:100]
        if request.path.startswith(("/v3/runs", "/v3/jobs")):
            try:
                event["answer"] = json.loads(body)
            except ValueError:
                pass
        with self.lock:
            self.events.append(event)
        return E.raw(self.ep._head(status, back, {"Content-Length": str(len(body))}) + body)


def live_part() -> None:
    global live
    say("== live ==")
    import live as live_module  # helpers/shared/live.py: LIVE_PREFIX, LIVE_SUBNET_PREFIX
    live = live_module
    admin_key = live.api_key()
    parts = admin_key.split(".")
    meta = json.loads(base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4)))
    cluster_id = meta["cluster_id"]
    ctx = ssl.create_default_context(cadata=live.ca_pem())
    up = {"m": "m1"}

    def up_ip() -> str:
        return live.ip_of(up["m"])

    def raw_get(target: str):
        """My own read of the daemon: http.client, the admin key, no SDK."""
        conn = http.client.HTTPSConnection(up_ip(), live.ADMIN_PORT, context=ctx, timeout=60)
        try:
            conn.request("GET", target, headers={"Authorization": "Bearer " + admin_key, "Accept": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            return resp.status, (json.loads(data) if data else None)
        finally:
            conn.close()

    def raw_list(**query) -> list[dict]:
        items, token = [], None
        while True:
            params = {k: v for k, v in query.items() if v is not None}
            if token:
                params["page_token"] = token
            status, data = raw_get("/v3/runs" + ("?" + urlencode(params) if params else ""))
            assert status == 200, (status, data)
            items += data["items"]
            token = data.get("next_page_token")
            if not token:
                return items

    def raw_run(run_id: str) -> dict:
        status, data = raw_get(f"/v3/runs/{run_id}")
        assert status == 200, (run_id, status)
        return data

    proxy = Proxy(live.ca_pem(), cluster_id, admin_key, up_ip)
    proxy.ep.start()
    client = nca.Cluster(proxy.ep.url, api_key=proxy.ep.api_key)
    admin = nca.Cluster(f"https://{up_ip()}:{live.ADMIN_PORT}", api_key=admin_key)
    img = f"{live.SUBNET}.29:5000/live/busybox:stable"
    P = ARGS.tag
    ids = {k: P + k for k in ("man", "fail", "sleep", "pend", "sched")}
    small = {"stop_timeout": "2s"}
    jobs = [
        nca.Job(ids["man"], image=img, command=["sh", "-c", "echo manual-run"], **small),
        nca.Job(ids["fail"], image=img, command=["sh", "-c", "echo failing; exit 3"], **small),
        nca.Job(ids["sleep"], image=img, command=["sleep", "600"], **small),
        nca.Job(ids["pend"], image=img, command=["true"], requires={"zone": "nowhere"}, **small),
        nca.Job(ids["sched"], image=img, command=["sleep", "600"], schedule="1m", **small),
    ]
    st, exc = attempt(lambda: admin.status())
    expect(exc is None and len(st.voter_ids) == 3 and st.quorum_available, f"live: 3 controllers, quorum ({cname(exc)})")
    say(f"live: uptime {open('/proc/loadavg').read().strip()}")

    paused_machine: list[str] = []
    started: list[str] = []   # every run id this part made
    try:
        dep, exc = attempt(lambda: admin.deploy(*jobs))
        expect(exc is None, f"live: deploy of the 5 jobs ({cname(exc)} {str(exc)[:200] if exc else ''})")
        if exc is not None:
            return
        T0 = time.monotonic()
        say(f"live: deployed, t0; load {open('/proc/loadavg').read().strip()}")

        samples: list[tuple] = []
        sample_errors: list[str] = []
        stop = threading.Event()

        def sampler():
            while not stop.is_set():
                try:
                    _, man = raw_get(f"/v3/runs?job_id={ids['man']}")
                    _, sch = raw_get(f"/v3/runs?job_id={ids['sched']}")
                    samples.append((round(time.monotonic() - T0, 1), len(man["items"]),
                                    [r["trigger"] for r in sch["items"]], [r["state"] for r in sch["items"]]))
                except Exception as exc2:  # noqa: BLE001
                    sample_errors.append(repr(exc2)[:120])
                stop.wait(5)

        thread = threading.Thread(target=sampler, daemon=True)
        thread.start()

        def post_events(mark: int, job_id: str) -> list:
            return [e for e in proxy.events[mark:] if e["method"] == "POST" and e["path"] == f"/v3/jobs/{job_id}/runs"]

        def trigger(label: str, job_id: str):
            """``jobs.run`` through the proxy; returns (SDK result, the run id of the 201 answer or None)."""
            mark = len(proxy.events)
            run, exc = attempt(lambda: client.jobs.run(job_id))
            evs = post_events(mark, job_id)
            real = evs[0]["answer"]["id"] if len(evs) == 1 and isinstance(evs[0].get("answer"), dict) else None
            expect(exc is None and type(run) is nca.JobRun and len(evs) == 1 and evs[0]["status"] == 201 and real is not None,
                   f"{label}: jobs.run returns a JobRun after one 201 ({cname(exc)}, {len(evs)} POST, status {[e['status'] for e in evs]})")
            if run is not None and real is not None:
                expect(run.id == real and run.job_id == job_id and run.state == "pending" and not matches(run, evs[0]["answer"]),
                       f"{label}: result id {run.id!r} is the id of the 201 ({real!r}), job_id {run.job_id!r}, state {run.state!r}, "
                       f"equal to the 201 body ({matches(run, evs[0]['answer'])})")
                expect(run.trigger == "manual", f"{label}: trigger is manual ({run.trigger!r})")
            if real:
                started.append(real)
            return run, real

        def wait_for(run, real: str, label: str, timeout="2m"):
            """L10: ``wait`` on the result's own id polls only that run's route; the flow goes on with the real id."""
            mark = len(proxy.events)
            res, exc = attempt(lambda: client.jobs.runs.wait(run.id if run is not None else real, timeout=timeout))
            evs = [e for e in proxy.events[mark:] if e["path"] != "/v3/info"]
            want = run.id if run is not None else real
            expect(exc is None and bool(evs) and all(e["method"] == "GET" and e["path"] == f"/v3/runs/{want}" for e in evs),
                   f"L10 {label}: wait({want!r}) polls only GET /v3/runs/{want} ({len(evs)} requests, {cname(exc)})")
            if exc is not None:
                res, exc = attempt(lambda: client.jobs.runs.wait(real, timeout=timeout))
            return res

        def until_running(run_id: str, seconds: int = 120):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                got = client.jobs.runs.get(run_id)
                if got.state != "pending":
                    return got
                time.sleep(1)
            return None

        def list_call(**kw):
            mark = len(proxy.events)
            res = client.jobs.runs.list(**kw)
            evs = [e for e in proxy.events[mark:] if e["path"] == "/v3/runs"]
            items = [i for e in evs for i in e.get("answer", {}).get("items", [])]
            return res, evs, items

        def listing_equals(res, items) -> list[str]:
            if [r.id for r in res] != [i["id"] for i in items]:
                return [f"ids {[r.id for r in res]} vs {[i['id'] for i in items]}"]
            return [d for r, i in zip(res, items) for d in matches(r, i)]

        # pend, fail (L4)
        pend_run, pend_id = trigger("L6 pend", ids["pend"])
        fail_run, fail_id = trigger("L4 fail", ids["fail"])
        if fail_id:
            res = wait_for(fail_run, fail_id, "L4")
            raw = raw_run(fail_id)
            expect(res is not None and type(res) is nca.JobRun and res.state == "failed" and res.exit_code == 3
                   and res.job_id == ids["fail"], f"L4 wait returns the failed run, exit_code 3 ({res and (res.state, res.exit_code)})")
            expect(res is not None and not matches(res, raw), f"L4 the result equals the raw answer ({res and matches(res, raw)})")
            fail_msg = raw.get("message")
            say(f"L4 raw: state {raw['state']} exit_code {raw['exit_code']} message {fail_msg!r}")

        # L5: two running runs, list(state=running), cancel A
        a_run, a_id = trigger("L5 A", ids["sleep"])
        b_run, b_id = trigger("L5 B", ids["sleep"])
        ga = until_running(a_id) if a_id else None
        gb = until_running(b_id) if b_id else None
        expect(ga is not None and ga.state == "running" and gb is not None and gb.state == "running",
               f"L5 A and B are running within 120 s ({ga and ga.state}, {gb and gb.state})")
        res, evs, items = list_call(state="running")
        got_ids = [r.id for r in res]
        expect(len(evs) >= 1 and parse_qs(evs[0]["query"]) == {"state": ["running"]},
               f"L5 list(state='running') sends exactly state=running ({[e['query'] for e in evs]})")
        expect(a_id in got_ids and b_id in got_ids and all(r.state == "running" for r in res),
               f"L5 the running list holds A and B and only running runs ({len(res)} runs, states {sorted({r.state for r in res})})")
        expect(fail_id not in got_ids and pend_id not in got_ids,
               "L5 the failed run and the pending run are not in the running list")
        expect(not listing_equals(res, items), f"L5 the running list equals the raw answer of the same request ({listing_equals(res, items)})")
        res, evs, items = list_call(job_id=ids["sleep"], state="running")
        expect(sorted(r.id for r in res) == sorted(filter(None, [a_id, b_id])) and not listing_equals(res, items),
               f"L5 list(job_id=sleep, state=running) holds exactly A and B ({[r.id for r in res]})")
        res, evs, items = list_call(state="pending")
        expect(pend_id in [r.id for r in res] and all(r.state == "pending" for r in res) and not listing_equals(res, items),
               f"L5 the pending list holds the run of pend ({[r.id for r in res]})")
        # cancel A
        a_machine = None
        if a_id:
            raw_a = raw_run(a_id)
            a_machine = [a.get("machine_id") for a in raw_a.get("attempts", [])][-1:] or [None]
            mark = len(proxy.events)
            value, exc = attempt(lambda: client.jobs.runs.cancel(a_id))
            evs = [e for e in proxy.events[mark:] if e["path"] == f"/v3/runs/{a_id}:cancel"]
            expect(value is None and exc is None, f"L5 cancel returns None ({value!r}, {cname(exc)})")
            expect(len(evs) == 1 and evs[0]["status"] == 200 and evs[0].get("answer", {}).get("id") == a_id,
                   f"L5 the daemon answered the cancel with 200 and the run {a_id} ({[(e['status'], e.get('answer', {}).get('id')) for e in evs]})")
            ended = wait_for(a_run, a_id, "L5 cancelled")
            raw = raw_run(a_id)
            expect(ended is not None and ended.state == "cancelled" and raw["state"] == "cancelled",
                   f"L5 wait returns the run cancelled, raw state {raw['state']!r} ({ended and ended.state})")
            expect(raw["exit_code"] is None and raw["finished_at"] is not None and raw["message"] is not None,
                   f"L5 raw cancelled run: exit_code {raw['exit_code']!r}, finished_at {raw['finished_at']!r}, message {raw['message']!r}")
            first = client.jobs.runs.get(a_id)
            value2, exc2 = attempt(lambda: client.jobs.runs.cancel(a_id))
            second = client.jobs.runs.get(a_id)
            expect(value2 is None and exc2 is None and first.state == "cancelled"
                   and [(f, getattr(first, f)) for f in first.__dataclass_fields__ if f != "usage"]
                   == [(f, getattr(second, f)) for f in second.__dataclass_fields__ if f != "usage"],
                   f"L5 a second cancel returns None and leaves the run unchanged ({cname(exc2)}, {second.state})")
            left = []
            end = time.monotonic() + 60
            while time.monotonic() < end:
                left = [m for m in ("m1", "m2", "m3", "m4")
                        if a_id in live.mx(m, "docker", "ps", "-a", "--format", "{{.Names}}", check=False)]
                if not left:
                    break
                time.sleep(2)
            expect(not left, f"L5 no container of the cancelled run is left on any machine within 60 s (left on {left})")
        if b_id:
            gb2 = client.jobs.runs.get(b_id)
            expect(gb2.state == "running", f"L5 B is still running after the cancel of A ({gb2.state})")

        # L1: the idle window of the manual job
        wait_left = 150 - (time.monotonic() - T0)
        if wait_left > 0:
            say(f"L1: waiting {wait_left:.0f} s more for the 150 s window")
            time.sleep(wait_left)
        stop.set()
        thread.join(timeout=30)
        elapsed = time.monotonic() - T0
        counts = [s[1] for s in samples]
        expect(elapsed >= 150 and len(counts) >= 28 and max(counts or [1]) == 0,
               f"L1 window {elapsed:.0f} s: {len(counts)} samples every 5 s of the raw run list of the manual job, max {max(counts or [-1])} runs "
               f"({len(sample_errors)} failed samples)")
        last = samples[-1] if samples else None
        expect(last is not None and "schedule" in last[2],
               f"L1 positive control: the scheduled job has runs with trigger schedule at the last sample ({last and (last[2], last[3])})")
        sdk_empty, exc = attempt(lambda: client.jobs.runs.list(job_id=ids["man"]))
        expect(exc is None and sdk_empty == [] and raw_list(job_id=ids["man"]) == [],
               f"L1 just before the first trigger the SDK list and the raw list of the manual job are empty ({cname(exc)})")

        # L2: three triggers
        man = [trigger(f"L2 trigger {i + 1}", ids["man"]) for i in range(3)]
        man_ids = [real for _, real in man if real]
        expect(len(man_ids) == 3 and len(set(man_ids)) == 3 and len({r.id for r, _ in man if r is not None}) == 3,
               f"L2 3 triggers returned 3 distinct ids ({[r.id for r, _ in man if r is not None]})")
        res, evs, items = list_call(job_id=ids["man"])
        expect(sorted(r.id for r in res) == sorted(man_ids) and len(res) == 3 and len({r.id for r in res}) == 3
               and parse_qs(evs[0]["query"]) == {"job_id": [ids["man"]]},
               f"L2 list(job_id) right after holds exactly the 3 triggered ids, each once ({[r.id for r in res]})")
        raw_ids = [r["id"] for r in raw_list(job_id=ids["man"])]
        expect(sorted(raw_ids) == sorted(man_ids) and len(raw_ids) == 3,
               f"L2 the raw list of the daemon holds exactly those 3 ids ({raw_ids})")
        for i, (run, real) in enumerate(man):
            if real:
                done = wait_for(run, real, f"L2 run {i + 1}", "2m")
                expect(done is not None and done.state == "succeeded" and done.exit_code == 0 and done.finished_at is not None,
                       f"L2 run {i + 1} succeeded with exit_code 0 and finished_at ({done and (done.state, done.exit_code)})")
        end = time.monotonic() + 60
        while time.monotonic() < end and not all((raw_run(i).get("usage") or {}).get("complete") for i in man_ids):
            time.sleep(2)
        settled = all((raw_run(i).get("usage") or {}).get("complete") for i in man_ids)
        say(f"L2: usage complete for all 3 at compare time: {settled}")
        res, evs, items = list_call(job_id=ids["man"])
        by_id = {r.id: r for r in res}
        for i, real in enumerate(man_ids):
            got = client.jobs.runs.get(real)
            raw = raw_run(real)
            expect(got == by_id.get(real), f"L2 get({real}) equals its list entry (dataclass equality)")
            expect(not matches(got, raw), f"L2 get({real}) equals the raw GET /v3/runs/{real} ({matches(got, raw)})")
            expect(by_id.get(real) is not None and not matches(by_id[real], next(x for x in items if x["id"] == real)),
                   f"L2 the list entry of {real} equals the raw list entry")

        # L3: get sends a request each call
        if man_ids:
            rid = man_ids[0]
            mark = len(proxy.events)
            fives = [client.jobs.runs.get(rid) for _ in range(5)]
            evs = [e for e in proxy.events[mark:] if e["path"] != "/v3/info"]
            expect(len(evs) == 5 and all(e["method"] == "GET" and e["path"] == f"/v3/runs/{rid}" for e in evs),
                   f"L3 five get calls made {len(evs)} requests GET /v3/runs/{rid} at the proxy")
            raw = raw_run(rid)
            expect(all(not matches(g, raw) for g in fives) and all(g == fives[0] for g in fives),
                   "L3 the five results equal the raw answer")

        # skipped: the scheduled job's second occurrence
        end = T0 + 300
        while time.monotonic() < end and not [r for r in raw_list(job_id=ids["sched"]) if r["state"] == "skipped"]:
            time.sleep(5)
        skipped = [r for r in raw_list(job_id=ids["sched"]) if r["state"] == "skipped"]
        say(f"skipped runs of the scheduled job at t0 + {time.monotonic() - T0:.0f} s: {len(skipped)}")
        # L9: pause
        mark = len(proxy.events)
        value, exc = attempt(lambda: client.jobs.pause(ids["sched"]))
        evs = [e for e in proxy.events[mark:] if e["path"] == f"/v3/jobs/{ids['sched']}:pause"]
        expect(value is None and exc is None and len(evs) == 1 and evs[0]["status"] == 200,
               f"L9 pause returns None, daemon status {[e['status'] for e in evs]} ({cname(exc)})")
        expect(client.jobs.get(ids["sched"]).paused is True and raw_get(f"/v3/jobs/{ids['sched']}")[1].get("paused") is True,
               "L9 jobs.get(...).paused is True and the raw paused is true")

        # L8: an unknown run
        c_run, c_id = trigger("L8 C", ids["sleep"])
        gc = until_running(c_id) if c_id else None
        c_machine = None
        if c_id and gc is not None and gc.state == "running":
            att = raw_run(c_id).get("attempts") or []
            c_machine = att[-1].get("machine_id") if att else None
        if c_machine:
            n = int(c_machine, 16)
            if f"m{n}" == up["m"]:
                up["m"] = "m2"
                close(admin)
                admin = nca.Cluster(f"https://{up_ip()}:{live.ADMIN_PORT}", api_key=admin_key)
                say("L8: the run is on m1: the proxy and my reads go to m2 from here")
            box = live.container(f"m{n}")
            say(f"L8: docker pause {box}")
            subprocess.run(["docker", "pause", box], check=True, capture_output=True)
            paused_machine.append(box)
            end = time.monotonic() + 240
            state_c = None
            while time.monotonic() < end:
                try:
                    state_c = raw_run(c_id)["state"]
                except Exception:  # noqa: BLE001
                    state_c = None
                if state_c == "unknown":
                    break
                time.sleep(5)
            say(f"L8: raw state of C is {state_c!r} {time.monotonic() - (end - 240):.0f} s after the pause")
            expect(state_c == "unknown", f"L8 the raw state of C reaches unknown within 240 s of the pause ({state_c!r})")
        else:
            expect(False, f"L8 C did not start running on a machine ({gc and gc.state}, machine {c_machine})")

        # L6: each of the 7 states
        made = {"succeeded": man_ids, "failed": [fail_id], "cancelled": [a_id], "running": [b_id], "pending": [pend_id],
                "skipped": [r["id"] for r in skipped], "unknown": [c_id]}
        total = 0
        for s in STATES:
            res, evs, items = list_call(state=s)
            total += len(res)
            raw_s = [r["id"] for r in raw_list(state=s)]
            want = [x for x in made[s] if x]
            expect(len(evs) >= 1 and parse_qs(evs[0]["query"]) == {"state": [s]},
                   f"L6 list(state={s!r}) sends exactly state={s} ({[e['query'] for e in evs]})")
            expect(all(type(r) is nca.JobRun and r.state == s for r in res) and len(res) > 0 and not listing_equals(res, items),
                   f"L6 {s}: {len(res)} runs, all in state {s}, equal to the raw answer of the same request ({listing_equals(res, items)[:2]})")
            expect(bool(want) and set(want) <= {r.id for r in res},
                   f"L6 {s}: the list holds the run(s) made for the state ({len(want)} expected: {want[:3]})")
            if s in ("succeeded", "failed", "cancelled"):
                expect(sorted(r.id for r in res) == sorted(raw_s), f"L6 {s}: the SDK list equals my own raw list as a set ({len(res)} vs {len(raw_s)})")
            else:
                expect({r.id for r in res} <= set(raw_s), f"L6 {s}: my own raw list contains every id of the SDK list ({len(res)} in {len(raw_s)})")
        res_all, evs, items = list_call()
        raw_all = raw_list()
        expect(total == len(raw_all) and len(res_all) == len(raw_all) and len({r.id for r in res_all}) == len(res_all),
               f"L6 the 7 state lists hold {total} runs, the unfiltered raw list {len(raw_all)}, the SDK list {len(res_all)}")
        expect(set(man_ids).isdisjoint(r.id for r in list_call(state="running")[0]),
               "L6 the running list holds none of the succeeded runs")

        # L7: limit
        res, evs, items = list_call(limit=2)
        top2 = [r["id"] for r in raw_list()[:2]]
        expect(len(raw_all) >= 7 and len(res) == 2 and parse_qs(evs[0]["query"]) == {"limit": ["2"]} and len(items) == 2,
               f"L7 list(limit=2) returns {len(res)} runs, the proxy shows {[e['query'] for e in evs]}, the raw answer holds {len(items)} items "
               f"({len(raw_all)} runs exist)")
        expect([r.id for r in res] == top2 and not listing_equals(res, items),
               f"L7 the 2 runs equal the first 2 of the raw unlimited list ({[r.id for r in res]} vs {top2})")
        res, evs, items = list_call(job_id=ids["man"], limit=1)
        newest = max(raw_list(job_id=ids["man"]), key=lambda r: (r["created_at"], r["id"]))["id"]
        expect(len(res) == 1 and res[0].id == newest, f"L7 list(job_id=man, limit=1) returns the newest man run ({[r.id for r in res]} vs {newest})")
        res, evs, items = list_call(job_id=ids["man"], limit=100)
        expect(len(res) == 3, f"L7 list(job_id=man, limit=100) returns {len(res)} runs (3 expected)")
        res, evs, items = list_call(limit=1000)
        expect(len(res) == len(raw_list()), f"L7 list(limit=1000) returns {len(res)} runs, the raw list {len(raw_list())}")

        # L9: resume
        mark = len(proxy.events)
        value, exc = attempt(lambda: client.jobs.resume(ids["sched"]))
        evs = [e for e in proxy.events[mark:] if e["path"] == f"/v3/jobs/{ids['sched']}:resume"]
        expect(value is None and exc is None and len(evs) == 1 and evs[0]["status"] == 200,
               f"L9 resume returns None, daemon status {[e['status'] for e in evs]} ({cname(exc)})")
        expect(client.jobs.get(ids["sched"]).paused is False and raw_get(f"/v3/jobs/{ids['sched']}")[1].get("paused") is False,
               "L9 jobs.get(...).paused is False and the raw paused is false")

        # unpause before the sweep
        for box in list(paused_machine):
            subprocess.run(["docker", "unpause", box], capture_output=True)
            paused_machine.remove(box)
            say(f"L8: docker unpause {box}")
        time.sleep(5)

        # L3: every settled terminal run: get equals its list entry
        everything = client.jobs.runs.list()
        now_ms = int(time.time() * 1000)
        compared = young = 0
        mismatch = []
        for entry in everything:
            if entry.state not in TERMINAL:
                continue
            if entry.finished_at is None or now_ms - ms_of(entry.finished_at) < 60000:
                young += 1
                continue
            compared += 1
            if client.jobs.runs.get(entry.id) != entry:
                mismatch.append(entry.id)
        expect(not mismatch, f"L3 get equals the list entry for all {compared} terminal runs finished 60 s ago or more ({young} younger left out; "
                              f"unequal: {mismatch})")
    finally:
        for box in paused_machine:
            subprocess.run(["docker", "unpause", box], capture_output=True)
        stop_all = locals().get("stop")
        if stop_all is not None:
            stop_all.set()
        # cleanup: cancel what is unfinished, then remove the jobs
        try:
            if "dep" in locals() and dep is not None:
                attempt(lambda: admin.jobs.pause(ids["sched"]))   # no new occurrence while the runs are cancelled
                for run in admin.jobs.runs.list():
                    if run.job_id.startswith(P) and run.state not in TERMINAL:
                        admin.jobs.runs.cancel(run.id)
                end = time.monotonic() + 120
                while time.monotonic() < end:
                    left = [r for r in admin.jobs.runs.list() if r.job_id.startswith(P) and r.state not in TERMINAL]
                    if not left:
                        break
                    time.sleep(3)
                say(f"cleanup: unfinished runs left {len([r for r in admin.jobs.runs.list() if r.job_id.startswith(P) and r.state not in TERMINAL])}")
                for job_id in ids.values():
                    attempt(lambda: admin.jobs.remove(job_id))
                say(f"cleanup: jobs left {[j.id for j in admin.jobs.list() if j.id.startswith(P)]}")
        except Exception as exc3:  # noqa: BLE001
            say(f"cleanup problem: {cname(exc3)} {str(exc3)[:200]}")
        PROXY_LOG.extend(proxy.events)
        say(f"live: {len(proxy.events)} requests recorded at the proxy; load {open('/proc/loadavg').read().strip()}")
        close(client)
        close(admin)
        proxy.ep.stop()
        say(f"live: samples of the idle window: {len(locals().get('samples', []))}")
        if "samples" in locals():
            with open(OUT / "samples.tsv", "w", encoding="utf-8") as f:
                f.write("t_s\tmanual_job_runs\tscheduled_job_triggers\tscheduled_job_states\n")
                for t, n, trig, sts in samples:
                    f.write(f"{t}\t{n}\t{','.join(trig)}\t{','.join(sts)}\n")


def main() -> int:
    say(f"python {sys.version.split()[0]}; sdk {E.os.environ.get('NCA_SDK_SRC') or 'sdk/python/src of this clone'}")
    if "scripted" in PARTS:
        guard("scripted", scripted)
    if "live" in PARTS:
        guard("live", live_part)
    with open(OUT / "expect.tsv", "w", encoding="utf-8") as f:
        for row in ROWS:
            f.write(("ok" if row["ok"] else "FAIL") + "\t" + row["what"].replace("\t", " ") + "\n")
    with gzip.open(OUT / "proxy-log.jsonl.gz", "wt", encoding="utf-8") as f:
        for event in PROXY_LOG:
            f.write(json.dumps(event) + "\n")
    with open(OUT / "scripted-log.jsonl", "w", encoding="utf-8") as f:
        for event in SCRIPTED_LOG:
            f.write(json.dumps(event) + "\n")
    say(f"{len(ROWS)} expectations, {len(FAILS)} failed")
    for item in FAILS:
        say(f"  FAIL {item}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    sys.exit(main())
