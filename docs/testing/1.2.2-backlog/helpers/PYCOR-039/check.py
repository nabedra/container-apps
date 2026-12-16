#!/usr/bin/env python3
"""PYCOR-039: app autoscaling declared through the SDK. Expectations: expectations.md (written before the first run).

    python3 check.py scripted OUT_DIR                 scripted HTTPS endpoint, no daemon
    python3 check.py live OUT_DIR [--skip-cpu]        live cluster made by run.sh (controllers m1, m2, m4, worker m3)

The SDK under test is $NCA_SDK_SRC (default: sdk/python/src of this clone); its path is printed. Standard library plus the SDK.
Exit status 1 when a required check fails. The admin key is read by live.py and never printed.
"""

import argparse
import datetime as dtm
import json
import os
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
from endpoint import Endpoint, ok  # noqa: E402
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
from nabedra_container_apps import App, Autoscale, Cluster, Metric, NotFoundError, ValidationError  # noqa: E402

T0 = time.time()
RESULTS = []
LOCK = threading.Lock()
EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
QAPP, CAPP = "asq", "asc"


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def say(text):
    with LOCK:
        print(f"[{time.time() - T0:7.1f}s load {loadavg()}] {text}", flush=True)


def check(cid, passed, required=True, **data):
    RESULTS.append({"id": cid, "ok": bool(passed), "required": required, **data})
    say(f"CHECK {'PASS' if passed else 'FAIL'}{'' if required else ' (info)'} {cid} {json.dumps(data, default=str)[:600]}")
    return bool(passed)


def ms_of(d):
    """Unix milliseconds of an aware datetime, computed without the SDK's formula (a floor)."""
    return (d - EPOCH) // timedelta(milliseconds=1)


# ── scripted part ──────────────────────────────────────────────────────────────────────────────


def scripted(out):
    from zoneinfo import ZoneInfo

    utc = timezone.utc
    dts = [
        ("utc-123456us", datetime(2026, 12, 16, 12, 0, 0, 123456, tzinfo=utc)),
        ("utc-999us", datetime(2026, 12, 16, 12, 0, 0, 999, tzinfo=utc)),
        ("plus0530", datetime(2026, 12, 16, 17, 30, 0, 987654, tzinfo=timezone(timedelta(hours=5, minutes=30)))),
        ("minus08", datetime(2026, 12, 16, 4, 0, 0, 500000, tzinfo=timezone(timedelta(hours=-8)))),
        ("epoch", EPOCH),
        ("y2100", datetime(2100, 1, 1, 0, 0, 0, 1000, tzinfo=utc)),
    ]
    try:
        dts.append(("madrid", datetime(2026, 7, 1, 14, 0, 0, 250000, tzinfo=ZoneInfo("Europe/Madrid"))))
    except Exception as exc:  # noqa: BLE001 - no tz database
        say(f"no Europe/Madrid ({exc!r}), that datetime is left out")
    pods = [None, "asq:0:17"]
    cases = []
    for i, (label, d) in enumerate(dts):
        for j, pod in enumerate(pods):
            cases.append((f"ts-{label}-pod{j}", "queue_depth", 250, pod, d))
    nv = [("queue_depth", 250), ("queue_depth", 10000), ("queue_depth", 0), ("q:x_1", 0.5), ("_a", -3.25),
          ("n" * 128, 1e15)]
    for k, (name, value) in enumerate(nv):
        cases.append((f"nv{k}-nots", name, value, None, None))
        cases.append((f"nv{k}-ts", name, value, "asq:0:17" if k % 2 else None, dts[k % len(dts)][1]))
    cases.append(("pod-nots", "queue_depth", 7, "asq:1:99", None))

    out_bodies = []
    with Endpoint() as ep:
        ep.on("POST", f"/v3/apps/{QAPP}/metrics", ok({}))
        cluster = Cluster(ep.url, api_key=ep.api_key)
        bad = []
        for label, name, value, pod, d in cases:
            before = len(ep.log)
            try:
                cluster.apps.metrics_push(QAPP, name, value, pod_id=pod, timestamp=d)
            except Exception as exc:  # noqa: BLE001
                bad.append((label, f"raised {type(exc).__name__}: {exc}"))
                continue
            new = [r for r in ep.log[before:] if not (r.method == "GET" and r.path == "/v3/info")]
            if len(new) != 1:
                bad.append((label, f"{len(new)} requests"))
                continue
            r = new[0]
            raw = r.body
            body = json.loads(raw)
            why = []
            if (r.method, r.path) != ("POST", f"/v3/apps/{QAPP}/metrics"):
                why.append(f"request {r.method} {r.path}")
            if set(body) != {"name", "value", "pod_id", "timestamp"}:
                why.append(f"keys {sorted(body)}")
            if body.get("name") != name:
                why.append("name")
            if not (isinstance(body.get("value"), (int, float)) and not isinstance(body.get("value"), bool)
                    and body["value"] == float(value)):
                why.append(f"value {body.get('value')!r}")
            if body.get("pod_id") != pod:
                why.append(f"pod_id {body.get('pod_id')!r}")
            if d is None:
                if body.get("timestamp") is not None:
                    why.append(f"timestamp {body.get('timestamp')!r}, expected null")
            else:
                want = ms_of(d)
                ts = body.get("timestamp")
                if type(ts) is not int or ts != want:
                    why.append(f"timestamp {ts!r} ({type(ts).__name__}), expected integer {want}")
                if not re.search(rb'"timestamp":\s*-?\d+\s*[,}]', raw):
                    why.append("timestamp is not plain digits in the raw body")
            if why:
                bad.append((label, "; ".join(why)))
            out_bodies.append({"case": label, "body": raw.decode(), "expected_ms": None if d is None else ms_of(d)})
        cluster.close()
    with open(os.path.join(out, "push-bodies.jsonl"), "w") as f:
        for row in out_bodies:
            f.write(json.dumps(row) + "\n")
    check("S1 valid pushes: name, value, pod_id and integer-millisecond timestamp as given", not bad and len(out_bodies) == len(cases),
          cases=len(cases), bad=bad[:6])

    class NoOffset(dtm.tzinfo):
        def utcoffset(self, _):
            return None

        def dst(self, _):
            return None

        def tzname(self, _):
            return None

    naive = [
        ("datetime(2026,12,16,12,0,0)", datetime(2026, 12, 16, 12, 0, 0)),
        ("datetime.now()", datetime.now()),
        ("utc time without tzinfo", datetime.now(timezone.utc).replace(tzinfo=None)),
        ("tzinfo whose utcoffset is None", datetime(2026, 12, 16, 12, 0, 0, tzinfo=NoOffset())),
        ("datetime.min", datetime.min),
    ]
    others = [("int milliseconds", 1765886400000), ("string", "2026-12-16T12:00:00Z"), ("float seconds", 1765886400.0),
              ("date", dtm.date(2026, 12, 16))]
    with Endpoint() as ep:
        ep.on("POST", f"/v3/apps/{QAPP}/metrics", ok({}))
        cluster = Cluster(ep.url, api_key=ep.api_key)
        rows, fine = [], True
        for label, d in naive:
            try:
                cluster.apps.metrics_push(QAPP, "queue_depth", 1, timestamp=d)
                rows.append((label, "no error"))
                fine = False
            except Exception as exc:  # noqa: BLE001
                good = type(exc) is ValidationError
                rows.append((label, type(exc).__name__, getattr(exc, "path", None), str(exc)[:90]))
                fine &= good
        n_req, n_failed = len(ep.log), ep.failed_connections
        check("S2 a naive datetime raises ValidationError with 0 requests", fine and n_req == 0 and n_failed == 0,
              cases=rows, requests=n_req, connections_failed=n_failed)
        rows2, fine2 = [], True
        for label, d in others:
            try:
                cluster.apps.metrics_push(QAPP, "queue_depth", 1, timestamp=d)
                rows2.append((label, "no error"))
                fine2 = False
            except Exception as exc:  # noqa: BLE001
                rows2.append((label, type(exc).__name__, getattr(exc, "path", None)))
                fine2 &= type(exc) is ValidationError
        check("S2b a timestamp that is not a datetime raises ValidationError with 0 requests", fine2 and len(ep.log) == 0,
              required=False, cases=rows2, requests=len(ep.log))
        cluster.close()

    deployment = {"id": "dep-1", "kind": "batch", "resource_id": QAPP, "app_id": QAPP, "revision": 1, "action": "created",
                  "changes": []}
    want_q = {"min": 1, "max": 4,
              "rules": [{"type": "custom", "name": "queue_depth", "target": 100, "aggregation": "total", "source": "external",
                         "max_age": 20000}],
              "scale_up_cooldown": 5000, "scale_down_cooldown": 10000}
    want_c = {"min": 1, "max": 4, "rules": [{"type": "cpu", "target": 70}], "scale_up_cooldown": 30000,
              "scale_down_cooldown": 300000}
    got = {}
    for label, app in (("q", qapp()), ("c", capp())):
        with Endpoint() as ep:
            ep.on("POST", "/v3/deploy", ok(deployment))
            with Cluster(ep.url, api_key=ep.api_key) as cluster:
                cluster.deploy(app)
            posts = [r for r in ep.log if r.method == "POST" and r.path == "/v3/deploy"]
            got[label] = (len(posts), posts[0].body if posts else b"")
    ok_q = got["q"][0] == 1 and json.loads(got["q"][1])["resources"][0]["spec"]["scale"] == want_q
    raw_q = got["q"][1]
    ints = all(re.search(p, raw_q) for p in (rb'"max_age":\s*20000\s*[,}]', rb'"scale_up_cooldown":\s*5000\s*[,}]',
                                              rb'"scale_down_cooldown":\s*10000\s*[,}]'))
    scale_q = json.loads(raw_q)["resources"][0]["spec"].get("scale") if raw_q else None
    check("S3a the record's Autoscale is sent as declared (max_age 20000 ms among the rule's fields)", ok_q and ints,
          sent=scale_q, raw_has_integer_ms=ints)
    ok_c = got["c"][0] == 1 and json.loads(got["c"][1])["resources"][0]["spec"]["scale"] == want_c
    check("S3b the default rules are sent explicitly (cpu 70, 30 s, 5 min)", ok_c,
          sent=json.loads(got["c"][1])["resources"][0]["spec"].get("scale") if got["c"][1] else None)
    with open(os.path.join(out, "deploy-bodies.json"), "w") as f:
        json.dump({k: json.loads(v[1]) for k, v in got.items() if v[1]}, f, indent=1)


# ── declarations ───────────────────────────────────────────────────────────────────────────────

IMG = None
SLEEP = ["sh", "-c", 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done']
BUSY = ["sh", "-c", "while :; do :; done"]


def image():
    if IMG:
        return IMG
    sub = os.environ.get("LIVE_SUBNET_PREFIX", "172.31.245")
    return f"{sub}.29:5000/live/busybox:stable"


def qapp(max_=4, up="5s", down="10s"):
    return App(QAPP, image=image(), port=None, reserved_cpu=0.05, max_cpu=0.1, reserved_memory="16Mi", max_memory="32Mi",
               command=SLEEP,
               scale=Autoscale(min=1, max=max_, rules=[Metric.custom("queue_depth", target=100, source="external", max_age="20s")],
                               scale_up_cooldown=up, scale_down_cooldown=down))


def capp():
    return App(CAPP, image=image(), port=None, reserved_cpu=0.1, reserved_memory="16Mi", max_memory="32Mi", command=BUSY,
               scale=Autoscale(min=1, max=4))


# ── live part ──────────────────────────────────────────────────────────────────────────────────


class Poller(threading.Thread):
    """Reads ``apps.status`` once a second; ``rows`` are the timeline."""

    def __init__(self, client, app, extra=None):
        super().__init__(daemon=True)
        self.client, self.app, self.rows, self.stop, self.extra = client, app, [], threading.Event(), extra

    def run(self):
        while not self.stop.is_set():
            t0 = time.time()
            row = {"t0": t0 - T0, "load": loadavg()}
            try:
                s = self.client.apps.status(self.app)
                row.update(desired=s.desired_pods, ready=s.ready_pods, running=s.running_pods, pending=s.pending_pods,
                           state=s.state, gen=s.generation, rev=s.revision)
                if self.extra:
                    row.update(self.extra())
            except Exception as exc:  # noqa: BLE001 - the app may not exist yet
                row["err"] = f"{type(exc).__name__}: {str(exc)[:80]}"
            row["t1"] = time.time() - T0
            self.rows.append(row)
            self.stop.wait(max(0.0, 1.0 - (time.time() - t0)))

    def last(self):
        for row in reversed(self.rows):
            if "err" not in row:
                return row
        return None

    def window(self, a, b):
        return [r for r in self.rows if r["t0"] >= a and r["t1"] <= b and "err" not in r]

    def first(self, cond, since):
        for r in self.rows:
            if r["t0"] >= since - 1.0 and "err" not in r and cond(r):
                return r
        return None


class Pusher(threading.Thread):
    """Pushes ``value`` every 5 s through client ``client``; a new value is pushed at once."""

    def __init__(self, client, app, name="queue_depth"):
        super().__init__(daemon=True)
        self.client, self.app, self.name_ = client, app, name
        self.value, self.wake, self.stop, self.log = None, threading.Event(), threading.Event(), []
        self.busy = threading.Lock()

    def run(self):
        while not self.stop.is_set():
            v = self.value
            if v is not None:
                with self.busy:
                    if self.value is not None:
                        self.push(v)
            self.wake.wait(5.0)
            self.wake.clear()

    def push(self, v, timestamp=None, tag=None):
        t0 = time.time() - T0
        err = None
        try:
            self.client.apps.metrics_push(self.app, self.name_, v, timestamp=timestamp)
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {str(exc)[:100]}"
        self.log.append({"t0": t0, "t1": time.time() - T0, "value": v, "ts_ms": None if timestamp is None else ms_of(timestamp),
                         "tag": tag, "err": err})

    def set(self, v):
        self.value = v
        self.wake.set()

    def pause(self):
        self.value = None
        with self.busy:  # an in-flight push ends first
            pass


def now():
    return time.time() - T0


def sleep_until(t):
    d = t - now()
    if d > 0:
        time.sleep(d)


def dump_tsv(path, rows, cols):
    with open(path, "w") as f:
        f.write("\t".join(cols) + "\n")
        for r in rows:
            f.write("\t".join("" if r.get(c) is None else (f"{r[c]:.2f}" if isinstance(r.get(c), float) else str(r.get(c)))
                              for c in cols) + "\n")


def merge_timeline(poll, pusher, phases):
    """Poll rows with the pushes made since the previous row and the phase in force."""
    rows, pushes = [], sorted(pusher.log, key=lambda p: p["t1"]) if pusher else []
    pi, last_t = 0, 0.0
    for r in poll.rows:
        marks = []
        while pi < len(pushes) and pushes[pi]["t1"] <= r["t1"]:
            p = pushes[pi]
            tag = p["tag"] or ""
            marks.append(f"{p['value']:g}{tag}{'!' if p['err'] else ''}")
            pi += 1
        ph = ""
        for t, name in phases:
            if t <= r["t0"]:
                ph = name
        rows.append({**r, "push": " ".join(marks), "phase": ph})
        last_t = r["t1"]
    return rows


def live_part(out, skip_cpu):
    import live

    key = live.api_key()
    url = lambda m: f"https://{live.ip_of(m)}:7400"  # noqa: E731
    A, B, C = (Cluster(url(m), api_key=key, timeout="30s") for m in ("m1", "m2", "m4"))
    A2 = Cluster(url("m1"), api_key=key, timeout="30s")
    phases = []

    def phase(name):
        phases.append((now(), name))
        say(f"== {name}")

    # ── asq ──
    poll = Poller(C, QAPP)
    pusher = Pusher(A, QAPP)
    pusher.start()
    poll.start()
    try:
        run_queue(B, C, A2, poll, pusher, phase)
    finally:
        pusher.stop.set()
        pusher.wake.set()
        poll.stop.set()
        time.sleep(1.2)
        tl = merge_timeline(poll, pusher, phases)
        dump_tsv(os.path.join(out, "timeline-asq.tsv"), tl,
                 ["t0", "t1", "desired", "ready", "running", "pending", "state", "gen", "rev", "load", "push", "phase", "err"])
        dump_tsv(os.path.join(out, "pushes-asq.tsv"), pusher.log, ["t0", "t1", "value", "ts_ms", "tag", "err"])
        with open(os.path.join(out, "phases-asq.tsv"), "w") as f:
            for t, n in phases:
                f.write(f"{t:.2f}\t{n}\n")
        tlj = [r for r in poll.rows if "err" not in r]
        if tlj:
            check("W1 desired_pods stays within [1, 4] on every poll of asq, ready_pods never above 4",
                  min(r["desired"] for r in tlj) >= 1 and max(r["desired"] for r in tlj) <= 4 and max(r["ready"] for r in tlj) <= 4,
                  polls=len(tlj), min_desired=min(r["desired"] for r in tlj), max_desired=max(r["desired"] for r in tlj),
                  max_ready=max(r["ready"] for r in tlj), max_running=max(r["running"] for r in tlj))
    try:
        B.apps.remove(QAPP)
    except Exception as exc:  # noqa: BLE001
        say(f"remove {QAPP}: {exc!r}")
    # ── asc ──
    if not skip_cpu:
        extra_t = {"pods": []}
        stop_cpu = threading.Event()
        cpu_rows = []

        def sample_pods():
            while not stop_cpu.is_set():
                t = now()
                try:
                    ps = C.apps.pods(CAPP)
                    cpu_rows.append({"t": t, "load": loadavg(), "pods": [(p.id, p.state, p.ready, p.cpu_usage) for p in ps]})
                except Exception:  # noqa: BLE001
                    pass
                stop_cpu.wait(3.0)

        cpoll = Poller(C, CAPP)
        th = threading.Thread(target=sample_pods, daemon=True)
        phases2 = []
        try:
            cpoll.start()
            th.start()
            run_cpu(B, C, cpoll, lambda n: (phases2.append((now(), n)), say(f"== {n}")))
        finally:
            stop_cpu.set()
            cpoll.stop.set()
            time.sleep(1.2)
            dump_tsv(os.path.join(out, "timeline-asc.tsv"), merge_timeline(cpoll, None, phases2),
                     ["t0", "t1", "desired", "ready", "running", "pending", "state", "gen", "rev", "load", "phase", "err"])
            with open(os.path.join(out, "cpu-usage-asc.jsonl"), "w") as f:
                for r in cpu_rows:
                    f.write(json.dumps(r) + "\n")
            try:
                B.apps.remove(CAPP)
            except Exception as exc:  # noqa: BLE001
                say(f"remove {CAPP}: {exc!r}")
    for c in (A, B, C, A2):
        c.close()


def run_queue(B, C, A2, poll, pusher, phase):
    # K1
    phase("K1 deploy")
    app = qapp()
    sent_scale = app.to_dict()["scale"]
    dep = B.deploy(app)
    check("K1a deploy action is created", dep.action == "created", action=dep.action)
    try:
        st = dep.wait_ready(timeout="230s").state
    except Exception as exc:  # noqa: BLE001
        st = f"{type(exc).__name__}: {exc}"
    check("K1b the deployment is ready within 240 s", st == "ready", state=st, at=round(now(), 1))
    time.sleep(3)
    s0 = C.apps.status(QAPP)
    check("K1c with no sample pushed: desired_pods 1, ready_pods 1", (s0.desired_pods, s0.ready_pods) == (1, 1),
          desired=s0.desired_pods, ready=s0.ready_pods)
    back = C.apps.get(QAPP).to_dict()["scale"]
    check("K1d the declaration read back equals the one sent, max_age 20000", back == sent_scale and
          back["rules"][0].get("max_age") == 20000, sent=sent_scale, back=back)

    def ramp(label, value, desired, ready, bound=60.0, extra=120.0):
        t0 = now()
        pusher.set(value)
        deadline = t0 + bound + extra
        cond = lambda r: r["desired"] == desired and r["ready"] == ready  # noqa: E731
        first_desired = None
        while now() < deadline:
            r = poll.last()
            if r and r["desired"] == desired and first_desired is None:
                first_desired = r["t1"] - t0
            if r and cond(r) and r["t0"] >= t0:
                break
            time.sleep(0.5)
        row = poll.first(cond, t0)
        took = None if row is None else row["t1"] - t0
        check(f"{label}: desired_pods {desired} and ready_pods {ready} within {bound:g} s of the first push of {value:g}",
              took is not None and took <= bound, required=True, seconds=None if took is None else round(took, 1),
              desired_first_seen_s=None if first_desired is None else round(first_desired, 1), load=loadavg())
        return t0, took

    phase("K2 push 250")
    t_k2, took = ramp("K2", 250, 3, 3)
    phase("K3 push 10000")
    t_k3, took3 = ramp("K3", 10000, 4, 4)
    time.sleep(15)
    phase("K3b push 0")
    t_k3b, took3b = ramp("K3b", 0, 1, 1)
    # cooldown gaps over the autoscaler-made changes of K2 to K3b
    rows = poll.window(t_k2 - 1, now())
    changes, prev = [], None
    for r in rows:
        if prev is not None and r["desired"] != prev["desired"]:
            changes.append((r["t0"], prev["desired"], r["desired"]))
        prev = r
    gaps, bad = [], []
    for (t, a, b), (tp, _, _) in zip(changes[1:], changes):
        gap = t - tp
        need = 5.0 if b > a else 10.0
        gaps.append((a, b, round(gap, 1)))
        if gap < need - 1.0:
            bad.append((a, b, round(gap, 1)))
    check("K3c consecutive count changes keep the cooldowns (5 s up, 10 s down, minus 1 s of polling slack)", not bad and bool(changes),
          changes=[(round(t, 1), a, b) for t, a, b in changes], gaps=gaps, bad=bad)
    # K4
    phase("K4 push 250, then stop")
    t_k4, took4 = ramp("K4 ramp to 3", 250, 3, 3)
    sleep_until(now() + 15)
    pusher.pause()
    ok_pushes = [p for p in pusher.log if not p["err"]]
    L = max(p["t1"] for p in ok_pushes)
    phase("K4 pushes stopped")
    at_L = poll.last()
    sleep_until(L + 92)
    w60 = poll.window(L, L + 60)
    w90 = poll.window(L + 60, L + 92)
    check("K4 after the pushes stop the count does not fall below 3 for 60 s (3 x max_age)",
          bool(w60) and at_L is not None and at_L["desired"] == 3 and min(r["desired"] for r in w60) >= 3
          and min(r["ready"] for r in w60) >= 3,
          last_push_end_s=round(L, 1), polls=len(w60), min_desired=min(r["desired"] for r in w60) if w60 else None,
          min_ready=min(r["ready"] for r in w60) if w60 else None, count_at_last_push=at_L and at_L["desired"],
          min_desired_60_to_92s=min(r["desired"] for r in w90) if w90 else None)
    # K5
    phase("K5 stale sample")
    r_before = poll.last()
    hold_start = r_before is not None and r_before["desired"] == 3 and r_before["ready"] >= 3
    ts = datetime.now(timezone.utc) - timedelta(seconds=35)
    t_push = now()
    pusher.push(0, timestamp=ts, tag="@-35s")
    last_push = pusher.log[-1]
    seen = None
    for _ in range(20):
        try:
            m = C.apps.metrics(QAPP)
            if m.custom.get("queue_depth") == 0.0:
                seen = (m.custom.get("queue_depth"), int(m.timestamp.timestamp() * 1000), ms_of(ts))
                break
        except Exception:  # noqa: BLE001
            pass
        time.sleep(0.5)
    check("K5a the push with a timestamp 35 s in the past is accepted and visible in apps.metrics", last_push["err"] is None
          and seen is not None, error=last_push["err"], read=seen, count_before=r_before and r_before["desired"])
    sleep_until(t_push + 60)
    w = poll.window(t_push, t_push + 60)
    check("K5 a sample older than max_age never causes a scale-down: desired_pods stays 3 for 60 s",
          hold_start and bool(w) and min(r["desired"] for r in w) >= 3 and min(r["ready"] for r in w) >= 3,
          start_count=r_before and (r_before["desired"], r_before["ready"]), polls=len(w),
          min_desired=min(r["desired"] for r in w) if w else None, min_ready=min(r["ready"] for r in w) if w else None,
          first_row_below_3=next(((round(r["t0"] - t_push, 1), r["desired"]) for r in w if r["desired"] < 3), None))
    phase("K5b push 0 fresh")
    ramp("K5b", 0, 1, 1)
    # K6
    phase("K6 push 350")
    ramp("K6 ramp to 4", 350, 4, 4)
    time.sleep(8)
    pods0 = sorted(p.id for p in C.apps.pods(QAPP))
    s_before = C.apps.status(QAPP)
    decl0 = C.apps.get(QAPP).to_dict()
    phase("K6 identical redeploy")
    t_dep = now()
    dep2 = B.deploy(qapp())
    check("K6a identical redeploy has action unchanged", dep2.action == "unchanged", action=dep2.action)
    steady("K6b identical redeploy: count, pods, revision and generation kept for 45 s", poll, C, t_dep, 45, 4, pods0, s_before)
    check("K6c the declaration is unchanged after the identical redeploy", C.apps.get(QAPP).to_dict() == decl0)
    # K6b
    phase("K6b changed policy within the bounds")
    t_dep = now()
    dep3 = B.deploy(qapp(max_=6, down="20s"))
    check("K6d a changed policy (max 6, scale_down_cooldown 20s) has action updated", dep3.action == "updated", action=dep3.action)
    steady("K6e changed policy within bounds: count and pods kept for 45 s", poll, C, t_dep, 45, 4, pods0, s_before,
           strict=False)
    b6 = C.apps.get(QAPP).to_dict()["scale"]
    check("K6f the new policy is the declared one (max 6, 20000 ms)", b6["max"] == 6 and b6["scale_down_cooldown"] == 20000, scale=b6)
    # K7
    phase("K7 max=2 while at 4")
    t_dep = now()
    dep4 = B.deploy(qapp(max_=2))
    s_now = C.apps.status(QAPP)
    check("K7a the deploy with max=2 has action updated", dep4.action == "updated", action=dep4.action,
          desired_right_after=s_now.desired_pods)
    cond = lambda r: r["desired"] == 2 and r["ready"] == 2  # noqa: E731
    deadline = now() + 180
    while now() < deadline:
        r = poll.last()
        if r and r["t0"] >= t_dep and cond(r):
            break
        time.sleep(0.5)
    row = poll.first(cond, t_dep)
    took = None if row is None else row["t1"] - t_dep
    check("K7b within 60 s of the deploy desired_pods 2 and ready_pods 2", took is not None and took <= 60,
          seconds=None if took is None else round(took, 1))
    first2 = poll.first(lambda r: r["desired"] == 2, t_dep)
    if row is not None:
        sleep_until(row["t1"] + 30)
        w = poll.window(row["t0"], row["t0"] + 30)
        check("K7c for 30 s after that desired_pods stays 2 and ready_pods 2 (pushes still recommend 4)",
              bool(w) and all(r["desired"] == 2 and r["ready"] == 2 for r in w), polls=len(w),
              min_max_desired=(min(r["desired"] for r in w), max(r["desired"] for r in w)) if w else None,
              desired_first_2_s=None if first2 is None else round(first2["t1"] - t_dep, 1))
    phase("end")
    pusher.pause()


def steady(label, poll, C, t0, seconds, desired, pods0, s_before, strict=True):
    ids_bad, polls = [], 0
    end = t0 + seconds
    while now() < end:
        try:
            ids = sorted(p.id for p in C.apps.pods(QAPP))
            polls += 1
            if ids != pods0:
                ids_bad.append((round(now() - t0, 1), ids))
        except Exception as exc:  # noqa: BLE001
            ids_bad.append((round(now() - t0, 1), repr(exc)[:60]))
        time.sleep(2.0)
    w = poll.window(t0, end)
    rows_bad = [(round(r["t0"] - t0, 1), r["desired"], r["ready"], r["state"], r["rev"], r["gen"]) for r in w
                if r["desired"] != desired or r["ready"] != desired or r["state"] != "ready"
                or (strict and (r["gen"] != s_before.generation or r["rev"] != s_before.revision))]
    check(label, not ids_bad and not rows_bad and len(w) >= int(seconds * 0.8) and polls >= int(seconds / 2 * 0.8),
          polls=len(w), pod_reads=polls, bad_rows=rows_bad[:5], bad_pod_ids=ids_bad[:3], pods=pods0,
          revision_before=s_before.revision, generation_before=s_before.generation,
          revision_after=w[-1]["rev"] if w else None, generation_after=w[-1]["gen"] if w else None)


def run_cpu(B, C, poll, phase):
    phase("K8 default rules, busy pod")
    app = capp()
    t0 = now()
    dep = B.deploy(app)
    check("K8a deploy action is created", dep.action == "created", action=dep.action)
    back = C.apps.get(CAPP).to_dict()["scale"]
    check("K8b the default rules read back: cpu 70, cooldowns 30 s and 5 min",
          back["rules"] == [{"type": "cpu", "target": 70}] and (back["scale_up_cooldown"], back["scale_down_cooldown"]) == (30000, 300000),
          back=back)
    cond = lambda r: r["desired"] > 1 and r["ready"] > 1  # noqa: E731
    while now() < t0 + 190:
        r = poll.last()
        if r and cond(r):
            break
        time.sleep(1.0)
    row = poll.first(cond, t0)
    first_d = poll.first(lambda r: r["desired"] > 1, t0)
    took = None if row is None else row["t1"] - t0
    check("K8c within 180 s of the deploy desired_pods and ready_pods are above 1", took is not None and took <= 180,
          seconds=None if took is None else round(took, 1),
          desired_above_1_s=None if first_d is None else round(first_d["t1"] - t0, 1), load=loadavg())
    sleep_until(now() + 20)
    w = poll.window(t0, now())
    check("K8d desired_pods stays within [1, 4]", bool(w) and 1 <= min(r["desired"] for r in w) and max(r["desired"] for r in w) <= 4,
          max_desired=max(r["desired"] for r in w) if w else None, final=(w[-1]["desired"], w[-1]["ready"]) if w else None)
    phase("end")


# ── driver ─────────────────────────────────────────────────────────────────────────────────────


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["scripted", "live"])
    ap.add_argument("out")
    ap.add_argument("--skip-cpu", action="store_true")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)
    say(f"python {sys.version.split()[0]}; SDK {nca.__file__}; mode {args.mode}")
    say(f"uptime {open('/proc/loadavg').read().strip()}")
    try:
        if args.mode == "scripted":
            scripted(args.out)
        else:
            live_part(args.out, args.skip_cpu)
    finally:
        say(f"uptime {open('/proc/loadavg').read().strip()}")
        with open(os.path.join(args.out, f"results-{args.mode}.json"), "w") as f:
            json.dump(RESULTS, f, indent=1, default=str)
    failed = [r["id"] for r in RESULTS if r["required"] and not r["ok"]]
    say(f"{sum(1 for r in RESULTS if r['ok'])} of {len(RESULTS)} checks passed; required failed: {failed}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
