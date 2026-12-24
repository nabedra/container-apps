#!/usr/bin/env python3
# 1.2.6 copy of docs/testing/1.2.2-backlog/helpers/COR-082/run.py: the load goes on 40 s after the update (READINGS); the ingress units' journal is kept.
"""COR-082 on a live cluster: a rolling update serves with no failed request.

Runs on the WSL host against the cluster of ``enroll.sh`` (m1 init and ingress, m2 joined with --ingress,
m3 worker) and two client containers c1 (<subnet>.41, sends to m1:80) and c2 (<subnet>.42, sends to m2:80) made
by ``run.sh``. App ``web``, ``scale=3``, ``Route("roll.test", https=False)``, ``health="/healthz"``, the image
``live/cor082:v1`` or ``:v2`` (the backend reports ``BACKEND_VERSION`` of its image).

Fixed before the first run (the definitions the checks use):

  * A run: clients start (50 requests per second each, open loop, new connection per request, 2 s timeout),
    run PRE_S = 15 s on v1 alone, then ``cluster.deploy(web v2)``; the rollout completes when
    ``GET /v3/deployments/{id}`` first answers ``state == "ready"`` (docs/api/v2.md section 10, rule 5, which v3
    keeps: the desired pods all run the target generation and are ready, and no older-generation pod is left).
    It is polled every 0.25 s. ``t_done_hi`` is the time that answer arrived; ``t_done_lo`` the time the poll
    before it began (the completion lies between the two; the 5 s rule is judged against ``t_done_lo`` too).
    The clients stop starting requests POST_S = 30 s after ``t_done_hi``.
  * A request FAILS unless its kind is ``ok`` (status 200, the whole body, the backend's JSON); the kinds are
    502, 503, 504, reset, refused, timeout, any other status (its number) and truncated (client.py).
  * PASS of a run: 0 failed requests of at least 6,000; v1 and v2 answers both seen between the update call and
    ``t_done_hi``; every request started in the last 25 s of the run (before the last due time) is a v2 answer;
    no v1 answer to a request started at or after ``t_done_lo + 5 s``; each v2 pod that served a request got its
    first request at least 10.0 s after its first passing ready probe (both on the pod's own clock); each v1 pod
    that got SIGTERM answered its last request (end of the answer) before the SIGTERM.
  * Load: ``/proc/loadavg`` at the start and the end of each run, and every 5 s.
  * With ``--control`` the same run is made against the daemon with a mutation; the expectation is that at least
    one request fails.

Usage: run.py OUT_DIR [--control] [--runs 3]
Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, PYTHONPATH=<clone>/sdk/python/src. The admin key is never printed.
"""
import argparse
import collections
import glob
import gzip
import json
import os
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

from nabedra_container_apps import App, Cluster, Route  # noqa: E402

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument("--control", action="store_true")
ap.add_argument("--runs", type=int, default=3)
ARGS = ap.parse_args()
OUT = os.path.abspath(ARGS.out)
os.makedirs(OUT, exist_ok=True)

PRE_S = 15.0
POST_S = 40.0
QUIET_S = 20.0
RATE = 50
TIMEOUT_S = 2.0
LAST_S = 25.0
DONE_AFTER_S = 5.0
HOLD_S = 10.0
MIN_REQUESTS = 6000
LATE_S = 0.05
DOMAIN = "roll.test"
NAME = "web"
INGRESS = {"c1": "m1", "c2": "m2"}
IMG = {v: f"{live.SUBNET}.29:5000/live/cor082:{v}" for v in ("v1", "v2")}
MACHINES = ("m1", "m2", "m3")

T0 = time.monotonic()
LOG = open(os.path.join(OUT, "run.log"), "w")
CHECKS = []


def say(*a):
    line = f"{time.monotonic() - T0:7.1f}s " + " ".join(str(x) for x in a)
    print(line, flush=True)
    LOG.write(line + "\n")
    LOG.flush()


def check(name, ok, detail=""):
    CHECKS.append({"name": name, "ok": bool(ok), "detail": detail})
    say(("PASS " if ok else "FAIL ") + name + (": " + detail if detail else ""))


def loadavg():
    return open("/proc/loadavg").read().split()[0]


def ip(m):
    return live.ip_of(m)


def cname(c):
    return f"{live.PREFIX}-{c}"


def ts(t):
    return time.strftime("%H:%M:%S", time.gmtime(t)) + ".%03d" % int((t % 1) * 1000)


def make_cluster():
    return Cluster(f"https://{ip('m2')}:7400", api_key=live.api_key())


SRC = open(os.path.join(HERE, "backend.py")).read()


def web(version):
    return App(NAME, image=IMG[version], command=["python3", "-u", "-c", SRC], port=8080, health="/healthz",
               scale=3, routes=[Route(DOMAIN, https=False)], reserved_cpu=0.2, reserved_memory="96Mi")


# ── background collectors ──────────────────────────────────────────────────────────────────────────

class Followers:
    """``docker logs -f -t`` of every container that starts on m1, m2 and m3 (the inner Docker of each machine), to
    files under logs/. Containers already running when this starts are followed too."""

    def __init__(self, outdir):
        self.dir = os.path.join(outdir, "logs")
        os.makedirs(self.dir, exist_ok=True)
        self.procs = []
        self.seen = set()
        self.lock = threading.Lock()
        self.stopped = False

    def follow(self, m, cid):
        with self.lock:
            if (m, cid) in self.seen or self.stopped:
                return
            self.seen.add((m, cid))
        f = open(os.path.join(self.dir, f"{m}-{cid[:12]}.log"), "wb")
        p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "logs", "-f", "-t", cid],
                             stdout=f, stderr=subprocess.STDOUT)
        self.procs.append((p, f))

    def watch(self, m):
        p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--filter", "type=container",
                              "--filter", "event=start", "--format", "{{.Actor.ID}}"], stdout=subprocess.PIPE, text=True)
        self.procs.append((p, None))
        for line in p.stdout:
            if line.strip():
                self.follow(m, line.strip())

    def start(self):
        for m in MACHINES:
            threading.Thread(target=self.watch, args=(m,), daemon=True).start()
        time.sleep(1.0)
        for m in MACHINES:
            for cid in live.mx(m, "docker", "ps", "-q", check=False).split():
                self.follow(m, cid)

    def stop(self):
        self.stopped = True
        for p, f in self.procs:
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass
        for p, f in self.procs:
            try:
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                p.kill()
            if f:
                f.close()


class PodPoller(threading.Thread):
    """``cluster.apps.pods("web")`` every 0.5 s: (start, end, [pod dicts])."""

    def __init__(self):
        super().__init__(daemon=True)
        self.cluster = make_cluster()
        self.snaps = []
        self.errors = 0
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            t = time.time()
            try:
                pods = [{"id": p.id, "gen": p.generation, "state": p.state, "ready": p.ready, "addr": list(p.addresses),
                         "machine": p.machine_id, "image": p.image, "slot": p.slot} for p in self.cluster.apps.pods(NAME)]
                self.snaps.append((t, time.time(), pods))
            except Exception:  # noqa: BLE001
                self.errors += 1
            self.stop.wait(max(0.0, 0.5 - (time.time() - t)))


class EventWatcher(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.cluster = make_cluster()
        self.events = []
        self.watch = None

    def run(self):
        try:
            self.watch = self.cluster.watch(events=["pod.*", "app.*"])
            for ev in self.watch:
                self.events.append({"local": time.time(), "ts": ev.timestamp.timestamp(), "type": ev.type, "app": ev.app_id,
                                    "machine": ev.machine_id, "data": ev.data})
        except Exception as e:  # noqa: BLE001
            self.events.append({"local": time.time(), "type": "watch.error", "err": str(e)[:200]})


class LoadSampler(threading.Thread):
    def __init__(self):
        super().__init__(daemon=True)
        self.samples = []
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            self.samples.append((time.time(), float(loadavg())))
            self.stop.wait(5.0)


# ── helpers on the cluster ─────────────────────────────────────────────────────────────────────────

def probe(m, n=1, timeout=3):
    import http.client
    out = []
    for _ in range(n):
        try:
            c = http.client.HTTPConnection(ip(m), 80, timeout=timeout)
            c.request("GET", "/probe", headers={"Host": DOMAIN, "Connection": "close"})
            r = c.getresponse()
            body = r.read()
            info = json.loads(body) if r.status == 200 else {}
            out.append((r.status, info.get("version"), info.get("boot")))
            c.close()
        except Exception as e:  # noqa: BLE001
            out.append((None, type(e).__name__, None))
    return out


def stable(cluster, version):
    """Exactly 3 pods listed, all ready, all of one generation, none draining or pending. (The version is read from the
    answers, in ``ensure``: the pod's image field is the pinned digest reference without the tag.)"""
    pods = cluster.apps.pods(NAME)
    return len(pods) == 3 and all(p.ready and p.state == "ready" for p in pods) and len({p.generation for p in pods}) == 1


def ensure(cluster, version):
    t = time.monotonic()
    dep = cluster.deploy(web(version))
    dep.wait_ready(timeout="600s")
    live.wait_until(f"3 ready pods of {version}", lambda: stable(cluster, version), 300, every=1)
    seen = {}

    def routed():
        for m in ("m1", "m2"):
            r = probe(m, 9)
            if any(x[0] != 200 or x[1] != version for x in r):
                return False
            seen.setdefault(m, set()).update(x[2] for x in r)
        return all(len(v) == 3 for v in seen.values())

    live.wait_until(f"both ingress machines answer {version} from 3 pods", routed, 180, every=2)
    say(f"{version} deployed and routed after {time.monotonic() - t:.1f} s; quiet for {QUIET_S:.0f} s")
    time.sleep(QUIET_S)
    live.wait_until("still stable", lambda: stable(cluster, version), 60, every=1)


def start_clients(k):
    procs = {}
    for c, m in INGRESS.items():
        subprocess.run(["docker", "exec", cname(c), "rm", "-f", f"/tmp/stop{k}", f"/tmp/res{k}.jsonl"], check=True)
        procs[c] = subprocess.Popen(["docker", "exec", "-i", cname(c), "python3", "/client.py", "--ip", ip(m), "--host", DOMAIN,
                                     "--rate", str(RATE), "--timeout", str(TIMEOUT_S), "--stopfile", f"/tmp/stop{k}",
                                     "--out", f"/tmp/res{k}.jsonl"], stdout=subprocess.PIPE, text=True)
    t0 = {}
    for c, p in procs.items():
        line = p.stdout.readline()
        t0[c] = float(line.split("t0=")[1])
    return procs, t0


def stop_clients(k, procs):
    t = time.time()
    for c in INGRESS:
        subprocess.run(["docker", "exec", cname(c), "touch", f"/tmp/stop{k}"], check=True)
    summaries, recs = {}, {}
    for c, p in procs.items():
        out, _ = p.communicate(timeout=60)
        summaries[c] = json.loads(out.strip().splitlines()[-1])
        raw = subprocess.run(["docker", "exec", cname(c), "cat", f"/tmp/res{k}.jsonl"], capture_output=True, text=True, check=True).stdout
        recs[c] = [json.loads(x) for x in raw.splitlines() if x.strip()]
        for r in recs[c]:
            r["ingress"] = INGRESS[c]
    return t, summaries, recs


# ── analysis ───────────────────────────────────────────────────────────────────────────────────────

def parse_backend_logs(outdir):
    """boot -> dict of the COR082 lines of every follower file."""
    pods = {}
    for path in sorted(glob.glob(os.path.join(outdir, "logs", "*.log"))):
        m = os.path.basename(path).split("-")[0]
        for line in open(path, "rb").read().decode("utf-8", "replace").splitlines():
            if " COR082 " not in line:
                continue
            body = line.split(" COR082 ", 1)[1].split()
            tag, kv = body[0], dict(x.split("=", 1) for x in body[1:] if "=" in x)
            p = pods.setdefault(kv["boot"], {"boot": kv["boot"], "version": kv["version"], "machine": m})
            t = float(kv["t"])
            if tag == "START":
                p.update(start=t, host=kv.get("host"), addr=kv.get("addr"))
            elif tag == "PROBE":
                p["probe_" + kv["kind"]] = t
            elif tag == "FIRST_REQUEST":
                p["first_request"] = t
            elif tag == "SIGTERM":
                p.update(sigterm=t, inflight=int(kv["inflight"]), served=int(kv["served"]),
                         last_request_start=None if kv["last_request_start"] == "none" else float(kv["last_request_start"]),
                         last_request_end=None if kv["last_request_end"] == "none" else float(kv["last_request_end"]))
    return pods


def pod_transitions(snaps):
    """pod id -> [(t, state, ready)] at each change as the polls saw it."""
    out = collections.OrderedDict()
    for t0, t1, pods in snaps:
        for p in pods:
            seq = out.setdefault(p["id"], {"gen": p["gen"], "addr": p["addr"], "machine": p["machine"], "image": p["image"], "tr": []})
            key = (p["state"], p["ready"])
            if not seq["tr"] or seq["tr"][-1][1:] != key:
                seq["tr"].append((t1, p["state"], p["ready"]))
            seq["last_seen"] = t1
            if p["addr"]:
                seq["addr"] = p["addr"]
    return out


def collect_logs(k, t_from, t_to, failures):
    """The daemon's journal and the proxy's log on each machine for the run's window, gzipped under logs/."""
    d = os.path.join(OUT, "logs")
    since = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t_from))
    until = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(t_to))
    for m in MACHINES:
        r = live.mx(m, "journalctl", "-u", "nca", "--utc", "--since", since, "--until", until, "-o", "short-precise", "--no-pager",
                    check=False, timeout=120)
        with gzip.open(os.path.join(d, f"run{k}-{m}-daemon.log.gz"), "wt") as f:
            f.write(r)
    for m in ("m1", "m2"):
        r = live.mx(m, "journalctl", "-u", "nca-ingress*", "--utc", "--since", since, "--until", until, "-o", "short-precise",
                    "--no-pager", check=False, timeout=120)
        with gzip.open(os.path.join(d, f"run{k}-{m}-ingress.log.gz"), "wt") as f:
            f.write(r)
        names = live.mx(m, "docker", "ps", "--format", "{{.ID}} {{.Names}} {{.Image}}", check=False).splitlines()
        for line in names:
            cid, name, image = (line.split() + ["", "", ""])[:3]
            if "caddy" in image.lower() or "proxy" in name.lower():
                err = subprocess.run(["docker", "exec", live.container(m), "docker", "logs", "--since", str(int(t_from)),
                                      "--until", str(int(t_to) + 1), cid], capture_output=True, text=True)
                with gzip.open(os.path.join(d, f"run{k}-{m}-proxy-{cid[:12]}.log.gz"), "wt") as f:
                    f.write(err.stdout + err.stderr)


def analyze(k, d):
    """d: the run's raw data. Returns the summary; adds checks."""
    recs = sorted(d["recs"], key=lambda r: r["due"])
    n = len(recs)
    t_update, lo, hi = d["t_update"], d["t_done_lo"], d["t_done_hi"]
    kinds = collections.Counter(r["kind"] for r in recs)
    by_ing = {m: collections.Counter(r["kind"] for r in recs if r["ingress"] == m) for m in INGRESS.values()}
    failed = [r for r in recs if r["kind"] != "ok"]
    last_due = max(r["due"] for r in recs)
    first_due = min(r["due"] for r in recs)
    window = [r for r in recs if t_update <= r["send"] <= hi]
    ver_window = collections.Counter(r.get("version") for r in window if r["kind"] == "ok")
    ver_all = collections.Counter(r.get("version") for r in recs if r["kind"] == "ok")
    tail = [r for r in recs if r["send"] >= last_due - LAST_S]
    tail_bad = [r for r in tail if r["kind"] != "ok" or r.get("version") != "v2"]
    after5 = [r for r in recs if r["send"] >= lo + DONE_AFTER_S]
    after5_v1 = [r for r in after5 if r.get("version") == "v1"]
    v1_resp = [r for r in recs if r.get("version") == "v1"]
    last_v1 = max((r["send"] for r in v1_resp), default=None)
    first_v2 = min((r["send"] for r in recs if r.get("version") == "v2"), default=None)
    lag = sorted(r["lag"] for r in recs)
    rate = {m: None for m in INGRESS.values()}
    for c, m in INGRESS.items():
        rr = [r for r in recs if r["ingress"] == m]
        span = max(r["due"] for r in rr) - min(r["due"] for r in rr) + 1.0 / RATE
        rate[m] = round(len(rr) / span, 3)
    ms = sorted(r["ms"] for r in recs if r["kind"] == "ok")
    in_window = len(window)
    S = {"run": k, "requests": n, "requests_in_rollout_window": in_window, "kinds": dict(kinds), "kinds_by_ingress": {m: dict(c) for m, c in by_ing.items()},
         "failed": len(failed), "rate_per_ingress": rate, "late_over_50ms": sum(1 for x in lag if x > LATE_S),
         "late_over_250ms": sum(1 for x in lag if x > 0.25), "lag_max_ms": round(lag[-1] * 1000, 1), "lag_p99_ms": round(lag[int(len(lag) * 0.99)] * 1000, 1),
         "answer_ms_median": ms[len(ms) // 2] if ms else None, "answer_ms_p99": ms[int(len(ms) * 0.99)] if ms else None, "answer_ms_max": ms[-1] if ms else None,
         "t_update": t_update, "t_done_lo": lo, "t_done_hi": hi, "rollout_s": round(hi - t_update, 2), "run_s": round(last_due - first_due, 1),
         "versions_in_rollout": dict(ver_window), "versions_all": dict(ver_all), "last_v1_send_minus_done_lo": None if last_v1 is None else round(last_v1 - lo, 2),
         "last_v1_send_minus_done_hi": None if last_v1 is None else round(last_v1 - hi, 2),
         "first_v2_send_minus_update": None if first_v2 is None else round(first_v2 - t_update, 2),
         "tail_25s_requests": len(tail), "tail_25s_not_v2": len(tail_bad), "after_5s_requests": len(after5), "after_5s_v1": len(after5_v1),
         "load_start": d["load_start"], "load_end": d["load_end"], "load_max": max(v for _, v in d["load"]) if d["load"] else None}
    pods = d["pods"]
    mine = {b: p for b, p in pods.items() if p.get("start", 0) >= t_update - 1 and p["version"] == "v2"}
    old = {b: p for b, p in pods.items() if p["version"] == "v1" and "sigterm" in p and t_update <= p["sigterm"] <= hi + 40}
    holds, gaps = [], []
    for b, p in sorted(mine.items(), key=lambda x: x[1]["start"]):
        row = {"boot": b, "addr": p.get("addr"), "machine": p["machine"], "start": p["start"], "probe_ready": p.get("probe_ready"),
               "first_request": p.get("first_request"), "sigterm": p.get("sigterm")}
        if p.get("probe_ready") and p.get("first_request"):
            row["first_request_minus_probe"] = round(p["first_request"] - p["probe_ready"], 2)
        holds.append(row)
    for b, p in sorted(old.items(), key=lambda x: x[1]["sigterm"]):
        row = {"boot": b, "addr": p.get("addr"), "machine": p["machine"], "sigterm": p["sigterm"], "inflight_at_sigterm": p["inflight"],
               "served": p["served"], "last_request_start": p["last_request_start"], "last_request_end": p["last_request_end"]}
        if p["last_request_end"] is not None:
            row["sigterm_minus_last_request_end"] = round(p["sigterm"] - p["last_request_end"], 3)
        gaps.append(row)
    S["new_pods"], S["old_pods_sigterm"] = holds, gaps
    # pod and event timeline of the rollout for the note
    S["pod_transitions"] = {pid: {"gen": v["gen"], "addr": v["addr"], "machine": v["machine"], "tr": [(round(t, 2), s, r) for t, s, r in v["tr"]]}
                            for pid, v in d["transitions"].items()}

    ctl = ARGS.control
    say(f"run {k}: {n} requests ({in_window} between the update call and the end of the rollout), kinds {dict(kinds)}, "
        f"rollout {S['rollout_s']} s, run {S['run_s']} s, rate {rate}, late>50ms {S['late_over_50ms']} (max {S['lag_max_ms']} ms), "
        f"load {d['load_start']} -> {d['load_end']} (max {S['load_max']})")
    if ctl:
        check(f"run {k} control: at least 1 failed request", len(failed) >= 1, f"{len(failed)} failed of {n}: {dict(kinds)}")
    else:
        check(f"run {k}: at least {MIN_REQUESTS} requests", n >= MIN_REQUESTS, f"{n} (rollout window {in_window})")
        check(f"run {k}: 0 failed requests", not failed, f"{len(failed)} of {n}: {dict(kinds)}; by ingress {S['kinds_by_ingress']}")
        check(f"run {k}: v1 and v2 answers both seen between the update call and the end of the rollout",
              ver_window.get("v1", 0) > 0 and ver_window.get("v2", 0) > 0, str(dict(ver_window)))
        check(f"run {k}: the last {LAST_S:.0f} s are 100 percent v2", not tail_bad and len(tail) > 0, f"{len(tail)} requests, {len(tail_bad)} not v2 ok")
        check(f"run {k}: no v1 answer to a request started {DONE_AFTER_S:.0f} s or more after the rollout completed",
              not after5_v1, f"{len(after5)} requests, {len(after5_v1)} v1; last v1 request started {S['last_v1_send_minus_done_lo']} s after t_done_lo, "
              f"{S['last_v1_send_minus_done_hi']} s after t_done_hi")
        bad_hold = [h for h in holds if h.get("first_request_minus_probe") is not None and h["first_request_minus_probe"] < HOLD_S]
        served = [h for h in holds if h.get("first_request_minus_probe") is not None]
        check(f"run {k}: each new pod got its first request at least {HOLD_S:.0f} s after its first passing ready probe",
              len(holds) >= 3 and len(served) >= 1 and not bad_hold,
              f"{len(holds)} new pods, {len(served)} served; first request minus first probe: " +
              ", ".join(str(h.get("first_request_minus_probe")) for h in holds))
        bad_gap = [g for g in gaps if g.get("sigterm_minus_last_request_end") is not None and g["sigterm_minus_last_request_end"] <= 0]
        check(f"run {k}: each old pod answered its last request before it got SIGTERM", len(gaps) >= 3 and not bad_gap,
              f"{len(gaps)} old pods; SIGTERM minus last request end: " + ", ".join(str(g.get("sigterm_minus_last_request_end")) for g in gaps) +
              "; in flight at SIGTERM: " + ", ".join(str(g["inflight_at_sigterm"]) for g in gaps))
    return S, failed


def failure_timeline(k, d, failed, S):
    """Text of what happened around each failed request (at most the first 12): pod states, backend events, daemon events."""
    lines = []
    ev = d["events"]
    for r in failed[:12]:
        t = r["send"]
        lines.append(f"--- run {k} failed request i={r['i']} via {r['ingress']} sent {ts(t)} ({r['kind']}, {r.get('err', '')}, {r['ms']} ms, stage {r.get('stage')}, status {r.get('status')})")
        for b, p in d["pods"].items():
            for tag in ("start", "probe_ready", "first_request", "sigterm", "last_request_end"):
                if tag in p and p[tag] and abs(p[tag] - t) <= 3.0:
                    lines.append(f"    backend {p['version']} {b} on {p['machine']} {p.get('addr')}: {tag} at {ts(p[tag])} ({p[tag] - t:+.3f} s)")
        for pid, v in d["transitions"].items():
            for tt, s, rd in v["tr"]:
                if abs(tt - t) <= 3.0:
                    lines.append(f"    API poll: pod {pid} ({v['machine']}, {v['addr']}) {s} ready={rd} first seen {ts(tt)} ({tt - t:+.3f} s)")
        for e in ev:
            if abs(e["local"] - t) <= 3.0 and e["type"].startswith("pod."):
                lines.append(f"    event {e['type']} {e.get('data', {}).get('pod_id')} received {ts(e['local'])} ({e['local'] - t:+.3f} s)")
    if len(failed) > 12:
        lines.append(f"... {len(failed) - 12} more failed requests not listed here (all are in requests-run{k}.jsonl.gz)")
    return lines


# ── one run ────────────────────────────────────────────────────────────────────────────────────────

def one_run(k, cluster, followers, poller, watcher, sampler):
    say(f"=== run {k}: setup (v1 in place) ===")
    ensure(cluster, "v1")
    load_start = loadavg()
    say(f"run {k}: load average at the start {load_start}; uptime {subprocess.run(['uptime'], capture_output=True, text=True).stdout.strip()}")
    t_run0 = time.time()
    procs, t0 = start_clients(k)
    say(f"run {k}: clients started, first due times {ts(min(t0.values()))}")
    time.sleep(max(0.0, min(t0.values()) + PRE_S - time.time()))
    t_update = time.time()
    dep = cluster.deploy(web("v2"))
    t_ret = time.time()
    say(f"run {k}: update to v2 called at {ts(t_update)}, answered after {t_ret - t_update:.2f} s, deployment {dep.id} ({dep.action})")
    polls = []
    state_changes = []
    t_done_lo = t_done_hi = None
    while time.time() - t_update < 900:
        a = time.time()
        st = dep.status()
        b = time.time()
        polls.append((a, b, st.state))
        if not state_changes or state_changes[-1][1] != st.state:
            state_changes.append((b, st.state))
            say(f"run {k}: deployment {st.state} at {ts(b)} ({b - t_update:.2f} s after the call){' ' + str(st.message) if st.message else ''}")
        if st.state == "ready":
            t_done_hi = b
            t_done_lo = polls[-2][0] if len(polls) > 1 else t_update
            break
        if st.state in ("failed", "superseded", "stopped"):
            break
        time.sleep(0.25)
    if t_done_hi is None:
        say(f"run {k}: rollout did not complete; stopping the clients")
        t_done_hi = t_done_lo = time.time()
    time.sleep(max(0.0, t_done_hi + POST_S - time.time()))
    t_stop, summaries, recs = stop_clients(k, procs)
    say(f"run {k}: clients stopped; summaries " + json.dumps({c: {x: s[x] for x in ("started", "recorded", "kinds")} for c, s in summaries.items()}))
    time.sleep(8.0)  # the old pods' last log lines and the pods' final states
    load_end = loadavg()
    t_run1 = time.time()
    say(f"run {k}: load average at the end {load_end}")
    allrecs = [r for c in recs.values() for r in c]
    with gzip.open(os.path.join(OUT, f"requests-run{k}.jsonl.gz"), "wt") as f:
        for r in sorted(allrecs, key=lambda r: r["send"]):
            f.write(json.dumps(r) + "\n")
    pods = parse_backend_logs(OUT)
    d = {"recs": allrecs, "t_update": t_update, "t_done_lo": t_done_lo, "t_done_hi": t_done_hi, "load_start": load_start, "load_end": load_end,
         "load": [x for x in sampler.samples if t_run0 <= x[0] <= t_run1], "pods": pods,
         "transitions": pod_transitions([s for s in poller.snaps if t_run0 - 5 <= s[0] <= t_run1]),
         "events": [e for e in watcher.events if t_run0 - 5 <= e["local"] <= t_run1]}
    S, failed = analyze(k, d)
    S["polls_deployment"] = [(round(a, 3), round(b, 3), s) for a, b, s in polls[-6:]]
    S["deployment_state_changes"] = [(round(t, 3), s) for t, s in state_changes]
    S["clients"] = summaries
    S["events"] = [{"local": round(e["local"], 3), "type": e["type"], "pod": e.get("data", {}).get("pod_id"), "machine": e.get("machine")}
                   for e in d["events"] if e["type"].startswith(("pod.", "app."))]
    S["pods_backend"] = {b: p for b, p in pods.items() if p.get("start", 0) >= t_run0 - 60 or "sigterm" in p}
    tl = failure_timeline(k, d, failed, S)
    S["failure_timeline"] = tl
    for line in tl:
        say(line)
    collect_logs(k, t_run0 - 2, t_run1, failed)
    with open(os.path.join(OUT, f"summary-run{k}.json"), "w") as f:
        json.dump(S, f, indent=1, default=str)
    return S


def main():
    say(f"COR-082 {'CONTROL' if ARGS.control else 'product'} run; prefix {live.PREFIX}; subnet {live.SUBNET}; images {IMG}")
    cluster = make_cluster()
    machines = [{"id": m.id, "address": m.address, "role": getattr(m, "role", None), "ingress": getattr(m, "ingress", None),
                 "state": getattr(m, "state", None)} for m in cluster.machines.list()]
    say("machines:", json.dumps(machines))
    followers = Followers(OUT)
    followers.start()
    poller, watcher, sampler = PodPoller(), EventWatcher(), LoadSampler()
    poller.start()
    watcher.start()
    sampler.start()
    results = []
    try:
        for k in range(1, ARGS.runs + 1):
            results.append(one_run(k, cluster, followers, poller, watcher, sampler))
    finally:
        poller.stop.set()
        sampler.stop.set()
        try:
            if watcher.watch:
                watcher.watch.close()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(1.0)
        followers.stop()
    with open(os.path.join(OUT, "checks.json"), "w") as f:
        json.dump(CHECKS, f, indent=1)
    bad = [c for c in CHECKS if not c["ok"]]
    say(f"{len(CHECKS) - len(bad)} checks passed, {len(bad)} failed")
    for c in bad:
        say("FAILED:", c["name"], c["detail"])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
