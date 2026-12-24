#!/usr/bin/env python3
"""EDGE-301 on a live cluster: zero minimum needs an external total metric, other invalid policies are rejected.

Runs on the WSL host against a cluster made by ``up.sh`` (controllers m1, m2, m4, worker m3).
Usage: check.py OUT_DIR [--only tables|live] [--smoke] [--tag TAG]
(PYTHONPATH=<clone>/sdk/python/src or a patched copy of it; LIVE_PREFIX, LIVE_SUBNET_PREFIX).
The admin key is read by live.py and never printed.

How the record is read, and what is expected, fixed before the counted run:

* "In-process 3-node cluster" is the live cluster with its 3 controllers. Real clock. ``autoscale_interval`` is
  I = 4 s in the node config of all four machines; the apps of the liveness part set scale_up_cooldown
  U = 6 s and scale_down_cooldown D = 20 s. So the bounds are: wake within 2*I+U = 14 s of the push being sent,
  back to 0 within D+I = 24 s of the push of 0 being sent.
* "Validation error": the SDK's ``ValidationError`` (most of these are raised locally, before a request) and, sent
  as the same document to ``POST /v3/deploy`` with raw HTTPS, the daemon's ``400 invalid``. Both are run for every row.
* "Revision unchanged" / "rejected whole": the raw call carries a second, valid app in the same ``resources`` list,
  listed first. After a refusal the cluster revision is the same, and neither app exists.
* "CPU-only, memory-only, default-rule, mean-aggregation and source=app policies with min=0 are rejected": 1.2.2
  accepts ``min=0`` for an app with a route, so the rows of the record are run on apps with no route (both texts
  agree there), and rows R1 to R5 are run a second time with one route (``https`` false), where the record says
  "rejected" and release 1.2.2 says "accepted". The second run is reported and does not decide the exit status.
* Rows X1 to X3 (memory target 0 and 101, custom target 0) are sentences of the SPEC that the rejection table of
  the pass criteria does not list. They are reported apart and do not decide the exit status.
* "3 pods pending or running": 3 pods of ``apps.pods`` whose state is pending, pulling, starting, running or ready.
  "Back to 0 pods": ``apps.pods`` returns an empty list and ``desired_pods`` is 0.
* The liveness apps have no route and ``port`` null, the SDK's default reservations (0.25 CPU, 256 MiB) and a
  shell whose first command traps SIGTERM. One app for each rule set, all beside the rule queue (external, total,
  target 100): ``total`` (queue alone), ``cpu`` (cpu target 70), ``mean`` (lag: external, mean, target 100, a
  sample at its target), ``silent`` (the same rule, never a sample), ``memory`` (memory target 70). The five run
  at the same time, each is used in all 5 repeats, so each repeat after the first wakes an app put to sleep.
* A mean rule "cannot wake": on ``mean``, lag = 1000 alone (no queue sample before repeat 1, queue = 0 after
  repeat 5) keeps it at 0 pods for 2*I+U+I = 18 s. "Never changes the wake count": ``mean`` has lag = 1000 fresh
  at the moment of the wake; once 3 pods are seen lag is set to 100, its target, and stays there: it is **not**
  pushed to 0 with the queue. For every rule set the first count above 0 is 3, the count stays 3 until the push
  of 0, and the leader's log shows no other change of the count than 0 to 3 and 3 to 0.
* The push of 0 is sent U+I = 10 s (plus jd) after the 3 pods were seen, while scale_down_cooldown (20 s since the
  step to 3) is still running. So 0 pods must not come before that cooldown: in the leader's own log every step
  from 3 to 0 is at least D (less 0.1 s of log write time) after the step from 0 to 3.
* "0 pods wanted within D+I" (``desired_pods`` 0) and "no pod listed within D+I" are both required.
* Jitter: the push of 250 is sent ju seconds after the app was seen at 0 pods (and, for mean, after the push of
  lag), ju drawn from 5 equal strata of [0, U+I); the push of 0 is sent jd seconds after the hold, jd from 5 equal
  strata of [0, I). Seed "EDGE-301/liveness", one draw per rule set.
* Two cases for the note, once each, observations that do not decide the exit status: ``stale`` (the total rule
  alone with max_age 8 s: the 0 is pushed while the cooldown runs and is older than max_age when it ends, so the
  pods stay; then a fresh 0) and ``web`` (an app with a route and all the rules above: kept up by requests for
  60 s with the total at 0, then back to 0 pods).
* A 503 that names no leader is waited out and sent again for up to 30 s; every such retry is counted.
"""

import argparse
import concurrent.futures
import datetime
import gzip
import http.client
import json
import os
import random
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import traceback

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402
import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Autoscale, Cluster, Metric, Route, ValidationError  # noqa: E402

IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
IDLE = ["sh", "-c", 'trap "exit 0" TERM; sleep 1000000 & wait']
CTRL = ["m1", "m2", "m4"]
LIVE_STATES = {"pending", "pulling", "starting", "running", "ready"}
UP_STATES = {"running", "ready"}
I, U, D = 4.0, 6.0, 20.0
WAKE_BOUND = 2 * I + U
SLEEP_BOUND = D + I
QUIET_WINDOW = 2 * I + U + I
POLL = 0.2
POD_MEMORY = "256Mi"   # the SDK's default reservation; 8 MiB pods are OOM-killed while they start
POD_CPU = 0.25         # the SDK's default; capped at 0.01 CPU the shell is too slow to set its trap before a SIGTERM
KINDS = ("total", "cpu", "mean", "silent", "memory")
WORDS = {"total": "the total alone", "cpu": "beside a cpu rule", "mean": "beside a mean rule at its target",
         "silent": "beside a mean rule without a sample", "memory": "beside a memory rule"}
LOG_SLACK = 0.1        # seconds: the two log lines of a commit are written a little after the clock was read
KEY = live.api_key()
_ca = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
_ca.write(live.ca_pem())
_ca.close()
CTX = ssl.create_default_context(cafile=_ca.name)
TL = threading.local()
LOCK = threading.Lock()
T0 = time.monotonic()
RAW = []
CHECKS = []          # (name, required, ok, detail)
ELECT_RETRIES = []
LEADER = "m1"


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def say(text):
    with LOCK:
        print(f"[{time.monotonic() - T0:7.1f}s load {loadavg()}] {text}", flush=True)


def raw(_rec, **data):
    with LOCK:
        RAW.append({"rec": _rec, "t": round(time.time(), 3), **data})


def check(name, ok, detail="", required=True):
    with LOCK:
        CHECKS.append({"name": name, "required": required, "ok": bool(ok), "detail": detail})
    say(f"{'ok  ' if ok else 'FAIL'}{'' if required else ' (observation)'} {name}: {detail}")


def no_leader(status, text):
    return status == 503 and "leader" in text.lower()


def call(method, path, ctrl=None, body=None):
    """Raw HTTPS call with the admin key: (status, parsed body). Waits out an election."""
    ctrl = ctrl or LEADER
    end = time.monotonic() + 30
    while True:
        c = http.client.HTTPSConnection(live.ip_of(ctrl), live.ADMIN_PORT, context=CTX, timeout=30)
        headers = {"X-NCA-API-Version": "3", "Authorization": "Bearer " + KEY}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        try:
            c.request(method, path, body=data, headers=headers)
            r = c.getresponse()
            status, text = r.status, r.read().decode("utf-8", "replace")
        finally:
            c.close()
        if no_leader(status, text) and time.monotonic() < end:
            ELECT_RETRIES.append({"t": time.time(), "call": f"{method} {path}", "ctrl": ctrl})
            time.sleep(0.5)
            continue
        try:
            return status, json.loads(text) if text else None
        except ValueError:
            return status, text


def cl(ctrl=None):
    ctrl = ctrl or LEADER
    d = getattr(TL, "clients", None)
    if d is None:
        d = TL.clients = {}
    if ctrl not in d:
        d[ctrl] = Cluster(f"https://{live.ip_of(ctrl)}:7400", api_key=KEY, timeout="10s")
    return d[ctrl]


def sdk(fn, what):
    """Runs an SDK call, waiting out an election (503 without a leader)."""
    end = time.monotonic() + 30
    while True:
        try:
            return fn()
        except nca.ContainerAppsError as e:
            if e.status == 503 and "leader" in e.message.lower() and time.monotonic() < end:
                ELECT_RETRIES.append({"t": time.time(), "call": what})
                time.sleep(0.5)
                continue
            raise


def revision():
    return sdk(lambda: cl().status().revision, "status")


def app_ids():
    return sorted(sdk(lambda: [a.id for a in cl().apps.list()], "apps.list"))


def find_leader():
    status, body = call("GET", "/v3/cluster/status", "m1")
    lead = body["leader_id"]
    return "m%d" % int(lead), status


def base_app(app_id, memory="8Mi", cpu=0.01, command=None, **extra):
    """``memory``, ``cpu``: the pods of the tables never matter; those of the liveness part must survive their
    start and act on a SIGTERM."""
    return App(app_id, image=IMG, command=command or IDLE, reserved_cpu=cpu, reserved_memory=memory, **extra)


def live_app(app_id, **extra):
    return base_app(app_id, POD_MEMORY, POD_CPU, **extra)


def cleanup(*ids):
    present = set(app_ids())
    for i in ids:
        if i in present:
            sdk(lambda: cl().apps.remove(i), "apps.remove")


# ------------------------------------------------------------------------------------------------ tables

def ext(name="queue", target=100, **kw):
    kw.setdefault("source", "external")
    kw.setdefault("aggregation", "total")
    return Metric.custom(name, target=target, **kw)


def wire_custom(name="queue", target=100, aggregation="total", source="external"):
    return {"type": "custom", "name": name, "target": target, "aggregation": aggregation, "source": source,
            "max_age": 60000}


def wire_scale(lo, hi, rules):
    s = {"min": lo, "max": hi, "scale_up_cooldown": 30000, "scale_down_cooldown": 300000}
    if rules is not None:
        s["rules"] = rules
    return s


# (row, words of the record, scale for the SDK as a thunk, the same scale on the wire, metrics_port)
REJECT = [
    ("R1", "min=0 with default rules", lambda: Autoscale(min=0, max=5), wire_scale(0, 5, None), None),
    ("R2", "min=0 with cpu", lambda: Autoscale(min=0, max=5, rules=[Metric.cpu(target=70)]),
     wire_scale(0, 5, [{"type": "cpu", "target": 70}]), None),
    ("R3", "min=0 with memory", lambda: Autoscale(min=0, max=5, rules=[Metric.memory(target=70)]),
     wire_scale(0, 5, [{"type": "memory", "target": 70}]), None),
    ("R4", "min=0 with custom mean external", lambda: Autoscale(min=0, max=5, rules=[ext(aggregation="mean")]),
     wire_scale(0, 5, [wire_custom(aggregation="mean")]), None),
    ("R5", "min=0 with custom total source app", lambda: Autoscale(min=0, max=5, rules=[ext(source="app")]),
     wire_scale(0, 5, [wire_custom(source="app")]), 9100),
    ("R6", "min=2 max=1", lambda: Autoscale(min=2, max=1), wire_scale(2, 1, [{"type": "cpu", "target": 70}]), None),
    ("R7", "max=0 (min 0, external total rule)", lambda: Autoscale(min=0, max=0, rules=[ext()]),
     wire_scale(0, 0, [wire_custom()]), None),
    ("R8", "cpu target 0", lambda: Autoscale(min=1, max=5, rules=[Metric.cpu(target=0)]),
     wire_scale(1, 5, [{"type": "cpu", "target": 0}]), None),
    ("R9", "cpu target 101", lambda: Autoscale(min=1, max=5, rules=[Metric.cpu(target=101)]),
     wire_scale(1, 5, [{"type": "cpu", "target": 101}]), None),
    ("R10", "custom target -1", lambda: Autoscale(min=1, max=5, rules=[ext(target=-1)]),
     wire_scale(1, 5, [wire_custom(target=-1)]), None),
]
SPEC_ONLY = [
    ("X1", "memory target 0", lambda: Autoscale(min=1, max=5, rules=[Metric.memory(target=0)]),
     wire_scale(1, 5, [{"type": "memory", "target": 0}]), None),
    ("X2", "memory target 101", lambda: Autoscale(min=1, max=5, rules=[Metric.memory(target=101)]),
     wire_scale(1, 5, [{"type": "memory", "target": 101}]), None),
    ("X3", "custom target 0", lambda: Autoscale(min=1, max=5, rules=[ext(target=0)]),
     wire_scale(1, 5, [wire_custom(target=0)]), None),
]


def refusal_row(tag, row, words, make, wire, metrics_port, routed, ctrl, required, kind):
    """One rejection row through raw HTTPS and through the SDK. ``kind``: record | route | spec."""
    base = f"e301-{tag}-{row.lower()}{'-rt' if routed else ''}"
    out = {"row": row, "words": words, "routed": routed, "kind": kind}
    extra = {}
    if metrics_port:
        extra["metrics_port"] = metrics_port
    if routed:
        extra["routes"] = [Route(f"{base}.example.com", https=False)]
    label = f"{row}{' with a route' if routed else ''} ({words})"

    # raw wire: a valid companion first, then the app under test
    bad_id, good_id = base + "-w", base + "-wc"
    good = base_app(good_id, scale=1).to_dict()
    bad = base_app(bad_id, scale=1, **extra).to_dict()
    bad["scale"] = wire
    body = {"resources": [{"kind": "app", "spec": good}, {"kind": "app", "spec": bad}],
            "refresh_images": False, "dry_run": False, "adopt": []}
    rev0, ids0 = revision(), app_ids()
    status, answer = call("POST", "/v3/deploy", ctrl, body)
    rev1, ids1 = revision(), app_ids()
    err = answer.get("error", answer) if isinstance(answer, dict) else answer
    out["wire"] = {"ctrl": ctrl, "status": status, "answer": err if status >= 300 else "accepted",
                   "revision_before": rev0, "revision_after": rev1, "scale_sent": wire,
                   "new_apps": sorted(set(ids1) - set(ids0))}
    refused_w = (status == 400 and isinstance(err, dict) and err.get("code") == "invalid"
                 and rev1 == rev0 and ids1 == ids0)
    out["wire"]["refused_whole"] = refused_w
    detail = (f"wire {status} {err.get('code') if isinstance(err, dict) else ''} "
              f"path={err.get('path') if isinstance(err, dict) else None} revision {rev0}->{rev1} "
              f"new apps {out['wire']['new_apps']}") if status >= 300 else \
             f"wire {status} accepted, revision {rev0}->{rev1}, new apps {out['wire']['new_apps']}"
    check(f"{label} [wire]", refused_w, detail, required)
    if status < 300:
        stored = sdk(lambda: cl().apps.get(bad_id), "apps.get").scale
        out["wire"]["stored_scale"] = stored.to_dict()
    cleanup(bad_id, good_id)

    # SDK: the same declaration with a companion in one deploy call
    bad_id, good_id = base + "-s", base + "-sc"
    rev0, ids0 = revision(), app_ids()
    res = {"revision_before": rev0}
    where = "construction"
    try:
        companion = base_app(good_id, scale=1)
        spec = base_app(bad_id, scale=make(), **extra)
        where = "deploy"
        sdk(lambda: cl().deploy(companion, spec), "deploy")
        res["outcome"] = "accepted"
    except ValidationError as e:
        res.update(outcome="ValidationError", raised_at=where, code=e.code, status=e.status, path=e.path,
                   message=e.message)
    except Exception as e:  # any other error class is not the validation error the record asks for
        res.update(outcome=type(e).__name__, raised_at=where, message=str(e)[:400])
    rev1, ids1 = revision(), app_ids()
    res.update(revision_after=rev1, new_apps=sorted(set(ids1) - set(ids0)))
    refused_s = res["outcome"] == "ValidationError" and rev1 == rev0 and ids1 == ids0
    res["refused_whole"] = refused_s
    out["sdk"] = res
    check(f"{label} [sdk]", refused_s,
          f"{res['outcome']} at {res.get('raised_at', 'deploy')} status={res.get('status')} path={res.get('path')} "
          f"revision {rev0}->{rev1} new apps {res['new_apps']}", required)
    cleanup(bad_id, good_id)
    return out


ACCEPT = [
    ("A1", "min=0 with external total", lambda: Autoscale(min=0, max=5, rules=[ext()])),
    ("A2", "min=0 with external total plus cpu",
     lambda: Autoscale(min=0, max=5, rules=[ext(), Metric.cpu(target=70)])),
    ("A3", "min=1 with a single cpu target 100", lambda: Autoscale(min=1, max=5, rules=[Metric.cpu(target=100)])),
]


def tables(tag, smoke):
    out = {"reject": [], "accept": []}
    plan = [(r, False, True, "record") for r in REJECT]
    plan += [(r, True, False, "route") for r in REJECT[:5]]
    plan += [(r, False, False, "spec") for r in SPEC_ONLY]
    accept = ACCEPT
    if smoke:
        plan = [(REJECT[1], False, True, "record"), (REJECT[1], True, False, "route"),
                (SPEC_ONLY[0], False, False, "spec")]
        accept = ACCEPT[:1]
    for n, ((row, words, make, wire, mp), routed, required, kind) in enumerate(plan):
        out["reject"].append(refusal_row(tag, row, words, make, wire, mp, routed, CTRL[n % 3], required, kind))
    for row, words, make in accept:
        app_id = f"e301-{tag}-{row.lower()}"
        rev0 = revision()
        entry = {"row": row, "words": words, "revision_before": rev0}
        try:
            want = make()
            sdk(lambda: cl().deploy(base_app(app_id, port=None, scale=want)), "deploy")
            rev1 = revision()
            got = sdk(lambda: cl().apps.get(app_id), "apps.get").scale
            st = sdk(lambda: cl().apps.status(app_id), "apps.status")
            entry.update(outcome="accepted", revision_after=rev1, declared=want.to_dict(), stored=got.to_dict(),
                         desired_pods=st.desired_pods)
            ok = rev1 == rev0 + 1 and got == want
            check(f"{row} ({words}) accepted", ok,
                  f"revision {rev0}->{rev1}, stored scale equals declared: {got == want}, desired {st.desired_pods}")
        except Exception as e:
            entry.update(outcome=type(e).__name__, message=str(e)[:400])
            check(f"{row} ({words}) accepted", False, f"{type(e).__name__}: {e}")
        cleanup(app_id)
        out["accept"].append(entry)
    return out


# ------------------------------------------------------------------------------------------------ liveness

def pods_of(app_id):
    return sdk(lambda: cl().apps.pods(app_id), "apps.pods")


def desired_of(app_id):
    return sdk(lambda: cl().apps.status(app_id), "apps.status").desired_pods


class Watch:
    """Polls one app and keeps every change of (desired_pods, pod states)."""

    def __init__(self, app_id):
        self.app_id, self.last, self.timeline, self.polls = app_id, None, [], 0

    def poll(self):
        pods = pods_of(self.app_id)
        desired = desired_of(self.app_id)
        states = sorted(p.state for p in pods)
        now = time.monotonic()
        self.polls += 1
        if (desired, states) != self.last:
            self.last = (desired, states)
            self.timeline.append({"mono": now, "wall": round(time.time(), 3), "desired": desired, "pods": states,
                                  "load": loadavg()})
        live_n = sum(1 for s in states if s in LIVE_STATES)
        return now, desired, states, live_n

    def until(self, predicate, timeout):
        end = time.monotonic() + timeout
        while True:
            seen = self.poll()
            if predicate(seen):
                return seen
            if time.monotonic() >= end:
                return None
            time.sleep(POLL)

    def stays(self, predicate, seconds):
        """(held, number of polls, first observation that broke it)."""
        end = time.monotonic() + seconds
        n = 0
        while True:
            seen = self.poll()
            n += 1
            if not predicate(seen):
                return False, n, {"desired": seen[1], "pods": seen[2]}
            if time.monotonic() >= end:
                return True, n, None
            time.sleep(POLL)


def at_zero(seen):
    return seen[1] == 0 and not seen[2]


def at_three(seen):
    return seen[1] == 3 and seen[3] == 3 and len(seen[2]) == 3


def push(app_id, name, value, ctrl):
    """One global sample; returns (monotonic time sent, seconds until answered)."""
    client = cl(ctrl)
    t = time.monotonic()
    wall = time.time()
    sdk(lambda: client.apps.metrics_push(app_id, name, value), "metrics_push")
    took = time.monotonic() - t
    raw("push", app=app_id, name=name, value=value, ctrl=ctrl, sent=round(wall, 3), seconds=round(took, 4))
    return t, took


def scale_of(kind):
    """The policy of one rule set; ``web`` carries all the rules (lag gets samples, idle never does)."""
    def mean(name):
        return Metric.custom(name, target=100, aggregation="mean", source="external", max_age="5m")
    rules = [ext(max_age="8s" if kind == "stale" else "5m")]
    if kind in ("cpu", "web"):
        rules.append(Metric.cpu(target=70))
    if kind in ("mean", "silent", "web"):
        rules.append(mean("lag"))
    if kind == "web":
        rules.append(mean("idle"))
    if kind in ("memory", "web"):
        rules.append(Metric.memory(target=70))
    return Autoscale(min=0, max=10, rules=rules, scale_up_cooldown=f"{int(U)}s", scale_down_cooldown=f"{int(D)}s")


def usage_of(app_id):
    m = sdk(lambda: cl().apps.metrics(app_id), "apps.metrics")
    return {"cpu_usage": m.cpu_usage, "memory_usage": m.memory_usage, "custom": dict(m.custom)}


def rel(t, origin):
    return None if t is None else round(t - origin, 2)


def one_repeat(app_id, kind, r, ju, jd, watch):
    mixed = kind == "mean"
    res = {"app": app_id, "kind": kind, "repeat": r, "jitter_up": round(ju, 2), "jitter_down": round(jd, 2),
           "load_start": loadavg()}
    label = f"repeat {r} {kind}"
    zero = watch.until(at_zero, 60)
    check(f"{label}: at 0 pods before the push", zero is not None, f"{watch.last}")
    if mixed:
        push(app_id, "lag", 1000, CTRL[r % 3])
    held, n, broke = watch.stays(at_zero, ju)
    check(f"{label}: stays at 0 until the queue push", held, f"{n} polls over {ju:.2f} s, broke: {broke}")
    mark = len(watch.timeline)
    wake_mark = mark
    t0, took = push(app_id, "queue", 250, CTRL[(r + 1) % 3])
    res["push_250"] = {"ctrl": CTRL[(r + 1) % 3], "answered_s": round(took, 3), "wall": round(time.time() - (time.monotonic() - t0), 3)}
    seen = watch.until(at_three, WAKE_BOUND + 30)
    t3 = seen[0] if seen else None
    if mixed:
        push(app_id, "lag", 100, CTRL[(r + 2) % 3])
    first = next((e for e in watch.timeline[mark:] if e["desired"] > 0 or e["pods"]), None)
    res["first_count"] = None if first is None else {"after_s": rel(first["mono"], t0), "desired": first["desired"],
                                                     "pods": first["pods"]}
    res["three_pods_after_s"] = rel(t3, t0)
    res["load_wake"] = loadavg()
    check(f"{label}: 3 pods within {WAKE_BOUND:.0f} s of the push of 250", t3 is not None and t3 - t0 <= WAKE_BOUND,
          f"{res['three_pods_after_s']} s, load {res['load_wake']}")
    check(f"{label}: the first count above 0 is 3", first is not None and first["desired"] == 3,
          f"{res['first_count']}")
    anchor = t3 if t3 is not None else time.monotonic()
    held, n, broke = watch.stays(lambda s: s[1] == 3 and s[3] == 3, max(0.0, anchor + U + I - time.monotonic()))
    res["held_at_3"] = {"held": held, "polls": n, "until_s_after_wake": U + I, "broke": broke}
    check(f"{label}: stays at 3 until {U + I:.0f} s after the wake with queue 250", held, f"{n} polls, broke: {broke}")
    held, n, broke = watch.stays(lambda s: s[1] == 3 and s[3] == 3, jd)
    check(f"{label}: still 3 until the push of 0", held, f"broke: {broke}")
    up = next((e for e in watch.timeline[wake_mark:]
               if len(e["pods"]) == 3 and all(x in UP_STATES for x in e["pods"])), None)
    res["three_running_after_s"] = rel(up["mono"], t0) if up else None
    res["usage_before_push_0"] = usage_of(app_id)
    mark = len(watch.timeline)
    t1, took = push(app_id, "queue", 0, CTRL[r % 3])
    res["push_0"] = {"ctrl": CTRL[r % 3], "answered_s": round(took, 3), "wall": round(time.time() - (time.monotonic() - t1), 3),
                     "after_three_pods_s": rel(t1, t3) if t3 else None}
    seen = watch.until(at_zero, SLEEP_BOUND + 40)
    tz = seen[0] if seen else None
    d0 = next((e for e in watch.timeline[mark:] if e["desired"] == 0), None)
    res["desired_0_after_s"] = rel(d0["mono"], t1) if d0 else None
    res["zero_pods_after_s"] = rel(tz, t1)
    res["zero_pods_after_wake_s"] = rel(tz, t3) if (tz and t3) else None
    res["load_sleep"] = loadavg()
    check(f"{label}: 0 pods wanted within {SLEEP_BOUND:.0f} s of the push of 0",
          d0 is not None and d0["mono"] - t1 <= SLEEP_BOUND, f"desired 0 after {res['desired_0_after_s']} s")
    check(f"{label}: no pod listed within {SLEEP_BOUND:.0f} s of the push of 0", tz is not None and tz - t1 <= SLEEP_BOUND,
          f"desired 0 after {res['desired_0_after_s']} s, no pod after {res['zero_pods_after_s']} s, "
          f"{res['zero_pods_after_wake_s']} s after the wake was seen, load {res['load_sleep']}")
    return res


def strata(rng, width, n):
    order = list(range(n))
    rng.shuffle(order)
    return [(k + rng.random()) * width / n for k in order]


def all_up(seen):
    return len(seen[2]) == 3 and all(x in UP_STATES for x in seen[2])


def case_stale(app_id):
    """A zero that is older than max_age when the cooldown ends is no zero: the pods stay. Observation."""
    res = {"case": "stale", "app": app_id, "max_age_s": 8}
    watch = Watch(app_id)
    watch.until(at_zero, 60)
    t0, _ = push(app_id, "queue", 250, "m2")
    seen = watch.until(at_three, WAKE_BOUND + 30)
    res["three_pods_after_s"] = rel(seen[0], t0) if seen else None
    time.sleep(2)
    t1, _ = push(app_id, "queue", 0, "m1")
    res["push_0_after_three_pods_s"] = rel(t1, seen[0]) if seen else None
    held, n, broke = watch.stays(lambda s: s[1] == 3, 2 * SLEEP_BOUND)
    res.update(held_at_3=held, polls=n, observed_for_s=round(time.monotonic() - t1, 1), broke=broke,
               pods_at_end=watch.last[1], metrics_at_end=usage_of(app_id))
    check(f"stale: 3 pods wanted for {2 * SLEEP_BOUND:.0f} s after a 0 that went stale during the cooldown", held,
          f"{n} polls, pods {res['pods_at_end']}, broke: {broke}", required=False)
    t2, _ = push(app_id, "queue", 0, "m4")
    seen = watch.until(at_zero, SLEEP_BOUND + 40)
    res["zero_after_fresh_0_s"] = rel(seen[0], t2) if seen else None
    check("stale: a fresh 0 then returns the app to 0 pods", seen is not None,
          f"no pod after {res['zero_after_fresh_0_s']} s", required=False)
    res["timeline"] = [{**e, "mono": rel(e["mono"], t0)} for e in watch.timeline]
    return res


def get_route(ingress, domain):
    """One HTTP GET through an ingress: (status or error, seconds)."""
    t = time.monotonic()
    c = http.client.HTTPConnection(live.ip_of(ingress), 80, timeout=40)
    try:
        c.request("GET", "/", headers={"Host": domain})
        r = c.getresponse()
        r.read()
        status = r.status
    except (OSError, http.client.HTTPException) as e:
        status = type(e).__name__
    finally:
        c.close()
    return status, round(time.monotonic() - t, 3)


def case_web(app_id, domain):
    """An app with a route and all the rules, total at 0: up under requests, asleep after them. Observation."""
    res = {"case": "web", "app": app_id, "domain": domain, "requests": []}
    watch = Watch(app_id)
    # A new app with a route starts with one pod and a total without a sample is no zero: push the samples first.
    push(app_id, "queue", 0, "m2")
    push(app_id, "lag", 100, "m4")
    watch.until(at_zero, 90)
    held, n, broke = watch.stays(at_zero, QUIET_WINDOW)
    res["at_zero_before_requests"] = held
    check(f"web: 0 pods for {QUIET_WINDOW:.0f} s without a request", held, f"{n} polls, broke: {broke}", required=False)
    begin = time.monotonic()
    low, k = [], 0
    while time.monotonic() - begin < 60 or k < 2:
        ingress = ("m1", "m2")[k % 2]
        sent = time.monotonic()
        status, took = get_route(ingress, domain)
        res["requests"].append({"at_s": rel(sent, begin), "ingress": ingress, "status": status, "seconds": took})
        k += 1
        seen = watch.poll()
        if seen[1] < 1 or seen[3] < 1:
            low.append({"at_s": rel(seen[0], begin), "desired": seen[1], "pods": seen[2]})
        time.sleep(2)
    last = time.monotonic()
    ok = sum(1 for q in res["requests"] if q["status"] == 200)
    res.update(sent=len(res["requests"]), answered_200=ok, below_one_pod=low,
               first_answer_s=res["requests"][0]["seconds"], metrics_under_requests=usage_of(app_id))
    check("web: stays up under requests for 60 s", ok == len(res["requests"]) and not low,
          f"{ok}/{len(res['requests'])} requests 200, first after {res['first_answer_s']} s, "
          f"polls below one pod {len(low)}", required=False)
    last_sent = begin + res["requests"][-1]["at_s"]
    seen = watch.until(at_zero, 120)
    res["zero_pods_after_last_request_s"] = rel(seen[0], last_sent) if seen else None
    res["cooldown_s"] = D
    check("web: back to 0 pods after the requests", seen is not None,
          f"no pod {res['zero_pods_after_last_request_s']} s after the last request was sent "
          f"(cooldown {D:.0f} s), {round(time.monotonic() - last, 1)} s of watching", required=False)
    res["timeline"] = [{**e, "mono": rel(e["mono"], begin)} for e in watch.timeline]
    return res


def liveness(tag, smoke, with_cases=True):
    repeats = 1 if smoke else 5
    out = {"I": I, "U": U, "D": D, "wake_bound": WAKE_BOUND, "sleep_bound": SLEEP_BOUND, "repeats": [], "cases": []}
    apps = {k: f"e301-{tag}-{k}" for k in KINDS}
    sdk(lambda: cl().deploy(*[live_app(apps[k], port=None, scale=scale_of(k)) for k in apps]), "deploy")
    watches = {k: Watch(apps[k]) for k in apps}
    for k in apps:
        seen = watches[k].until(at_zero, 30)
        check(f"new app {k} starts at 0 pods", seen is not None, f"{watches[k].last}")

    def quiet(label):
        push(apps["mean"], "lag", 1000, "m2")
        held, n, broke = watches["mean"].stays(at_zero, QUIET_WINDOW)
        metrics = sdk(lambda: cl().apps.metrics(apps["mean"]), "apps.metrics").custom
        out.setdefault("quiet", []).append({"when": label, "held": held, "polls": n, "seconds": QUIET_WINDOW,
                                            "metrics": metrics, "broke": broke})
        check(f"mean rule alone cannot wake ({label})", held,
              f"0 pods for {QUIET_WINDOW:.0f} s, {n} polls, metrics {metrics}, broke: {broke}")

    quiet("before repeat 1, no queue sample")
    rng = random.Random("EDGE-301/liveness")
    ups = {k: strata(rng, U + I, 5) for k in apps}
    downs = {k: strata(rng, I, 5) for k in apps}
    out["jitter_up"], out["jitter_down"] = ups, downs
    with concurrent.futures.ThreadPoolExecutor(len(apps)) as pool:
        for r in range(1, repeats + 1):
            futures = [pool.submit(one_repeat, apps[k], k, r, ups[k][r - 1], downs[k][r - 1], watches[k])
                       for k in apps]
            out["repeats"].extend(f.result() for f in futures)
    silent = usage_of(apps["silent"]).get("custom")
    out["silent_metrics_at_end"] = silent
    check("silent: its mean rule never had a sample", silent is not None and "lag" not in silent, f"{silent}")
    quiet("after the last repeat, queue 0")
    out["timelines"] = {k: [{**e, "mono": round(e["mono"] - T0, 2)} for e in w.timeline] for k, w in watches.items()}
    out["polls"] = {k: w.polls for k, w in watches.items()}

    out["daemon_log"] = autoscale_log(tag)
    out["commits"] = {}
    for k, app_id in apps.items():
        commits = commits_of(out["daemon_log"], app_id)
        gaps = [round(commits[i][0] - commits[i - 1][0], 3) for i in range(1, len(commits), 2)]
        out["commits"][k] = {"changes": [[round(t, 3), a, b] for t, a, b in commits], "up_to_down_s": gaps}
        steps = [(a, b) for _, a, b in commits]
        check(f"{k}: the only changes of the count are 0 to 3 and 3 to 0, {repeats} times each",
              steps == [(0, 3), (3, 0)] * repeats, f"{steps}")
        check(f"{k}: every step to 0 is at least {D:.0f} s after the step to 3 (commit times of the leader)",
              len(gaps) == repeats and all(g >= D - LOG_SLACK for g in gaps), f"{gaps}")
    for i in apps.values():
        cleanup(i)
    if with_cases:
        stale, web = f"e301-{tag}-stale", f"e301-{tag}-web"
        domain = f"{web}.example.com"
        page = ('trap "exit 0" TERM; mkdir -p /tmp/w; echo ok >/tmp/w/index.html; '
                'httpd -f -p 8080 -h /tmp/w & wait')
        sdk(lambda: cl().deploy(
            live_app(stale, port=None, scale=scale_of("stale")),
            live_app(web, command=["sh", "-c", page], port=8080, health="/", routes=[Route(domain, https=False)],
                     scale=scale_of("web"))), "deploy")
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            futures = [pool.submit(case_stale, stale), pool.submit(case_web, web, domain)]
            out["cases"] = [f.result() for f in futures]
        cleanup(stale)
        cleanup(web)
    return out


def autoscale_log(tag):
    """The "autoscale" lines of the three controllers for the apps of this run (commit times of the leader)."""
    lines = []
    for m in CTRL:
        text = subprocess.run(["docker", "exec", live.container(m), "journalctl", "-u", "nca", "--no-pager",
                               "-o", "short-iso-precise"], capture_output=True, text=True, timeout=120).stdout
        for line in text.splitlines():
            if f"e301-{tag}-" in line and ("autoscale" in line or "sleeps" in line):
                lines.append(f"{m} {line}")
    return lines


def commits_of(lines, app_id):
    """(seconds since the epoch, from, to) of every committed change of the count, in order."""
    found = []
    pattern = re.compile(r"(\d{4}-\d\d-\d\dT[\d:.]+)Z\s+INFO \S+: autoscale app=(\S+) pod=main from=(\d+) to=(\d+)")
    for line in lines:
        m = pattern.search(line)
        if m and m.group(2) == app_id:
            at = datetime.datetime.fromisoformat(m.group(1)).replace(tzinfo=datetime.timezone.utc).timestamp()
            found.append((at, int(m.group(3)), int(m.group(4))))
    return sorted(found)


def main():
    global LEADER
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--only", choices=["tables", "live"])
    ap.add_argument("--smoke", action="store_true")
    ap.add_argument("--tag", default="c1")
    ap.add_argument("--no-cases", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    LEADER, _ = find_leader()
    intervals = {m: json.loads(live.mx(m, "cat", "/etc/nca/config.json")).get("autoscale_interval")
                 for m in ("m1", "m2", "m3", "m4")}
    say(f"leader {LEADER}, autoscale_interval {intervals}, sdk {os.path.dirname(nca.__file__)}")
    summary = {"leader_at_start": LEADER, "autoscale_interval": intervals, "args": vars(args),
               "load_start": open("/proc/loadavg").read().strip(), "start": time.strftime("%H:%M:%S")}
    for m in CTRL:
        got = intervals[m] or {}
        if got.get("secs") != int(I) or got.get("nanos"):
            say(f"harness: autoscale_interval of {m} is {got}, expected {I} s")
            sys.exit(3)
    faults = []
    for part, fn in (("tables", tables), ("live", liveness)):
        if args.only and args.only != part:
            continue
        try:
            more = {"with_cases": not args.no_cases} if part == "live" else {}
            summary[part] = fn(args.tag, args.smoke, **more)
        except Exception:
            faults.append(traceback.format_exc())
            say(faults[-1])
    summary["leader_at_end"] = find_leader()[0]
    summary["load_end"] = open("/proc/loadavg").read().strip()
    summary["end"] = time.strftime("%H:%M:%S")
    summary["election_retries"] = ELECT_RETRIES
    summary["faults"] = faults
    summary["checks"] = CHECKS
    required = [c for c in CHECKS if c["required"]]
    failed = [c for c in required if not c["ok"]]
    summary["totals"] = {"required": len(required), "required_failed": len(failed),
                         "observations": len(CHECKS) - len(required),
                         "observations_not_met": sum(1 for c in CHECKS if not c["required"] and not c["ok"])}
    text = json.dumps(summary, indent=1, default=str)
    log = "\n".join(json.dumps(x, default=str) for x in RAW) + "\n"
    assert KEY not in text and KEY not in log, "key in the output"
    with open(os.path.join(args.out, "summary.json"), "w") as f:
        f.write(text)
    with gzip.open(os.path.join(args.out, "raw.jsonl.gz"), "wt") as f:
        f.write(log)
    say(f"totals {summary['totals']}, election retries {len(ELECT_RETRIES)}, harness faults {len(faults)}")
    sys.exit(2 if faults else 1 if failed else 0)


if __name__ == "__main__":
    main()
