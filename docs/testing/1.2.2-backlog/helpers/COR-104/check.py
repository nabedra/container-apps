#!/usr/bin/env python3
"""COR-104: route and cron run events follow causes, on a live cluster (Docker machines of ``~/nca123/bin/live``).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 20 | --seed-list 99] [--wave 10] [--out DIR]

The expectations are in ``expectations.md`` and were committed before the first run; this file carries them out.
Each seed runs one scripted scenario on its own ids: an app with one pod behind a route (real ingress on port 80 of the
ingress machines), three manual job runs (one succeeds, one is retried once and fails, one is cancelled) and one scheduled
job run; the app's readiness probe fails for 60 s; a second route is added by a deploy and dropped by the next; the app is
removed. The events of the ``route`` and ``run`` scopes (and the app's ``app.created|updated|deleted``) are then compared
with the expected multiset per type and per subject.

The admin key is read in memory from the live work directory and is never printed or written. Exit 0 when every
expectation of every seed holds (rows named ``B:`` are informational and do not count).
"""

from __future__ import annotations

import argparse
import collections
import concurrent.futures as cf
import gzip
import http.client
import json
import os
import random
import ssl
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=20)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness shake-out)")
ap.add_argument("--wave", type=int, default=10, help="seeds run at the same time")
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "COR-104"))
ARGS = ap.parse_args()

import live  # noqa: E402

OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()
ROWS: list[dict] = []
KEY = live.api_key()  # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
CONTROLLERS = ["m1", "m2", "m4"]
INGRESS = ["m1", "m2"]
JOBS = ["ok", "retry", "cancel", "sched"]
RUN_KEYS = {"run_id", "job_id", "attempt", "exit_code", "message"}
ROUTE_KEYS = {"app_id", "route_id", "domain", "path"}

HSCRIPT = """#!/bin/sh
case "$QUERY_STRING" in
  *probe=ready*) if [ -e /tmp/until ] && [ "$(date +%s)" -lt "$(cat /tmp/until)" ]; then echo "Status: 503 Service Unavailable"; echo "Content-Type: text/plain"; echo; echo notready; exit 0; fi;;
esac
echo "Content-Type: text/plain"
echo
echo ok
"""
CSCRIPT = """#!/bin/sh
echo "Content-Type: text/plain"
echo
n=${QUERY_STRING#fail=}
echo $(( $(date +%s) + n )) > /tmp/until
echo "not ready for $n s"
"""
WEB_CMD = ("mkdir -p /www/cgi-bin; printf '%s' \"$H\" > /www/cgi-bin/h; printf '%s' \"$C\" > /www/cgi-bin/ctl; "
           "chmod +x /www/cgi-bin/h /www/cgi-bin/ctl; echo hello > /www/index.html; exec httpd -f -p 8080 -h /www")
JOB_CMD = {
    "ok": "sleep 3; exit 0",
    "retry": "sleep 3; exit 3",
    "cancel": "trap 'exit 143' TERM; sleep 600 & wait",
    "sched": "sleep 3; exit 0",
}
FAIL_SECONDS = 60


def load():
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def expect(seed, name, cond, detail="", info=False):
    cond = bool(cond)
    with LOCK:
        ROWS.append(dict(seed=seed, name=name, ok=cond, detail=detail, info=info))
    say(("OK" if cond else "FAIL") if not info else ("INFO" if cond else "INFO-NO"), seed=seed, name=name, detail=detail)
    return cond


# ------------------------------------------------------------------------------------------------ API
def call(machine, method, path, body=None, tries=4):
    last = None
    for _ in range(tries):
        try:
            c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
            headers = {"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3", "Content-Type": "application/json"}
            c.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, (json.loads(data) if data else None)
        except (OSError, http.client.HTTPException, ValueError) as e:
            last = e
            time.sleep(0.5)
    raise last


def head(machine="m1"):
    c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=30)
    try:
        c.request("GET", "/v3/events?follow=true", headers={"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3"})
        r = c.getresponse()
        return int(r.getheader("X-NCA-Event-Cursor"))
    finally:
        c.close()


def read_events(machine, cursor):
    """Every event after ``cursor``, all pages."""
    items, token = [], None
    while True:
        q = "/v3/events?limit=1000&" + (f"cursor={cursor}" if token is None else "page_token=" + urllib.parse.quote(token, safe=""))
        st, js = call(machine, "GET", q)
        if st != 200:
            raise RuntimeError(f"events: {st}")
        items += js["items"]
        token = js.get("next_page_token")
        if not token:
            return items


def ingress_get(machine, host, path, timeout=5):
    c = http.client.HTTPConnection(live.ip_of(machine), 80, timeout=timeout)
    try:
        c.request("GET", path, headers={"Host": host, "Connection": "close"})
        r = c.getresponse()
        return r.status, r.read()[:100].decode("latin-1")
    except OSError as e:
        return None, repr(e)
    finally:
        c.close()


def wait_for(description, fn, timeout, every=1.0):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = fn()
        except (OSError, RuntimeError, http.client.HTTPException, KeyError, ValueError):
            last = None
        if last:
            return last
        time.sleep(every)
    raise TimeoutError(f"{description}: not true after {timeout} s")


def web_spec(web, domains):
    return {"kind": "app", "spec": {
        "id": web, "image": IMAGE, "command": ["sh", "-c", WEB_CMD], "env": {"H": HSCRIPT, "C": CSCRIPT},
        "port": 8080, "health": "/cgi-bin/h", "reserved_cpu": 0.05, "reserved_memory": "32Mi", "scale": 1,
        "stop_timeout": "2s", "routes": [{"domain": d, "path": "/", "https": False} for d in domains]}}


def job_spec(jid, kind):
    s = {"id": jid, "image": IMAGE, "command": ["sh", "-c", JOB_CMD[kind]], "reserved_cpu": 0.05,
         "reserved_memory": "32Mi", "stop_timeout": "2s"}
    if kind == "retry":
        s["retries"] = 1
    if kind == "sched":
        s["schedule"] = "* * * * *"
    return {"kind": "job", "spec": s}


# ------------------------------------------------------------------------------------------------ one seed
def ids_of(n):
    web = f"c104-s{n:02d}-web"
    return web, {k: f"c104-s{n:02d}-{k}" for k in JOBS}, f"s{n:02d}-a.c104.test", f"s{n:02d}-b.c104.test"


def run_seed(n, c0):
    rng = random.Random(n)
    web, jobs, da, db = ids_of(n)
    ctl = lambda: rng.choice(CONTROLLERS)  # noqa: E731
    ing = rng.choice(INGRESS)
    order = rng.sample(["ok", "retry", "cancel"], 3)
    pause = lambda: time.sleep(rng.uniform(0, 3))  # noqa: E731
    raw = dict(seed=n, web=web, jobs=jobs, domains=[da, db], ingress=ing, trigger_order=order, calls=[], t={},
               load_start=load(), error=None, runs={}, polls=[])
    t0 = time.monotonic()
    mark = lambda k: raw["t"].__setitem__(k, round(time.monotonic() - t0, 2))  # noqa: E731

    def api(method, path, body=None):
        m = ctl()
        st, js = call(m, method, path, body)
        raw["calls"].append([method, path, m, st])
        return st, js

    def evs():
        return read_events(ctl(), c0)

    def mine(es):
        return [e for e in es if e["app_id"] == web or (e["data"] or {}).get("job_id") in jobs.values()
                or (e["data"] or {}).get("app_id") == web]

    def has(es, typ, domain=None, **match):
        out = []
        for e in mine(es):
            if e["type"] != typ:
                continue
            if domain is not None and e["data"].get("domain") != domain:
                continue
            out.append(e)
        return out

    stop_sched = threading.Event()

    def sched_watcher():
        try:
            deadline = time.monotonic() + 200
            while time.monotonic() < deadline and not stop_sched.is_set():
                st, js = call(rng_ctl_sched, "GET", f"/v3/runs?job_id={jobs['sched']}")
                done = [r for r in js["items"] if r["state"] in ("succeeded", "failed", "cancelled", "skipped")]
                if done:
                    st2, _ = call(rng_ctl_sched, "POST", f"/v3/jobs/{jobs['sched']}:pause", {})
                    mark("sched_paused")
                    raw["sched_pause_status"] = st2
                    return
                time.sleep(1)
            raw["sched_pause_status"] = "timeout"
        except Exception as e:  # noqa: BLE001
            raw["sched_pause_status"] = repr(e)

    rng_ctl_sched = rng.choice(CONTROLLERS)
    try:
        # 1. jobs and the app with route a
        st, js = api("POST", "/v3/deploy", {"resources": [job_spec(jobs[k], k) for k in JOBS]})
        assert st == 200, ("jobs deploy", st, js)
        mark("jobs_deployed")
        watcher = threading.Thread(target=sched_watcher, daemon=True)
        watcher.start()
        st, js = api("POST", "/v3/deploy", {"resources": [web_spec(web, [da])]})
        assert st == 200, ("web deploy", st, js)
        mark("web_deployed")
        # 2. route a is served by the ingress and committed
        wait_for("route a serves", lambda: ingress_get(ing, da, "/index.html")[0] == 200, 240)
        mark("a_serves")
        wait_for("route.ready a", lambda: has(evs(), "route.ready", da), 60)
        mark("a_ready_event")
        pause()
        # 3. the three manual runs
        for k in order:
            st, js = api("POST", f"/v3/jobs/{jobs[k]}/runs", {})
            assert st == 201, ("trigger", k, st, js)
            raw["runs"][k] = js["id"]
            pause()
        mark("triggered")
        wait_for("cancel run running", lambda: call(ctl(), "GET", f"/v3/runs/{raw['runs']['cancel']}")[1]["state"] == "running", 120)
        time.sleep(rng.uniform(1, 3))
        st, js = api("POST", f"/v3/runs/{raw['runs']['cancel']}:cancel", {})
        assert st == 200, ("cancel", st, js)
        mark("cancelled")

        def runs_done():
            for k in ("ok", "retry", "cancel"):
                if call(ctl(), "GET", f"/v3/runs/{raw['runs'][k]}")[1]["state"] not in ("succeeded", "failed", "cancelled"):
                    return False
            return True
        wait_for("three runs finished", runs_done, 150)
        mark("runs_done")
        # 4. the readiness probe fails for 60 s behind the route
        pre = ingress_get(ing, da, "/index.html")
        st, body = ingress_get(ing, da, f"/cgi-bin/ctl?fail={FAIL_SECONDS}")
        t_fail = time.monotonic()
        raw["ctl_answer"] = [st, body]
        assert st == 200, ("ctl", st, body)
        seen = []
        first503 = first200 = None
        while time.monotonic() - t_fail < 240:
            s, _ = ingress_get(ing, da, "/index.html")
            seen.append([round(time.monotonic() - t_fail, 1), s])
            if s == 503 and first503 is None:
                first503 = time.monotonic() - t_fail
            if s == 200 and first503 is not None:
                first200 = time.monotonic() - t_fail
                break
            time.sleep(2)
        raw["polls"] = seen
        raw["route_pre"] = pre[0]
        raw["first503_s"] = None if first503 is None else round(first503, 1)
        raw["first200_after_s"] = None if first200 is None else round(first200, 1)
        mark("recovered")
        other = [m for m in INGRESS if m != ing][0]
        raw["route_other_ingress_after"] = ingress_get(other, da, "/index.html")[0]
        wait_for("route.failed a", lambda: has(evs(), "route.failed", da), 60)

        def ready_after_failure():
            es = evs()
            failed = has(es, "route.failed", da)[0]["id"]
            return any(e["type"] == "app.ready" and e["app_id"] == web and e["id"] > failed for e in es)
        wait_for("app.ready after the failure", ready_after_failure, 90)
        mark("failed_event_and_app_ready")
        pause()
        # 5. a deploy adds route b
        st, js = api("POST", "/v3/deploy", {"resources": [web_spec(web, [da, db])]})
        assert st == 200, ("add b", st, js)
        mark("b_added")
        wait_for("route.ready b", lambda: has(evs(), "route.ready", db), 120)
        mark("b_ready_event")
        raw["b_served"] = ingress_get(ing, db, "/index.html")[0]
        pause()
        # 6. the next deploy drops it
        st, js = api("POST", "/v3/deploy", {"resources": [web_spec(web, [da])]})
        assert st == 200, ("drop b", st, js)
        wait_for("second app.updated", lambda: len(has(evs(), "app.updated")) >= 2, 60)
        mark("b_dropped")
        time.sleep(5 + rng.uniform(0, 3))
        # 7. the app is removed
        st, js = api("DELETE", f"/v3/apps/{web}")
        assert st == 200, ("remove", st, js)
        wait_for("app.deleted", lambda: has(evs(), "app.deleted"), 90)
        mark("removed")
        time.sleep(8)
        # 8. the jobs: one run each, then removal
        watcher.join(timeout=120)
        for k in JOBS:
            st, js = call(ctl(), "GET", f"/v3/runs?job_id={jobs[k]}")
            raw.setdefault("api_runs", {})[k] = js["items"]
        st, js = call(ctl(), "GET", f"/v3/jobs/{jobs['sched']}")
        raw["sched_job"] = {kk: js.get(kk) for kk in ("id", "paused", "schedule")}
    except Exception as e:  # noqa: BLE001
        raw["error"] = f"{type(e).__name__}: {e}"
        say("SEED-ERROR", seed=n, error=raw["error"])
    finally:
        stop_sched.set()
        for k in JOBS:
            for _ in range(20):
                try:
                    st, js = call(ctl(), "DELETE", f"/v3/jobs/{jobs[k]}")
                    if st in (200, 404):
                        break
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(3)
        try:
            call(ctl(), "DELETE", f"/v3/apps/{web}")
        except Exception:  # noqa: BLE001
            pass
        raw["load_end"] = load()
        mark("end")
    return raw


# ------------------------------------------------------------------------------------------------ expectations
def expected_for(n, reading="A"):
    web, jobs, da, db = ids_of(n)
    exp = collections.Counter()
    exp[("route.ready", da)] += 1
    exp[("route.ready", db)] += 1
    exp[("route.failed", da)] += 1 if reading == "A" else 2
    exp[("app.created", "web")] += 1
    exp[("app.updated", "web")] += 2
    exp[("app.deleted", "web")] += 1
    exp[("run.started", "ok")] += 1
    exp[("run.succeeded", "ok")] += 1
    exp[("run.started", "retry")] += 2
    exp[("run.failed", "retry")] += 1
    exp[("run.started", "cancel")] += 1
    exp[("run.cancelled", "cancel")] += 1
    exp[("run.started", "sched")] += 1
    exp[("run.succeeded", "sched")] += 1
    return exp


def subject_of(e, web, jobs):
    t, d = e["type"], e["data"] or {}
    if t.startswith("run."):
        for k, v in jobs.items():
            if d.get("job_id") == v or d.get("cron_id") == v:
                return k
        return "?" + str(d.get("job_id") or d.get("cron_id"))
    if t.startswith("route."):
        return d.get("domain")
    return "web"


def observed_for(n, events):
    web, jobs, da, db = ids_of(n)
    obs = collections.Counter()
    picked = []
    for e in events:
        t = e["type"]
        d = e["data"] or {}
        own = (e["app_id"] == web or d.get("app_id") == web or d.get("job_id") in jobs.values()
               or d.get("cron_id") in jobs.values())
        if not own:
            continue
        if t.startswith("route.") or t.startswith("run.") or t.startswith("job.") or t in ("app.created", "app.updated", "app.deleted"):
            obs[(t, subject_of(e, web, jobs))] += 1
            picked.append(e)
    return obs, picked


def diff(exp, obs, scope=None):
    def keep(k):
        return scope is None or k[0].startswith(scope)
    missing = {f"{k[0]} {k[1]}": exp[k] - obs[k] for k in exp if keep(k) and exp[k] > obs[k]}
    extra = {f"{k[0]} {k[1]}": obs[k] - exp[k] for k in obs if keep(k) and obs[k] > exp[k]}
    return missing, extra


def evaluate(raw, events):
    n = raw["seed"]
    web, jobs, da, db = ids_of(n)
    exp_a, exp_b = expected_for(n, "A"), expected_for(n, "B")
    obs, picked = observed_for(n, events)
    raw["expected"] = {f"{k[0]} {k[1]}": v for k, v in sorted(exp_a.items())}
    raw["observed"] = {f"{k[0]} {k[1]}": v for k, v in sorted(obs.items())}
    raw["observed_events"] = [{k: e[k] for k in ("id", "type", "app_id", "machine_id", "timestamp", "data")} for e in picked]
    expect(n, "scenario completed without error", raw["error"] is None, raw["error"] or "")
    # the multiset, per scope
    for label, scopes in (("route", "route."), ("run", "run."), ("app", "app.")):
        m, x = diff(exp_a, obs, scopes)
        expect(n, f"multiset {label}: 0 missing and 0 extra", not m and not x, f"missing={m} extra={x}")
        if label == "route":
            mb, xb = diff(exp_b, obs, scopes)
            expect(n, "B: multiset route (reading B: removal also commits route.failed)", not mb and not xb,
                   f"missing={mb} extra={xb}", info=True)
    m, x = diff(exp_a, obs)
    raw["missing_total"], raw["extra_total"] = sum(m.values()), sum(x.values())
    expect(n, "multiset all: 0 missing and 0 extra", not m and not x, f"missing={m} extra={x}")
    # forbidden types
    bad = [e["type"] for e in picked if e["type"] in ("route.created", "route.deleted") or e["type"].startswith("job.")]
    expect(n, "no route.created, route.deleted or job.* event", not bad, str(bad))
    # data keys and subjects
    rr = [e for e in picked if e["type"].startswith("route.")]
    keys_ok = all(set(e["data"]) == ROUTE_KEYS | ({"message"} if e["type"] == "route.failed" else set()) for e in rr)
    expect(n, "route events have the data keys app_id, route_id, domain, path (+message on failed)", keys_ok,
           str(sorted({tuple(sorted(e['data'])) for e in rr})))
    expect(n, "route events name the web app in app_id and in data", all(e["app_id"] == web and e["data"]["app_id"] == web for e in rr))
    expect(n, "route.failed carries a message", all(e["data"].get("message") for e in rr if e["type"] == "route.failed"))
    rid = collections.defaultdict(set)
    for e in rr:
        rid[e["data"]["domain"]].add(e["data"].get("route_id"))
    expect(n, "one route_id per domain, different between a and b",
           all(len(v) == 1 for v in rid.values()) and len({next(iter(v)) for v in rid.values() if v}) == len(rid),
           str({k: sorted(v) for k, v in rid.items()}))
    ru = [e for e in picked if e["type"].startswith("run.")]
    expect(n, "run events have exactly the data keys run_id, job_id, attempt, exit_code, message",
           all(set(e["data"]) == RUN_KEYS for e in ru), str(sorted({tuple(sorted(e['data'])) for e in ru})))
    expect(n, "run events have app_id null", all(e["app_id"] is None for e in ru), str(sorted({str(e["app_id"]) for e in ru})))
    api_runs = raw.get("api_runs", {})
    ids_ok = True
    for k, jid in jobs.items():
        lst = api_runs.get(k, [])
        evids = {e["data"]["run_id"] for e in ru if e["data"].get("job_id") == jid}
        if len(lst) != 1 or evids != {lst[0]["id"]}:
            ids_ok = False
    expect(n, "run_id of every run event is the one run the API lists for that job", ids_ok,
           str({k: [r["id"] for r in v] for k, v in api_runs.items()}))
    # per run: attempts, terminal, exit codes
    per = {}
    for k, jid in jobs.items():
        es = sorted([e for e in ru if e["data"].get("job_id") == jid], key=lambda e: e["id"])
        started = [e for e in es if e["type"] == "run.started"]
        term = [e for e in es if e["type"] != "run.started"]
        per[k] = (started, term)
    want = {"ok": ("run.succeeded", 0, [1]), "retry": ("run.failed", 3, [1, 2]), "cancel": ("run.cancelled", None, [1]),
            "sched": ("run.succeeded", 0, [1])}
    for k, (ttype, code, attempts) in want.items():
        started, term = per[k]
        ok = (len(term) == 1 and term[0]["type"] == ttype and term[0]["data"].get("exit_code") == code
              and [e["data"].get("attempt") for e in started] == attempts
              and term[0]["data"].get("attempt") == attempts[-1]
              and all(s["id"] < term[0]["id"] for s in started)
              and all(s["data"].get("exit_code") is None for s in started))
        expect(n, f"run {k}: started per attempt {attempts}, one {ttype} (exit {code}, last attempt), terminal after every start", ok,
               str([(e["type"], e["data"].get("attempt"), e["data"].get("exit_code")) for e in sorted(per[k][0] + per[k][1], key=lambda e: e["id"])]))
    # order of the route and app events
    byt = collections.defaultdict(list)
    for e in picked:
        byt[(e["type"], (e["data"] or {}).get("domain"))].append(e["id"])
    a_ready, a_failed, b_ready = byt[("route.ready", da)], byt[("route.failed", da)], byt[("route.ready", db)]
    created, updated, deleted = byt[("app.created", None)], sorted(byt[("app.updated", None)]), byt[("app.deleted", None)]
    order_ok = (bool(created and a_ready and a_failed and b_ready and len(updated) == 2 and deleted)
                and created[0] < a_ready[0] < a_failed[0] < updated[0] < b_ready[0] < updated[1] < deleted[0])
    expect(n, "order: app.created < ready a < failed a < app.updated (add) < ready b < app.updated (drop) < app.deleted", order_ok,
           f"created={created} a_ready={a_ready} a_failed={a_failed} upd={updated} b_ready={b_ready} deleted={deleted}")
    # the live route
    r503 = raw.get("first503_s")
    r200 = raw.get("first200_after_s")
    expect(n, "ingress: 200 before the failure, 503 during it, 200 after it",
           raw.get("route_pre") == 200 and r503 is not None and r200 is not None,
           f"pre={raw.get('route_pre')} first503={r503}s first200_after={r200}s")
    # Not in expectations.md: one request to the other ingress machine at that instant and to route b right after its
    # route.ready; either machine may load a change a moment later than the machine that committed the event.
    expect(n, "INFO the other ingress machine answers 200 right after the first 200", raw.get("route_other_ingress_after") == 200,
           str(raw.get("route_other_ingress_after")), info=True)
    expect(n, f"the readiness failure lasted {FAIL_SECONDS} s: first 200 again no earlier than {FAIL_SECONDS} s after the request",
           r200 is not None and r200 >= FAIL_SECONDS - 1, f"first200_after={r200}s")
    expect(n, "INFO route b answers 200 on the seed's ingress machine right after route.ready b", raw.get("b_served") == 200,
           str(raw.get("b_served")), info=True)
    # API cross-check
    want_api = {"ok": ("succeeded", 1, 0), "retry": ("failed", 2, 3), "cancel": ("cancelled", 1, None), "sched": ("succeeded", 1, 0)}
    api_ok = True
    for k, (state, attempts, code) in want_api.items():
        lst = api_runs.get(k, [])
        if len(lst) != 1 or lst[0]["state"] != state or lst[0].get("exit_code") != code or len(lst[0].get("attempts", [])) != attempts:
            api_ok = False
    expect(n, "API: each job has exactly 1 run with the expected state, attempts and exit code (sched paused, one run)", api_ok and
           raw.get("sched_pause_status") == 200 and (raw.get("sched_job") or {}).get("paused") is True,
           str({k: [(r["state"], len(r.get("attempts", [])), r.get("exit_code")) for r in v] for k, v in api_runs.items()}) +
           f" pause={raw.get('sched_pause_status')} job={raw.get('sched_job')}")


# ------------------------------------------------------------------------------------------------ main
def main():
    seeds = [int(s) for s in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    started = time.time()
    leader0 = int(live.cli("m1", "cluster", "status")["leader_id"], 16)
    say("START", seeds=seeds, wave=ARGS.wave, load=load(), leader_at_start=f"m{leader0}", version=live.mx("m1", "nca", "--version").strip())
    c0 = head()
    say("CURSOR", c0=c0)
    raws = {}
    for i in range(0, len(seeds), ARGS.wave):
        wave = seeds[i:i + ARGS.wave]
        say("WAVE", seeds=wave, load=load())
        with cf.ThreadPoolExecutor(max_workers=len(wave)) as ex:
            for r in ex.map(lambda s: run_seed(s, c0), wave):
                raws[r["seed"]] = r
        say("WAVE-END", seeds=wave, load=load())
    time.sleep(15)
    leader1 = int(live.cli("m1", "cluster", "status")["leader_id"], 16)
    windows = {m: read_events(m, c0) for m in CONTROLLERS}
    for m, es in windows.items():
        with gzip.open(OUT / f"events-{m}.jsonl.gz", "wt") as f:
            for e in es:
                f.write(json.dumps(e, sort_keys=True) + "\n")
    ref = windows["m1"]
    proj = lambda es: json.dumps([[e["id"], e["type"], e["app_id"], e["machine_id"], e["data"]] for e in es], sort_keys=True)  # noqa: E731
    for r in raws.values():
        evaluate(r, ref)
    # global rows (seed 0)
    expect(0, "events after the first cursor are identical through m1, m2 and m4", proj(windows["m1"]) == proj(windows["m2"]) == proj(windows["m4"]),
           f"counts m1={len(windows['m1'])} m2={len(windows['m2'])} m4={len(windows['m4'])}")
    ids = [e["id"] for e in ref]
    expect(0, "event ids strictly increasing, no duplicate", all(a < b for a, b in zip(ids, ids[1:])), f"{len(ids)} events")
    types = collections.Counter(e["type"] for e in ref)
    forbidden = {t: c for t, c in types.items() if t in ("route.created", "route.deleted") or t.startswith("job.")}
    expect(0, "no route.created, route.deleted or job.* event in the window", not forbidden, str(forbidden))
    own = lambda e: any(  # noqa: E731
        (e["app_id"] or "").startswith(f"c104-s{n:02d}-") or str((e["data"] or {}).get("job_id", "")).startswith(f"c104-s{n:02d}-") or
        str((e["data"] or {}).get("cron_id", "")).startswith(f"c104-s{n:02d}-") for n in seeds)
    stray = [e for e in ref if (e["type"].startswith("route.") or e["type"].startswith("run.")) and not own(e)]
    expect(0, "no route.* or run.* event of a subject that is not a seed's (0 extra)", not stray, str([(e["id"], e["type"]) for e in stray][:10]))
    run_scope = sum(1 for e in ref if e["type"].startswith("route.") or e["type"].startswith("run."))
    summary = dict(seeds=seeds, leader_at_start=f"m{leader0}", leader_at_end=f"m{leader1}", events_in_window=len(ref), route_run_events=run_scope,
                   type_counts=dict(sorted(types.items())), load_end=load(), seconds=round(time.time() - started),
                   missing_by_seed={s: r.get("missing_total") for s, r in sorted(raws.items())},
                   extra_by_seed={s: r.get("extra_total") for s, r in sorted(raws.items())})
    with gzip.open(OUT / "seeds.jsonl.gz", "wt") as f:
        for s, r in sorted(raws.items()):
            f.write(json.dumps(r, sort_keys=True, default=str) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\tok\tinfo\tname\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{int(r['ok'])}\t{int(r['info'])}\t{r['name']}\t{r['detail'][:300]}\n")
    with open(OUT / "summary.json", "w") as f:
        json.dump(summary, f, indent=1, sort_keys=True)
    counted = [r for r in ROWS if not r["info"]]
    bad = [r for r in counted if not r["ok"]]
    say("SUMMARY", **{k: v for k, v in summary.items() if k not in ("type_counts",)})
    by_name = collections.Counter(r["name"] for r in bad)
    for name, c in sorted(by_name.items()):
        print(f"FAILED-ROW {c} of {len([r for r in counted if r['name'] == name])}: {name}", flush=True)
    print(f"RESULT {'PASS' if not bad else 'FAIL'}: {len(bad)} failures of {len(counted)} expectations over {len(seeds)} seeds "
          f"(informational rows not counted: {len(ROWS) - len(counted)})", flush=True)
    return 0 if not bad else 1


if __name__ == "__main__":
    sys.exit(main())
