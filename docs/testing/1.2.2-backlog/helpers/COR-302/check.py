#!/usr/bin/env python3
"""COR-302 on a live cluster: custom metric sources and total aggregation count each pod once.

Runs on the WSL host against a cluster made by ``up.sh`` (controllers m1, m2, m4, worker m3).
Usage: check.py OUT_DIR [--seeds 1-20] [--only a] [--wave 5] [--scrape-wave 3]
(PYTHONPATH=<clone>/sdk/python/src, LIVE_PREFIX, LIVE_SUBNET_PREFIX). The admin key is read by live.py and never printed.

How the record is read here (fixed before the run; ``evidence/COR-302.md`` has the long form):

* The in-process cluster with a fake runtime and a simulated clock is replaced by the live cluster (3 controllers,
  one worker). The autoscaler is the daemon's own; its period is the daemon's ``autoscale_interval`` of the node
  config: L = 9 s on the controllers (m1, m2, m4), 1.2 s on the worker m3, which hosts only the pods that serve a
  ``/metrics`` endpoint. The pods that serve metrics are scraped by m3 about every 2 s, so 4 scrapes of one pod
  fall inside one leader period. Pods of the other apps run on the controllers (label ``cor302=ext``).
* A recommendation is observed as what the leader commits: the count of the app (``desired_pods``). Each episode
  starts at a known count with known pods and samples; the oracle (``Oracle`` below, written from the record's
  sentences, not from the daemon source) gives the whole chain of counts the leader must commit, one change per
  tick, until the count is a fixed point: for ``c`` pods it recomputes the recommendation from the latest fresh
  sample of each pod of slot 0..c-1 (pushed with ``pod_id`` or scraped) or from the latest fresh global sample,
  and applies the hold-down the specification gives (a count never falls while a pod has no fresh sample).
  New pods start without a sample. "Zero mismatches" means: observed chain == expected chain, in every episode.
  An *evaluation* is one decision compared with the oracle: each committed change of the chain, plus the final
  no-change decision of the episode. (Ticks in which nothing changes are not counted one by one.)
* Bounds of the apps: min 1, max 64, cooldowns 1 s (the mean apps 40 s, see M), rules ``target`` 100,
  ``max_age`` 10 min (ext) or 60 s (app source). Only ``Metric.custom`` rules; no CPU or memory rule.
* Seeds: every random choice of seed S comes from ``random.Random(f"COR-302/{S}/{family}")``; the seed and the
  choices are in raw.jsonl.

Scenario families (per seed): E (external, per pod), G (external, global), M (mean), A (app source, scraped),
I (idempotency key). Episodes:
  a  : A1 (3..8 pods scraped repeatedly, total = sum of one sample per pod, count must stay), E1 and E2 (one pod
       pushed 3 times identically through different controllers; n pods with 100 each, each push 3 times).
  b  : G2, G3 (global 1000 at n1 pods, then at n2 pods, expect 10 both times), G5 (random globals).
  c  : A2 (a pod serves ``qe`` huge, rule ``qe`` is external: invisible; a value pushed under ``qa`` of the app
       rule: invisible), A3 (a push of ``qe`` is read by its rule alone).
  d  : M1 (3 pods 200, 100, 300, mean rule target 100 -> 6; with the sample order randomised), M2.. (random).
  e  : E steady + stop (the highest pod is stopped by a bound change, its sample must not count afterwards).
  f  : G4 (read-scoped key and no key: 403/401 and nothing recorded), a push through a follower (G2).
  g  : I (same Idempotency-Key, value 5 then 6: both 200, never 409, observed value 6, count 5 then 6).
Left out: nothing of usage, prices or costs.

Expectations, fixed before the counted run (a pilot of seed 99 on the same cluster found two faults of the harness: a
keyword clash in ``raw`` and app ids reused across runs, which inherit the samples of the removed app; its data is not
used):
* every episode: the observed chain of counts equals the oracle's chain (zero mismatches), over at least 400 evaluations;
* every seed has all of (a) to (g): A1, E1, E2 (a); G2, G3 (b); A2, A3 (c); M1 (d); E4 (e); G4 and the follower push
  of G2 (f); I1, I2 (g);
* A1: each pod is scraped at least 3 times inside every leader period L of the hold, and the value the app reports for
  ``qa`` is the value of one pod (never a sum of scrapes);
* G4: the read-scoped key is answered 403, no key 401, and the stored value of ``queue_depth`` is the same before and
  after, the count does not move;
* I: both pushes with the same Idempotency-Key answer 200 (never 409), the value read is 5.0 after the first and 6.0
  after the second, the counts are 5 and then 6;
* negative control (``--only a``, daemon that sums every received sample): a count different from the oracle's chain in
  A1, E1 or E2.
"""

import argparse
import bisect
import collections
import gzip
import http.client
import json
import math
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
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "shared"))
import live  # noqa: E402
from nabedra_container_apps import App, Autoscale, Cluster, Metric  # noqa: E402

CTRL = ["m1", "m2", "m4"]
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
TARGET = 100.0
MAXN = 64
MAX_AGE_EXT = "10m"
MAX_AGE_EXT_MS = 600_000
MAX_AGE_APP_MS = 60_000
IDLE = ["sh", "-c", 'trap "exit 0" TERM; sleep 1000000 & wait']
SERVE = ["sh", "-c", 'trap "exit 0" TERM; mkdir -p /www; v=$(echo "$VALS" | cut -d, -f$((NCA_SLOT+1))); '
         'printf "# TYPE qa gauge\\nqa %s\\nqe 100000\\nother 7\\n" "${v:-0}" > /www/metrics; '
         'httpd -f -v -p $METRICS_PORT -h /www & wait']
OUT = None
TAG = ""
T0 = time.monotonic()
LOCK = threading.Lock()
RAW = []          # every push, observation and episode, one dict each
EPISODES = []     # one dict per episode
FAULTS = []       # faults of the harness
L = 9.0           # leader period, read back from the node config in main()
KEY = live.api_key()
_ca = tempfile.NamedTemporaryFile("w", suffix=".pem", delete=False)
_ca.write(live.ca_pem())
_ca.close()
CTX = ssl.create_default_context(cafile=_ca.name)
TL = threading.local()


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def say(text):
    with LOCK:
        print(f"[{time.monotonic() - T0:7.1f}s load {loadavg()}] {text}", flush=True)


def raw(_rec, **data):
    with LOCK:
        RAW.append({"rec": _rec, "t": round(time.time(), 3), **data})


def mid(m):
    return "%016d" % int(m[1:])


def now_ms():
    return int(time.time() * 1000)


def dt(ms):
    return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)


def cl(ctrl="m2"):
    d = getattr(TL, "clients", None)
    if d is None:
        d = TL.clients = {}
    if ctrl not in d:
        d[ctrl] = Cluster(f"https://{live.ip_of(ctrl)}:7400", api_key=KEY, timeout="10s")
    return d[ctrl]


def tls(ctrl, method, path, bearer=None, headers=None, body=None):
    """Raw HTTPS call: (status, response body text, seconds)."""
    h = {"X-NCA-API-Version": "3"}
    if bearer:
        h["Authorization"] = "Bearer " + bearer
    h.update(headers or {})
    data = None
    if body is not None:
        h["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    c = http.client.HTTPSConnection(live.ip_of(ctrl), live.ADMIN_PORT, context=CTX, timeout=30)
    t0 = time.monotonic()
    try:
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        return r.status, r.read().decode("utf-8", "replace"), time.monotonic() - t0
    finally:
        c.close()


# ----------------------------------------------------------------------------------------------- oracle

def ceil_count(x):
    """ceil(x) as a pod count (the record: recommends ceil(observed_total / target))."""
    if x != x or x <= 0:
        return 0
    return max(0, math.ceil(x - 1e-9))


class Rule:
    def __init__(self, name, aggregation="total", source="external", max_age_ms=MAX_AGE_EXT_MS, target=TARGET):
        self.name, self.aggregation, self.source, self.max_age_ms, self.target = name, aggregation, source, max_age_ms, target

    def metric(self):
        return Metric.custom(name=self.name, target=self.target, source=self.source, aggregation=self.aggregation,
                             max_age=f"{self.max_age_ms // 1000}s")


class Oracle:
    """Recomputes the count the leader must commit. ``samples[name]`` maps a pod id (or None for the global sample)
    to (timestamp ms, value): the latest sample per pod; the source of the rule says where a sample comes from."""

    @staticmethod
    def recommend(rule, c, slot_ids, samples, now):
        """-> (recommended count or None when the rule has no fresh data, complete)."""
        store = samples.get(rule.name, {})

        def fresh(s):
            return s is not None and now - s[0] <= rule.max_age_ms

        g = store.get(None) if rule.source == "external" else None
        per = {}
        for slot in range(c):
            pid = slot_ids.get(slot)
            if pid is not None and fresh(store.get(pid)):
                per[slot] = store[pid][1]
        if fresh(g):
            observed, complete = g[1], True
            if rule.aggregation == "total":
                return ceil_count(observed / rule.target), complete
            return ceil_count(c * observed / rule.target), complete
        if not per:
            return None, False
        if rule.aggregation == "total":
            return ceil_count(sum(per.values()) / rule.target), len(per) >= c
        return ceil_count(c * (sum(per.values()) / len(per)) / rule.target), len(per) >= c

    @staticmethod
    def decide(rules, c, slot_ids, samples, now, lo=1, hi=MAXN):
        best, hold = None, False
        for r in rules:
            rec, complete = Oracle.recommend(r, c, slot_ids, samples, now)
            if rec is None:
                hold = True
                continue
            best = rec if best is None else max(best, rec)
            hold = hold or not complete
        desired = c if best is None else best
        if hold:
            desired = max(desired, c)
        return min(max(desired, lo), hi)

    @staticmethod
    def chain(rules, c, slot_ids, samples, now, lo=1, hi=MAXN, first_only=False):
        out = []
        for _ in range(40):
            n = Oracle.decide(rules, c, slot_ids, samples, now, lo, hi)
            if n == c:
                break
            out.append(n)
            c = n
            if first_only:
                break
        return out


# ----------------------------------------------------------------------------------------------- app helpers

class Ctx:
    """One app of one seed, with the model of the samples pushed to it."""

    def __init__(self, seed, family, app_id, rules, up="1s", down="1s", scrape=False, vals=None, requires="ext"):
        # The id carries the run's tag: the daemon keeps the pushed samples of an app id in memory after the app was
        # removed, so a new app of the same id would inherit them.
        self.seed, self.family, self.app_id = seed, family, app_id.replace("c302-", f"c302{TAG}-", 1)
        self.rules, self.up, self.down, self.scrape, self.vals, self.requires = rules, up, down, scrape, vals, requires
        self.samples = collections.defaultdict(dict)   # name -> pod id|None -> (ts, value)
        self.evals = 0

    def decl(self, lo, hi):
        kw = dict(image=IMG, port=None, requires={"cor302": self.requires}, reserved_cpu=0.01, reserved_memory="8Mi",
                  max_memory="24Mi", scale=Autoscale(min=lo, max=hi, rules=[r.metric() for r in self.rules],
                                                     scale_up_cooldown=self.up, scale_down_cooldown=self.down))
        if self.scrape:
            return App(self.app_id, command=SERVE, metrics_port=9100, env={"VALS": self.vals}, **kw)
        return App(self.app_id, command=IDLE, **kw)

    def bounds(self, lo, hi, timeout="4m"):
        t = time.monotonic()
        d = cl("m2").deploy(self.decl(lo, hi))
        d.wait_ready(timeout=timeout)
        raw("bounds", seed=self.seed, app=self.app_id, lo=lo, hi=hi, took=round(time.monotonic() - t, 2))

    def status(self, ctrl="m2"):
        return cl(ctrl).apps.status(self.app_id)

    def snapshot(self):
        pods = cl("m2").apps.pods(self.app_id)
        slots = {}
        for p in pods:
            if p.slot is not None and p.state not in ("stopped", "failed", "exited"):
                slots.setdefault(p.slot, []).append(p.id)
        return {s: ids[-1] for s, ids in slots.items()}, {s: ids for s, ids in slots.items() if len(ids) > 1}

    def settle(self, timeout=240):
        """Waits until the app has `desired` ready pods and no more; returns (count, {slot: pod id})."""
        t0 = time.monotonic()
        last = None
        while time.monotonic() - t0 < timeout:
            s = self.status()
            ids, dup = self.snapshot()
            last = (s.desired_pods, s.ready_pods, s.pending_pods, len(ids), len(dup))
            if (s.ready_pods == s.desired_pods and not dup and sorted(ids) == list(range(s.desired_pods))
                    and s.state == "ready"):
                time.sleep(1.0)
                s2 = self.status()
                if s2.desired_pods == s.desired_pods:
                    return s.desired_pods, ids
            time.sleep(1.0)
        raise RuntimeError(f"{self.app_id}: not settled in {timeout} s: {last}")

    def record(self, name, pod, ts, value, scraped=False):
        """Keeps the latest sample per (name, pod) like the product must. A value pushed under the name of an
        app-sourced rule is kept apart (``pushed:<name>``): it is invisible to that rule."""
        if not scraped and any(r.name == name and r.source == "app" for r in self.rules):
            name = "pushed:" + name
        cur = self.samples[name].get(pod)
        if cur is None or cur[0] <= ts:
            self.samples[name][pod] = (ts, value)

    def push(self, name, value, pod=None, ts=None, ctrl="m2"):
        ts = now_ms() if ts is None else ts
        t0 = time.time()
        err = None
        try:
            cl(ctrl).apps.metrics_push(self.app_id, name, value, pod_id=pod, timestamp=dt(ts))
        except Exception as e:  # noqa: BLE001
            err = repr(e)[:300]
        raw("push", seed=self.seed, app=self.app_id, name=name, value=value, pod=pod, ts=ts, ctrl=ctrl,
            t0=round(t0, 3), t1=round(time.time(), 3), err=err)
        if err is None:
            self.record(name, pod, ts, value)
        else:
            FAULTS.append({"push": self.app_id, "err": err})
        return err

    def expected(self, c, ids, first_only=False, now=None):
        return Oracle.chain(self.rules, c, ids, self.samples, now_ms() if now is None else now, first_only=first_only)


def observe(ctx, expected, hold, budget=None, first_only=False, poll=0.5):
    """Watches `desired_pods` until it equals the oracle's chain and has been stable for `hold` s (or `first_only`:
    until the first change, or `hold` s without one). Returns the observed chain and the change times."""
    c0 = ctx.status().desired_pods
    t0 = time.monotonic()
    budget = budget if budget is not None else (len(expected) + 1) * (L + 8) + hold + 20
    seq, cur, last_t, ctrl_i = [], c0, t0, 0
    dev_t = None
    while True:
        ctrl_i += 1
        try:
            d = ctx.status(CTRL[ctrl_i % 3]).desired_pods
        except Exception as e:  # noqa: BLE001
            FAULTS.append({"poll": ctx.app_id, "err": repr(e)[:200]})
            time.sleep(poll)
            continue
        now = time.monotonic()
        if d != cur:
            seq.append((round(now - t0, 2), d))
            raw("desired", seed=ctx.seed, app=ctx.app_id, t_rel=round(now - t0, 2), desired=d)
            cur, last_t = d, now
        obs = [x[1] for x in seq]
        if first_only and seq:
            break
        if obs == expected and now - last_t >= hold:
            break
        if obs != expected[:len(obs)] and now - last_t >= 3.0:
            break  # a count the oracle does not give: stop shortly after it
        if len(obs) > len(expected):
            break
        if now - t0 > budget:
            break
        time.sleep(poll)
    return c0, seq, round(time.monotonic() - t0, 1)


def episode(ctx, scenario, kind, c0, ids, expected, hold, first_only=False, **extra):
    """Observes and records one episode; the pushes were made by the caller."""
    s0 = time.monotonic()
    c_obs0, seq, took = observe(ctx, expected, hold, first_only=first_only)
    obs = [x[1] for x in seq]
    exp_cmp = expected[:1] if first_only else expected
    ok = (obs[:1] == exp_cmp) if first_only else (obs == exp_cmp)
    if first_only and not exp_cmp:
        ok = not obs
    n_eval = 1 if first_only else len(expected) + 1
    ctx.evals += n_eval
    rec = {"seed": ctx.seed, "family": ctx.family, "app": ctx.app_id, "scenario": scenario, "kind": kind,
           "start_count": c0, "pods": len(ids), "expected": expected, "observed": obs, "observed_t": [x[0] for x in seq],
           "match": ok, "evaluations": n_eval, "hold_s": hold, "ticks_inferred": int(took // L), "took_s": took,
           "load": loadavg(), "L": L, **extra}
    with LOCK:
        EPISODES.append(rec)
    raw("episode", **rec)
    say(f"{ctx.app_id} {scenario}/{kind}: start {c0}, expected {expected}, observed {obs} -> {'OK' if ok else 'MISMATCH'}")
    return rec


def split(rng, total, parts):
    """`parts` positive integers summing to `total` (total >= parts)."""
    if parts == 1:
        return [total]
    cuts = sorted(rng.sample(range(1, total), parts - 1))
    return [b - a for a, b in zip([0] + cuts, cuts + [total])]


def per_pod_values(rng, c, t):
    """Values for c pods whose total is in ((t-1)*100, t*100]; most of the time only the first min(c, t) pods carry it."""
    total = rng.randint((t - 1) * 100 + 1, t * 100)
    k = min(c, t) if rng.random() < 0.7 else c
    k = max(1, min(k, total))
    vals = split(rng, total, k)
    slots = list(range(c))
    if k < c:
        pass  # the carrying pods are the first k slots; the others get 0
    return {s: float(vals[s]) if s < k else 0.0 for s in slots}


def plan_pushes(rng, ctx, name, ids, values, now, retries=(0, 3), old=(0, 2), skip=0.0):
    """Pushes for per-pod values: an older sample or two with other values, the final one, identical retries; shuffled,
    each through a random controller. Returns the list of dicts (not yet sent)."""
    out = []
    for slot, val in values.items():
        if rng.random() < skip:
            continue
        pid = ids[slot]
        ts = now - rng.randint(0, 2500)
        out.append(dict(name=name, pod=pid, ts=ts, value=val))
        for j in range(rng.randint(*old)):
            out.append(dict(name=name, pod=pid, ts=ts - 200 * (j + 1) - rng.randint(0, 99),
                            value=float(rng.randint(0, 900))))
        for _ in range(rng.randint(*retries)):
            out.append(dict(name=name, pod=pid, ts=ts, value=val))
    rng.shuffle(out)
    for p in out:
        p["ctrl"] = rng.choice(CTRL)
    return out


def send(ctx, pushes):
    for p in pushes:
        ctx.push(p["name"], p["value"], pod=p.get("pod"), ts=p["ts"], ctrl=p["ctrl"])


# ----------------------------------------------------------------------------------------------- family E

def run_E(seed, only):
    rng = random.Random(f"COR-302/{seed}/E")
    ctx = Ctx(seed, "E", f"c302-s{seed:02d}-e", [Rule("q")])
    raw("seed", seed=seed, family="E", app=ctx.app_id)
    ctx.bounds(1, MAXN)
    try:
        # E1: one pod, the same push three times through three controllers (a, retried identical push counted once)
        n = rng.randint(2, 8)
        c, ids = ctx.settle()
        now = now_ms()
        ts = now - 500
        pushes = [dict(name="q", pod=ids[0], ts=ts, value=100.0 * n, ctrl=m) for m in rng.sample(CTRL, 3)]
        send(ctx, pushes)
        exp = ctx.expected(c, ids)
        episode(ctx, "a", "E1-retry-up", c, ids, exp, hold=L + 3, retries=3, target=n)
        # E2: n pods with 100 each, every push repeated 3 times (through two or three controllers), order shuffled
        c, ids = ctx.settle()
        now = now_ms()
        pushes = plan_pushes(rng, ctx, "q", ids, {s: 100.0 for s in range(c)}, now, retries=(3, 3), old=(0, 0))
        send(ctx, pushes)
        exp = ctx.expected(c, ids)
        episode(ctx, "a", "E2-steady-retries", c, ids, exp, hold=L + 3, n_pushes=len(pushes), pods_n=c)
        if only == "a":
            return ctx
        # E3..: random targets, duplicates, older samples, skipped pods
        for i in range(5):
            c, ids = ctx.settle()
            t = rng.randint(1, 8)
            values = per_pod_values(rng, c, t)
            pushes = plan_pushes(rng, ctx, "q", ids, values, now_ms(), skip=0.2 if i >= 3 else 0.0)
            send(ctx, pushes)
            exp = ctx.expected(c, ids)
            episode(ctx, "a", f"E3-random-{i}", c, ids, exp, hold=L + 3, target=t, n_pushes=len(pushes))
        # E4 (e): reach c >= 2 with every pod at 100, then stop the highest pod; its sample must not count
        c, ids = ctx.settle()
        t = rng.randint(3, 8)
        values = per_pod_values(rng, c, t)
        send(ctx, plan_pushes(rng, ctx, "q", ids, values, now_ms()))
        exp = ctx.expected(c, ids)
        episode(ctx, "e", "E4-go-to", c, ids, exp, hold=L + 3, target=t)
        c, ids = ctx.settle()
        if c < 2:
            send(ctx, plan_pushes(rng, ctx, "q", ids, {0: 300.0}, now_ms(), retries=(0, 0), old=(0, 0)))
            episode(ctx, "e", "E4-up", c, ids, ctx.expected(c, ids), hold=L + 3)
            c, ids = ctx.settle()
        send(ctx, plan_pushes(rng, ctx, "q", ids, {s: 100.0 for s in range(c)}, now_ms(), retries=(0, 1), old=(0, 0)))
        exp = ctx.expected(c, ids)
        episode(ctx, "e", "E4-steady", c, ids, exp, hold=L + 3)
        c, ids = ctx.settle()
        stopped = ids[c - 1]
        ctx.bounds(c - 1, c - 1)                      # pod c-1 is stopped by the daemon
        c2, ids2 = ctx.settle()
        assert c2 == c - 1, (c, c2)
        ctx.bounds(1, MAXN)                           # the autoscaler may act again, nothing was pushed since
        exp = ctx.expected(c2, ids2)
        episode(ctx, "e", "E4-after-stop", c2, ids2, exp, hold=2 * L + 3, stopped_pod=stopped, was=c,
                stopped_sample_value=ctx.samples["q"].get(stopped, (None, None))[1])
    except Exception as e:  # noqa: BLE001
        FAULTS.append({"family": "E", "seed": seed, "err": repr(e)[:400], "tb": traceback.format_exc()[-1200:]})
        say(f"FAULT E seed {seed}: {e!r}")
    return ctx


# ----------------------------------------------------------------------------------------------- family G

def run_G(seed, only, leader, read_key):
    rng = random.Random(f"COR-302/{seed}/G")
    ctx = Ctx(seed, "G", f"c302-s{seed:02d}-g", [Rule("queue_depth")])
    raw("seed", seed=seed, family="G", app=ctx.app_id, leader=leader)
    followers = [m for m in CTRL if mid(m) != leader]
    try:
        n1 = rng.randint(1, 8)
        n2 = rng.choice([x for x in range(1, 9) if x != n1])
        # G1: a stale global sample (older than max_age) is not the observed value: the pods' samples are
        ctx.bounds(n1, n1)
        c, ids = ctx.settle()
        t = rng.randint(1, 8)
        values = per_pod_values(rng, c, t)
        send(ctx, plan_pushes(rng, ctx, "queue_depth", ids, values, now_ms()))
        ctx.push("queue_depth", 5000.0, ts=now_ms() - MAX_AGE_EXT_MS - 60_000, ctrl=rng.choice(CTRL))
        ctx.bounds(1, MAXN)
        exp = ctx.expected(c, ids)
        episode(ctx, "b", "G1-stale-global", c, ids, exp, hold=L + 3, target=t)
        # G2: queue_depth 1000, target 100, pushed once at n1 pods (through a follower): 10
        ctx.bounds(n1, n1)
        c, ids = ctx.settle()
        fol = rng.choice(followers)
        ctx.push("queue_depth", 1000.0, ts=now_ms(), ctrl=fol)
        ctx.bounds(1, MAXN)
        exp = ctx.expected(c, ids)
        episode(ctx, "b", "G2-global-1000-first", c, ids, exp, hold=L + 3, push_ctrl=fol, push_ctrl_is_follower=True,
                leader=leader, n_pods=n1)
        # G3: again after scaling to n2 pods: 10 again, not 3x or 6x
        ctx.bounds(n2, n2)
        c, ids = ctx.settle()
        ctrl3 = rng.choice(CTRL)
        ctx.push("queue_depth", 1000.0, ts=now_ms(), ctrl=ctrl3)
        ctx.bounds(1, MAXN)
        exp = ctx.expected(c, ids)
        episode(ctx, "b", "G3-global-1000-again", c, ids, exp, hold=L + 3, push_ctrl=ctrl3, leader=leader, n_pods=n2)
        reading = cl("m2").apps.metrics(ctx.app_id).custom
        raw("metrics-read", seed=seed, app=ctx.app_id, custom=reading, where="after G3")
        if only == "b":
            return ctx
        # G4 (f): a read-scoped key and no key: refused, nothing recorded, the count does not move
        c, ids = ctx.settle()
        before = cl("m2").apps.metrics(ctx.app_id).custom.get("queue_depth")
        body = {"name": "queue_depth", "value": 5000.0, "pod_id": None, "timestamp": now_ms()}
        sc_r, txt_r, _ = tls(rng.choice(CTRL), "POST", f"/v3/apps/{ctx.app_id}/metrics", bearer=read_key, body=body)
        sc_n, txt_n, _ = tls(rng.choice(CTRL), "POST", f"/v3/apps/{ctx.app_id}/metrics", body=body)
        exp = ctx.expected(c, ids)
        rec = episode(ctx, "f", "G4-read-key-and-no-key", c, ids, exp, hold=L + 3, read_key_status=sc_r,
                      no_key_status=sc_n, read_key_body=txt_r[:160], no_key_body=txt_n[:160],
                      value_before=before)
        after = cl("m2").apps.metrics(ctx.app_id).custom.get("queue_depth")
        rec["value_after"] = after
        rec["refused_and_unchanged"] = (sc_r == 403 and sc_n in (401, 403) and after == before)
        raw("f-result", seed=seed, read_status=sc_r, no_key_status=sc_n, before=before, after=after)
        # G5: random global values, from the count 10 down or up (counted once whatever the pods)
        for i in range(3):
            c, ids = ctx.settle()
            g = float(rng.choice([0, 50, 100, 101, 250, 399, 400, 700, 999, 1000, 1001, 1450]))
            ctx.push("queue_depth", g, ts=now_ms(), ctrl=rng.choice(CTRL))
            exp = ctx.expected(c, ids)
            episode(ctx, "b", f"G5-global-{int(g)}", c, ids, exp, hold=L + 3, value=g)
        # G6: pod samples while a fresh global exists: the global is the observed value, the pods add nothing
        c, ids = ctx.settle()
        values = per_pod_values(rng, c, rng.randint(1, 8))
        send(ctx, plan_pushes(rng, ctx, "queue_depth", ids, values, now_ms()))
        exp = ctx.expected(c, ids)
        episode(ctx, "b", "G6-pods-under-fresh-global", c, ids, exp, hold=L + 3)
    except Exception as e:  # noqa: BLE001
        FAULTS.append({"family": "G", "seed": seed, "err": repr(e)[:400], "tb": traceback.format_exc()[-1200:]})
        say(f"FAULT G seed {seed}: {e!r}")
    return ctx


# ----------------------------------------------------------------------------------------------- family M

def run_M(seed, only):
    rng = random.Random(f"COR-302/{seed}/M")
    ctx = Ctx(seed, "M", f"c302-s{seed:02d}-m", [Rule("latency", aggregation="mean")], up="40s", down="40s")
    raw("seed", seed=seed, family="M", app=ctx.app_id)
    try:
        episodes = [("M1-record-3pods", 3, None), ("M2-random", rng.randint(1, 8), None),
                    ("M3-random", rng.randint(1, 8), None), ("M4-same", rng.randint(1, 8), "same"),
                    ("M5-global", rng.randint(1, 8), "global")]
        for name, n, mode in episodes:
            ctx.bounds(n, n)
            c, ids = ctx.settle()
            now = now_ms()
            if name == "M1-record-3pods":
                vals = [200.0, 100.0, 300.0]
                rng.shuffle(vals)
                values = dict(enumerate(vals))
            elif mode == "same":
                values = {s: 100.0 for s in range(c)}
            elif mode == "global":
                values = None
            else:
                values = {s: float(rng.choice([50, 100, 150, 200, 250, 300])) for s in range(c)}
                while sum(values.values()) / c > 200:
                    values[rng.randrange(c)] = 50.0
            if values is not None:
                send(ctx, plan_pushes(rng, ctx, "latency", ids, values, now, retries=(0, 2), old=(0, 1)))
            else:
                g = float(rng.choice([50, 100, 150, 200]))
                ctx.push("latency", g, ts=now, ctrl=rng.choice(CTRL))
            ctx.bounds(1, MAXN)
            exp = ctx.expected(c, ids, first_only=True)
            episode(ctx, "d", name, c, ids, exp, hold=L + 3, first_only=True, n_pods=c,
                    values=None if values is None else [values[s] for s in range(c)])
            if only == "d":
                continue
        return ctx
    except Exception as e:  # noqa: BLE001
        FAULTS.append({"family": "M", "seed": seed, "err": repr(e)[:400], "tb": traceback.format_exc()[-1200:]})
        say(f"FAULT M seed {seed}: {e!r}")
    return ctx


# ----------------------------------------------------------------------------------------------- family I

def run_I(seed):
    rng = random.Random(f"COR-302/{seed}/I")
    ctx = Ctx(seed, "I", f"c302-s{seed:02d}-i", [Rule("idem", target=1.0)])
    raw("seed", seed=seed, family="I", app=ctx.app_id)
    try:
        ctx.bounds(1, 12)
        c, ids = ctx.settle()
        key = f"c302-{seed}-{rng.randrange(1 << 30):x}"
        res = []
        for value, ctrl in ((5.0, rng.choice(CTRL)), (6.0, rng.choice(CTRL))):
            ts = now_ms()
            sc, txt, took = tls(ctrl, "POST", f"/v3/apps/{ctx.app_id}/metrics", bearer=KEY,
                                headers={"Idempotency-Key": key},
                                body={"name": "idem", "value": value, "pod_id": None, "timestamp": ts})
            raw("idem-push", seed=seed, app=ctx.app_id, value=value, ctrl=ctrl, status=sc, body=txt[:120],
                key_len=len(key))
            if sc == 200:
                ctx.record("idem", None, ts, value)
            res.append({"value": value, "ctrl": ctrl, "status": sc, "body": txt[:80]})
            if value == 5.0:
                exp = ctx.expected(c, ids)
                episode(ctx, "g", "I1-value-5", c, ids, exp, hold=L + 3, push=res[-1])
                c, ids = ctx.settle()
                read5 = cl("m2").apps.metrics(ctx.app_id).custom.get("idem")
        exp = ctx.expected(c, ids)
        rec = episode(ctx, "g", "I2-value-6-same-key", c, ids, exp, hold=L + 3, push=res[-1])
        read6 = cl("m2").apps.metrics(ctx.app_id).custom.get("idem")
        rec["pushes"] = res
        rec["read_after_5"] = read5
        rec["read_after_6"] = read6
        rec["idempotency_ok"] = all(r["status"] == 200 for r in res) and read6 == 6.0 and read5 == 5.0
        raw("g-result", seed=seed, pushes=res, read5=read5, read6=read6)
    except Exception as e:  # noqa: BLE001
        FAULTS.append({"family": "I", "seed": seed, "err": repr(e)[:400], "tb": traceback.format_exc()[-1200:]})
        say(f"FAULT I seed {seed}: {e!r}")
    return ctx


# ----------------------------------------------------------------------------------------------- family A (scraped)

def scrape_stats(app_id, n):
    """Counts the scrapes of each pod of the app from the pod's own server log (docker logs on m3)."""
    out = {}
    names = live.mx("m3", "sh", "-c", f"docker ps -a --format '{{{{.Names}}}}' | grep '^nca-{app_id}-main-'", check=False).split()
    for name in names:
        txt = live.mx("m3", "sh", "-c", f"docker logs --timestamps {name} 2>&1 | grep response", check=False)
        times = []
        for line in txt.splitlines():
            m = re.match(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)\.(\d+)Z", line)
            if m:
                base = datetime.strptime(m.group(1), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
                times.append(base + float("0." + m.group(2)))
        out[name] = times
    return out


def window_counts(times, width, t_from, t_to):
    """Number of scrapes in every window of `width` seconds that starts at a scrape inside [t_from, t_to - width]."""
    times = sorted(times)
    res = []
    for t in times:
        if t_from <= t <= t_to - width:
            res.append(bisect.bisect_left(times, t + width) - bisect.bisect_left(times, t))
    return res


def run_A(seed, only):
    rng = random.Random(f"COR-302/{seed}/A")
    n = rng.randint(1, 8)
    total = rng.randint((n - 1) * 100 + 1, n * 100)
    vals = [float(v) for v in split(rng, total, n)]
    extra = [0.0] * (16 - n)
    vstr = ",".join(str(int(v)) for v in vals + extra)
    ctx = Ctx(seed, "A", f"c302-s{seed:02d}-a", [Rule("qa", source="app", max_age_ms=MAX_AGE_APP_MS)], scrape=True,
              vals=vstr, requires="scrape")
    raw("seed", seed=seed, family="A", app=ctx.app_id, n=n, values=vals, vals_env=vstr)
    try:
        ctx.bounds(n, n)
        c, ids = ctx.settle()
        ctx.bounds(1, MAXN)
        t_start = time.time()
        # the scraped samples are recorded in the oracle's model as each pod's served value (the pod serves a fixed text)
        for s in range(c):
            ctx.record("qa", ids[s], now_ms(), vals[s], scraped=True)
        exp = ctx.expected(c, ids)
        hold = 5 * L
        rec = episode(ctx, "a", "A1-scraped-total-stable", c, ids, exp, hold=hold, n_pods=n, values=vals,
                      sum_values=sum(vals), expect_rec=math.ceil(sum(vals) / 100))
        custom = cl("m2").apps.metrics(ctx.app_id).custom.get("qa")
        t_end = time.time()
        st = scrape_stats(ctx.app_id, n)
        win = []
        per = {}
        for name, times in st.items():
            w = window_counts(times, L, t_start, t_end)
            per[name] = {"scrapes": len(times), "min_in_L": min(w) if w else None, "max_in_L": max(w) if w else None}
            win += w
        rec["custom_qa_read"] = custom
        rec["custom_qa_is_one_pod_value"] = custom in vals
        rec["scrape_windows"] = per
        rec["min_scrapes_of_a_pod_in_one_L"] = min(win) if win else None
        raw("scrape-stats", seed=seed, app=ctx.app_id, per=per, read=custom, values=vals)
        if only in ("a", "a1"):          # a1: the scraped episode alone (the rerun of the part, see the note)
            return ctx
        # A2 (c): add an external rule `qe`; pods serve qe=100000 (invisible: it is not scraped for an external rule);
        # a value pushed under `qa`, the name of the app rule, is invisible to that rule.
        ctx.rules = [Rule("qa", source="app", max_age_ms=MAX_AGE_APP_MS), Rule("qe")]
        ctx.bounds(1, MAXN)
        c, ids = ctx.settle()
        ctrl_a = rng.choice(CTRL)
        ctx.push("qa", 1_000_000.0, ts=now_ms(), ctrl=ctrl_a)          # pushed under the app rule's name
        ctx.push("qa", 777_777.0, pod=ids[0], ts=now_ms(), ctrl=ctrl_a)
        for s in range(c):
            ctx.record("qa", ids[s], now_ms(), vals[s], scraped=True)
        exp = ctx.expected(c, ids)
        rec2 = episode(ctx, "c", "A2-invisible", c, ids, exp, hold=L + 3, n_pods=c)
        r = cl("m2").apps.metrics(ctx.app_id).custom
        rec2["custom_read"] = r
        # A3: the push under `qe` is read by its rule alone
        k = rng.randint(1, 4)
        ctx.push("qe", 100.0 * (c + k), ts=now_ms(), ctrl=rng.choice(CTRL))
        exp = ctx.expected(c, ids)
        rec3 = episode(ctx, "c", "A3-ext-rule-reads-its-push", c, ids, exp, hold=L + 3, n_pods=c, k=k)
        rec3["custom_read"] = cl("m2").apps.metrics(ctx.app_id).custom
    except Exception as e:  # noqa: BLE001
        FAULTS.append({"family": "A", "seed": seed, "err": repr(e)[:400], "tb": traceback.format_exc()[-1200:]})
        say(f"FAULT A seed {seed}: {e!r}")
    return ctx


# ----------------------------------------------------------------------------------------------- main

def parse_seeds(text):
    a, _, b = text.partition("-")
    return list(range(int(a), int(b or a) + 1))


def run_wave(fn_list, seeds, width):
    """Runs the seeds `width` at a time, each seed's functions in parallel threads."""
    results = {}
    for i in range(0, len(seeds), width):
        wave = seeds[i:i + width]
        say(f"wave {wave}")
        threads = []
        for s in wave:
            for name, fn in fn_list:
                th = threading.Thread(target=lambda s=s, name=name, fn=fn: results.__setitem__((s, name), fn(s)),
                                      name=f"{name}{s}")
                th.start()
                threads.append(th)
        for th in threads:
            th.join()
        for s in wave:
            for name, _ in fn_list:
                ctx = results.get((s, name))
                if ctx is not None:
                    try:
                        cl("m2").apps.remove(ctx.app_id)
                    except Exception as e:  # noqa: BLE001
                        FAULTS.append({"remove": ctx.app_id, "err": repr(e)[:200]})
    return results


def main():
    global OUT, L, TAG
    ap = argparse.ArgumentParser()
    ap.add_argument("out")
    ap.add_argument("--tag", required=True, help="one lowercase letter or digit, new for every run on one cluster")
    ap.add_argument("--seeds", default="1-20")
    ap.add_argument("--only", default="")
    ap.add_argument("--wave", type=int, default=5)
    ap.add_argument("--scrape-wave", type=int, default=3)
    a = ap.parse_args()
    OUT = os.path.abspath(a.out)
    TAG = a.tag
    os.makedirs(OUT, exist_ok=True)
    seeds = parse_seeds(a.seeds)
    cfg = json.loads(live.mx("m1", "cat", "/etc/nca/config.json"))["autoscale_interval"]
    L = cfg["secs"] + cfg["nanos"] / 1e9
    cfg3 = json.loads(live.mx("m3", "cat", "/etc/nca/config.json"))["autoscale_interval"]
    st = cl("m2").status()
    leader = st.leader_id
    say(f"COR-302 start: seeds {seeds}, only={a.only!r}, leader {leader}, voters {st.voter_ids}, L={L}, m3 interval "
        f"{cfg3['secs'] + cfg3['nanos'] / 1e9}, uptime: {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    raw("start", seeds=seeds, only=a.only, leader=leader, voters=st.voter_ids, L=L,
        m3_interval=cfg3["secs"] + cfg3["nanos"] / 1e9, uptime=subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip())
    for m in CTRL:
        cl("m2").machines.label(mid(m), {"cor302": "ext"})
    cl("m2").machines.label(mid("m3"), {"cor302": "scrape"})
    read_key = cl("m2").tokens.create(scope="read", expires_in="3h").value
    assert read_key
    only = a.only
    ext = []
    if only in ("", "a"):
        ext.append(("E", lambda s: run_E(s, only)))
    if only in ("", "b"):
        ext.append(("G", lambda s: run_G(s, only, leader, read_key)))
    if only in ("", "d"):
        ext.append(("M", lambda s: run_M(s, only)))
    if only == "":
        ext.append(("I", run_I))
    scr = [("A", lambda s: run_A(s, only))] if only in ("", "a", "c", "a1") else []
    th = []
    if ext:
        th.append(threading.Thread(target=run_wave, args=(ext, seeds, a.wave), name="ext"))
    if scr:
        th.append(threading.Thread(target=run_wave, args=(scr, seeds, a.scrape_wave), name="scrape"))
    for t in th:
        t.start()
    for t in th:
        t.join()
    finish(a)


def finish(a):
    n_ep = len(EPISODES)
    bad = [e for e in EPISODES if not e["match"]]
    evals = sum(e["evaluations"] for e in EPISODES)
    by = collections.OrderedDict()
    for e in EPISODES:
        k = e["scenario"]
        d = by.setdefault(k, {"episodes": 0, "evaluations": 0, "mismatches": 0, "seeds": set()})
        d["episodes"] += 1
        d["evaluations"] += e["evaluations"]
        d["mismatches"] += 0 if e["match"] else 1
        d["seeds"].add(e["seed"])
    for d in by.values():
        d["seeds"] = len(d["seeds"])
    f = [e for e in EPISODES if e["scenario"] == "f" and "refused_and_unchanged" in e]
    g = [e for e in EPISODES if e["scenario"] == "g" and "idempotency_ok" in e]
    sc = [e for e in EPISODES if e["kind"] == "A1-scraped-total-stable"]
    summary = {"episodes": n_ep, "evaluations": evals, "mismatched_episodes": len(bad), "per_scenario": by,
               "f_refused_and_unchanged": [e["refused_and_unchanged"] for e in f],
               "g_idempotency_ok": [e["idempotency_ok"] for e in g],
               "a1_min_scrapes_in_L": [e.get("min_scrapes_of_a_pod_in_one_L") for e in sc],
               "a1_custom_is_one_pod_value": [e.get("custom_qa_is_one_pod_value") for e in sc],
               "faults": FAULTS, "load_end": loadavg(), "L": L,
               "uptime_end": subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()}
    with open(os.path.join(OUT, "summary.json"), "w") as fh:
        json.dump(summary, fh, indent=1, default=str)
    with open(os.path.join(OUT, "episodes.json"), "w") as fh:
        json.dump(EPISODES, fh, indent=0, default=str)
    with gzip.open(os.path.join(OUT, "raw.jsonl.gz"), "wt") as fh:
        for r in RAW:
            fh.write(json.dumps(r, default=str) + "\n")
    say("SUMMARY " + json.dumps({k: v for k, v in summary.items() if k != "faults"}, default=str)[:1800])
    say(f"faults: {len(FAULTS)}")
    for e in bad[:20]:
        say("MISMATCH " + json.dumps({k: e[k] for k in ("seed", "app", "scenario", "kind", "start_count", "expected", "observed")}))
    sys.exit(1 if bad or FAULTS else 0)


if __name__ == "__main__":
    main()
