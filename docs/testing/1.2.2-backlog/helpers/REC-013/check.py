#!/usr/bin/env python3
"""REC-013 on a live cluster of three machines (run.sh makes it): a runtime restart brings every instance back once.

Machine m2 is the target. It hosts four stateless instances (web/main/1, web/main/4, api/main/1, aux/main/1) and one
stateful one (db/main/1, a ``local`` volume with a checksum file). Everything is read from the host: SDK clients on
m1, ``docker exec`` into the machine containers. Plan (REC013_PLAN, default below): five faults on the engine inside m2:
    restart  systemctl restart docker
    restart
    crash    kill -9 of dockerd (systemd restarts it: Restart=always)
    restart
    hold     systemctl stop docker.socket docker.service, redeploy ``web`` with scale 4 (its slot 4 is on m2), 120 s,
             systemctl start docker.socket docker.service

Bound for one restart: machine_reconcile_interval + 30 s + start and readiness time (prep.json), counted from the
moment ``docker ps`` answers again. "Ready" for an instance: from some moment on, in every later sample, its container is
``running`` in the engine's listing, a curl of its health path from inside the machine answers 200, and the controllers list
the pod ready; the moment is the latest of the three.

Raw files in OUT: sampler.txt (one block per second, see sampler.sh), events.txt (engine container events), pods.jsonl
(controller view of m2's pods and of ``web``, 1 s), api-events.jsonl (committed events), markers.json (one record per
fault), journal-*.txt. ``check.py --analyse OUT`` runs the same checks again on the files of a finished run.

Environment: OUT (directory), REC013_MODE=product|mutant (a label), REC013_PLAN, PREP (default OUT/prep.json).
"""

import collections
import json
import os
import subprocess
import sys
import threading
import time

from common import TARGET, apps, lib, live, mid, parse_ps, sh_in

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.abspath(os.environ["OUT"])
MODE = os.environ.get("REC013_MODE", "product")
PLAN = os.environ.get("REC013_PLAN", "restart,restart,crash,restart,hold").split(",")
HOLD_S = 120.0
CALM_S = 10.0           # the instances must have been ready this long before a fault and after the window
CALM_MAX = 150.0
OBSERVE_TAIL = 15.0     # seconds watched after the bound before the next fault
STATEFUL = "db/main/1"
REMOVED = "web/main/4"  # the slot that a scale of 4 removes, on m2
KEPT_ALL = ["web/main/1", "web/main/4", "api/main/1", "aux/main/1", "db/main/1"]
HEALTH = {"db": "/payload.sha256"}
fails = []


def prep():
    return json.load(open(os.environ.get("PREP", os.path.join(OUT, "prep.json"))))


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(tag, **data):
    lib.log(tag, data)


def key_of(app, slot):
    return f"{app}/main/{slot}"


# ---- samplers on the host ---------------------------------------------------------------------------------------

class Ticker(threading.Thread):
    """Calls ``fn()`` every ``period`` seconds on a fixed grid; each row (the dict returned, plus ``t`` and ``dt``) goes to a jsonl file."""

    def __init__(self, fn, path, period=1.0):
        super().__init__(daemon=True)
        self.fn, self.period = fn, period
        self.stop_ev, self.f = threading.Event(), open(path, "w")
        self.last = None

    def run(self):
        nxt = time.time()
        while not self.stop_ev.is_set():
            t0 = time.time()
            try:
                row = self.fn()
            except Exception as e:  # a call may fail while a controller is busy
                row = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
            row["t"], row["dt"] = round(t0, 3), round(time.time() - t0, 3)
            self.last = row
            self.f.write(json.dumps(row, default=str) + "\n")
            self.f.flush()
            nxt += self.period
            if nxt < time.time() - self.period:
                nxt = time.time()
            self.stop_ev.wait(max(0.0, nxt - time.time()))

    def end(self):
        self.stop_ev.set()
        self.join(30)
        self.f.close()


class Watch:
    """The tickers and the two long-lived streams (sampler, events) inside the machine."""

    def __init__(self, cursor0):
        self.wid = mid(TARGET)
        self.cl_pods, self.cl_ev = lib.cluster("m1"), lib.cluster("m1")
        self.cursor = cursor0
        self.targets = None
        self.t_pods = Ticker(self.pods, os.path.join(OUT, "pods.jsonl"))
        self.t_ev = Ticker(self.events, os.path.join(OUT, "api-events.jsonl"))
        self.procs = []

    def write_targets(self, pods):
        lines = []
        for p in pods:
            if p.app_id and p.addresses:
                lines.append(f"{key_of(p.app_id, p.slot)} {p.addresses[0]} 8080 {HEALTH.get(p.app_id, '/health')}")
        text = "\n".join(sorted(lines)) + "\n"
        if text != self.targets:
            sh_in(TARGET, f"cat > /root/targets <<'EOF'\n{text}EOF\n", timeout=30)
            self.targets = text

    def pods(self):
        c = self.cl_pods
        tp = c.machines.pods(self.wid)
        self.write_targets(tp)
        m = c.machines.get(self.wid)
        wp = c.apps.pods("web")
        return {"machine_state": str(m.state),
                "pods": sorted([[p.app_id, p.slot, p.id, str(p.state), p.ready, list(p.addresses), p.message] for p in tp], key=lambda r: (r[0], r[1])),
                "web": sorted([[p.slot, "m" + (p.machine_id or "?")[-1], str(p.state), p.ready] for p in wp])}

    def events(self):
        ev = lib.events_after(self.cl_ev, self.cursor)
        if ev:
            self.cursor = ev[-1]["id"]
        return {"events": [{"id": e["id"], "type": e["type"], "app_id": e.get("app_id"), "machine_id": e.get("machine_id"),
                            "pod_id": (e.get("data") or {}).get("pod_id")} for e in ev]}

    def start(self):
        for script, name in (("sampler.sh", "sampler.txt"), ("events.sh", "events.txt")):
            f = open(os.path.join(OUT, name), "w")
            self.procs.append((subprocess.Popen(["docker", "exec", live.container(TARGET), "bash", f"/root/{script}"], stdout=f, stderr=subprocess.DEVNULL), f))
        self.t_pods.start()
        self.t_ev.start()

    def end(self):
        for t in (self.t_pods, self.t_ev):
            t.stop_ev.set()
        for t in (self.t_pods, self.t_ev):
            t.end()
        for p, f in self.procs:
            p.terminate()
            f.close()
        sh_in(TARGET, "pkill -f sampler.sh; pkill -f events.sh; pkill -f 'docker events'; true\n", timeout=30)


# ---- helpers of the run -----------------------------------------------------------------------------------------

def machine_pods(c):
    return [p for p in c.machines.pods(mid(TARGET)) if p.app_id]


def ready_set(c):
    return {key_of(p.app_id, p.slot) for p in machine_pods(c) if p.ready and str(p.state) == "ready"}


def running_set():
    _, out = sh_in(TARGET, "docker ps --filter label=nca.alloc --format '{{.Label \"nca.alloc\"}}'\n")
    return {ln.strip() for ln in out.splitlines() if "/" in ln}


def wait_calm(c, expect, deadline_s):
    """Wait until the API lists exactly ``expect`` ready on the machine and the engine runs exactly them, for CALM_S seconds."""
    t_end = time.time() + deadline_s
    since = None
    while time.time() < t_end:
        try:
            ok = ready_set(c) == set(expect) and running_set() == set(expect)
        except Exception:
            ok = False
        if ok:
            since = since or time.time()
            if time.time() - since >= CALM_S:
                return True
        else:
            since = None
        time.sleep(1)
    return False


def run_script(args, timeout=300):
    r = subprocess.run(["docker", "exec", live.container(TARGET), "bash", *args], capture_output=True, text=True, timeout=timeout)
    return r.stdout, r.stderr


def parse_fault(out):
    d = {"ps_before": []}
    mode = None
    for ln in out.splitlines():
        if ln == "PS_BEFORE_BEGIN":
            mode = "ps"
        elif ln == "PS_BEFORE_END":
            mode = None
        elif mode == "ps":
            d["ps_before"].append(ln)
        elif ln.startswith("T_CMD "):
            p = ln.split()
            d["t_cmd"], d["t_cmd_end"], d["cmd_rc"] = float(p[1]), float(p[2]), p[3]
        elif ln.startswith("T_BEGIN "):
            d["t_begin"] = float(ln.split()[1])
        elif ln.startswith("T_ANSWER "):
            d["t_answer"] = float(ln.split()[1])
        elif " " in ln:
            k, v = ln.split(" ", 1)
            d[k.lower()] = v
    return d


def snap():
    out, _ = run_script(["/root/snap.sh"], timeout=60)
    d = {}
    for ln in out.splitlines():
        k, _, v = ln.partition(" ")
        d[k + (" " + v.split()[0] if k == "stat" else "")] = v if k != "stat" else v.split(" ", 1)[1]
    return d


def nca_state():
    _, out = sh_in(TARGET, "systemctl show nca -p MainPID -p NRestarts -p ActiveEnterTimestamp -p ExecMainStartTimestamp\n")
    return dict(ln.split("=", 1) for ln in out.splitlines() if "=" in ln)


def journal(since, until, units):
    ul = " ".join(f"-u {u}" for u in units)
    _, out = sh_in(TARGET, f"journalctl {ul} --since @{int(since)} --until @{int(until) + 1} --no-pager -o short-iso\n", timeout=60)
    return out


def web_listing(c):
    return sorted([[p.slot, "m" + (p.machine_id or "?")[-1], str(p.state), p.ready] for p in c.apps.pods("web")])


# ---- one fault --------------------------------------------------------------------------------------------------

def one(i, kind, c, w, bound, markers):
    tag = f"R{i}-{kind}"
    t_enter = time.time()
    expect_before = KEPT_ALL if REMOVED not in {m.get("removed") for m in markers} else [k for k in KEPT_ALL if k != REMOVED]
    calm = wait_calm(c, expect_before, CALM_MAX)
    observe("CALM", run=tag, calm=calm, waited_s=round(time.time() - t_enter, 1), uptime=" ".join(lib.loadavg()))
    pods_before = [[p.app_id, p.slot, p.id, str(p.state), p.ready, p.machine_id[-1]] for p in machine_pods(c)]
    web_before = web_listing(c)
    snap_before = snap()
    nca_before = nca_state()
    m = {"i": i, "kind": kind, "tag": tag, "calm_before": calm, "pods_before": pods_before, "web_before": web_before, "snap_before": snap_before,
         "nca_before": nca_before, "expect": expect_before, "uptime": " ".join(lib.loadavg())}
    if kind in ("restart", "crash"):
        out, err = run_script(["/root/fault.sh", kind], timeout=300)
        f = parse_fault(out)
        m.update(f)
        m["fault_stderr"] = err[:300]
    else:  # hold: stop, redeploy with web at scale 4, wait 120 s from the moment the stop returned, start
        out, err = run_script(["/root/fault.sh", "stop"], timeout=300)
        f = parse_fault(out)
        m.update(f)
        m["fault_stderr"] = err[:300]
        t_stopped = f["t_cmd_end"]
        t_dep0 = time.time()
        try:
            r = lib.cluster("m1").deploy(apps(4)[0])
            m["receipt"] = {"id": r.id, "revision": r.revision, "action": r.action}
        except Exception as e:
            m["receipt"] = {"error": f"{type(e).__name__}: {str(e)[:200]}"}
        m["t_deploy"], m["t_deploy_end"] = t_dep0, time.time()
        m["web_after_deploy"] = [(round(time.time() - t_dep0, 1), web_listing(c))]
        for _ in range(3):
            time.sleep(1)
            m["web_after_deploy"].append((round(time.time() - t_dep0, 1), web_listing(c)))
        m["removed"] = REMOVED
        time.sleep(max(0.0, t_stopped + HOLD_S - time.time()))
        out2, err2 = run_script(["/root/fault.sh", "start"], timeout=300)
        f2 = parse_fault(out2)
        m["start_cmd"], m["start_cmd_end"], m["t_answer"], m["docker_after"] = f2["t_cmd"], f2["t_cmd_end"], f2["t_answer"], f2.get("docker_after")
        m["held_s"] = round(f2["t_cmd"] - t_stopped, 3)
    observe("FAULT", run=tag, **{k: v for k, v in m.items() if k not in ("snap_before", "pods_before", "web_before", "tag")})
    t_ans = m["t_answer"]
    # the bound runs from t_ans; keep watching a little longer, then wait for calm
    time.sleep(max(0.0, t_ans + bound + OBSERVE_TAIL - time.time()))
    expect_after = [k for k in expect_before if not (kind == "hold" and k == REMOVED)]
    m["expect_after"] = expect_after
    m["calm_after"] = wait_calm(c, expect_after, max(5.0, t_ans + bound + CALM_MAX - time.time()))
    m["t_end"] = time.time()
    m["snap_after"] = snap()
    m["nca_after"] = nca_state()
    if kind == "hold":
        m["web_end"] = web_listing(c)
    for name, units in (("docker", ["docker", "docker.socket"]), ("nca", ["nca"])):
        with open(os.path.join(OUT, f"journal-{tag}-{name}.txt"), "w") as fh:
            fh.write(journal(m["t_begin"] - 2, m["t_end"], units))
    markers.append(m)
    json.dump(markers, open(os.path.join(OUT, "markers.json"), "w"), indent=1, default=str)
    observe("RUN_END", run=tag, calm_after=m["calm_after"], uptime=" ".join(lib.loadavg()))


# ---- analysis of the raw files ------------------------------------------------------------------------------------------

def read_sampler(path):
    samples, cur = [], None
    for ln in open(path):
        ln = ln.rstrip("\n")
        if ln.startswith("S "):
            p = ln.split()
            cur = {"t0": float(p[1]), "t1": float(p[2]), "rc": int(p[3]), "pid": p[4] if len(p) > 4 else "", "C": [], "H": {}}
        elif cur is None:
            continue
        elif ln.startswith("C "):
            p = ln.split()
            if len(p) == 5:
                cur["C"].append({"id": p[1], "alloc": p[2], "state": p[3], "gen": p[4]})
        elif ln.startswith("H "):
            p = ln.split()
            cur["H"][p[1]] = p[2]
        elif ln == "E":
            samples.append(cur)
            cur = None
    return samples


def read_events(path):
    seen, out = set(), []
    for ln in open(path):
        p = ln.rstrip("\n").split("|")
        if len(p) != 6 or not p[0].isdigit():
            continue
        k = (p[0], p[1], p[2])
        if k in seen:
            continue
        seen.add(k)
        out.append({"t": int(p[0]) / 1e9, "action": p[1], "id": p[2], "alloc": p[3], "exit": p[4], "name": p[5]})
    return sorted(out, key=lambda e: e["t"])


def read_jsonl(path):
    return [json.loads(ln) for ln in open(path) if ln.strip()]


def stable_from(rows, ok, t_from, t_to):
    """Earliest time in [t_from, t_to] from which every row (to the end of the window) satisfies ok, or None."""
    sel = [r for r in rows if t_from <= r["t"] <= t_to]
    if not sel or not ok(sel[-1]):
        return None
    k = len(sel)
    while k > 0 and ok(sel[k - 1]):
        k -= 1
    return sel[k]["t"]


def analyse(directory):
    global OUT
    OUT = os.path.abspath(directory)
    pp = prep()
    S, interval = pp["start_ready_s"], pp["machine_reconcile_interval_s"]
    bound = interval + 30 + S
    markers = json.load(open(os.path.join(OUT, "markers.json")))
    samples = read_sampler(os.path.join(OUT, "sampler.txt"))
    events = read_events(os.path.join(OUT, "events.txt"))
    pods = [r for r in read_jsonl(os.path.join(OUT, "pods.jsonl")) if "error" not in r]
    pods_err = sum(1 for r in read_jsonl(os.path.join(OUT, "pods.jsonl")) if "error" in r)
    aev = [dict(e, t=r["t"]) for r in read_jsonl(os.path.join(OUT, "api-events.jsonl")) for e in r.get("events", [])]
    valid = [s for s in samples if s["rc"] == 0]
    observe("PARAMS", mode=MODE, plan=[m["kind"] for m in markers], interval_s=interval, start_ready_s=S, bound_s=bound, hold_s=HOLD_S)
    gaps = [round(b["t0"] - a["t0"], 2) for a, b in zip(samples, samples[1:])]
    vg = [round(b["t0"] - a["t0"], 2) for a, b in zip(valid, valid[1:])]
    observe("CADENCE", samples=len(samples), valid=len(valid), failed=len(samples) - len(valid), rcs=dict(collections.Counter(s["rc"] for s in samples)),
            gap_max_s=max(gaps, default=None), gap_median_s=sorted(gaps)[len(gaps) // 2] if gaps else None, valid_gap_max_s=max(vg, default=None),
            pods_rows=len(pods), pods_row_errors=pods_err, sampler_span_s=round(samples[-1]["t0"] - samples[0]["t0"], 1) if samples else None)

    def counts(s):
        return collections.Counter(c["alloc"] for c in s["C"])

    # the daemon keeps running: one main pid in every sample of the run, and its unit never restarted
    pids = collections.Counter(s["pid"] for s in samples)
    pid0 = markers[0]["nca_before"].get("MainPID")
    check("RUN: the daemon's main pid is the same in every sample of the run, over all faults", len(pids) == 1 and pid0 in pids and pid0 not in ("", "0"),
          pid=pid0, samples=len(samples), pids_seen=dict(pids),
          nca_states=[(m["tag"], m["nca_before"].get("MainPID"), m["nca_before"].get("NRestarts"), m["nca_after"].get("MainPID"), m["nca_after"].get("NRestarts"),
                       m["nca_after"].get("ActiveEnterTimestamp")) for m in markers])
    # exactly one container per instance, at every valid sample
    t_first_fault = markers[0]["t_begin"]
    t_removal = next((m["t_begin"] for m in markers if m["kind"] == "hold"), None)
    bad = []
    removed_seen_zero_at = None
    for s in valid:
        if s["t0"] < markers[0]["t_begin"] - CALM_S:
            continue
        cnt = counts(s)
        unknown = sorted(a for a in cnt if a not in KEPT_ALL)
        for a in KEPT_ALL:
            n = cnt.get(a, 0)
            if a == REMOVED and t_removal is not None and s["t0"] >= t_removal:
                if n > 1 or (removed_seen_zero_at is not None and n != 0):
                    bad.append((round(s["t0"] - t_first_fault, 1), a, n))
                if n == 0 and removed_seen_zero_at is None:
                    removed_seen_zero_at = s["t0"]
            elif n != 1:
                bad.append((round(s["t0"] - t_first_fault, 1), a, n))
        if unknown:
            bad.append((round(s["t0"] - t_first_fault, 1), unknown, "unknown"))
    n_checked = sum(1 for s in valid if s["t0"] >= markers[0]["t_begin"] - CALM_S)
    check("RUN: every valid 1 s sample, all container states counted, has exactly one container for each instance (the removed instance: one, then none, never two or a later one)",
          not bad, valid_samples=n_checked, violations=bad[:12], violation_count=len(bad))
    ids = collections.defaultdict(set)
    for s in valid:
        for c_ in s["C"]:
            ids[c_["alloc"]].add(c_["id"])
    observe("CONTAINER_IDS", distinct_ids={a: len(v) for a, v in sorted(ids.items())})

    for m in markers:
        tag, kind, t_ans = m["tag"], m["kind"], m["t_answer"]
        t_end = m["t_end"]
        lo, hi = m["t_begin"], t_end
        W = [s for s in samples if lo <= s["t0"] <= hi]
        V = [s for s in W if s["rc"] == 0]
        kept = m["expect_after"]
        # --- before
        ps_before = [ln.split() for ln in m.get("ps_before", [])]
        run_before = {p[2]: " ".join(p[3:]) for p in ps_before if len(p) >= 4 and "/" in p[2]}
        stateless_b = [a for a in run_before if not a.startswith("db/")]
        api_b = {key_of(r[0], r[1]) for r in m["pods_before"] if r[4] and r[3] == "ready"}
        check(f"{tag}: right before the fault, m2's docker ps lists at least 3 stateless and 1 stateful instance, all Up, and the controllers list exactly them ready",
              len(stateless_b) >= 3 and STATEFUL in run_before and all(v.startswith("Up") for v in run_before.values()) and set(run_before) == api_b and m["calm_before"],
              docker_ps=run_before, stateless=len(stateless_b), api_ready=sorted(api_b), calm_before=m["calm_before"], policy=m.get("policy"))
        # --- the outage
        down = [s for s in W if s["rc"] != 0 and s["t0"] <= t_ans + 0.5]
        first_after = next((s for s in V if s["t0"] >= t_ans), None)
        stopped_at_answer = None if first_after is None else {a: next((c["state"] for c in first_after["C"] if c["alloc"] == a), None) for a in m["expect"]}
        observe("OUTAGE", run=tag, fault_begin_to_answer_s=round(t_ans - m["t_begin"], 2), cmd_s=round(m["t_cmd_end"] - m["t_cmd"], 2),
                failed_samples=len(down), first_valid_sample_after_answer_s=None if first_after is None else round(first_after["t0"] - t_ans, 2),
                states_in_that_sample=stopped_at_answer, docker_before=m.get("docker_before"), docker_after_0_3s=m.get("docker_after_0.3s"), docker_after=m.get("docker_after"),
                kill_pid=m.get("kill_pid"), is_active=m.get("is_active"), answers_during_hold=m.get("answers"), held_s=m.get("held_s"))
        engine_events = collections.defaultdict(list)
        for e in events:
            if e["alloc"] and m["t_begin"] - 1 <= e["t"] <= t_ans:
                engine_events[e["alloc"]].append((round(e["t"] - t_ans, 2), e["action"], e["exit"]))
        win = [s for s in valid if t_ans <= s["t0"] <= t_ans + bound]
        wg = [round(b["t0"] - a["t0"], 2) for a, b in zip(win, win[1:])]
        observe("ENGINE_STOPPED_THEM", run=tag, events_from_fault_begin_to_answer_s_relative_to_answer=dict(sorted(engine_events.items())))
        observe("WINDOW_CADENCE", run=tag, valid_samples_in_bound=len(win), bound_s=bound, max_gap_between_valid_samples_s=max(wg, default=None),
                first_valid_sample_after_answer_s=None if not win else round(win[0]["t0"] - t_ans, 2))
        # --- ready within the bound
        win_end = t_ans + bound
        ready_t, detail = {}, {}
        for a in kept:
            app, _, slot = a.partition("/main/")
            slot = int(slot)

            def dock_ok(s, a=a):
                return s["rc"] == 0 and any(c["alloc"] == a and c["state"] == "running" for c in s["C"]) and s["H"].get(a) == "200"

            def api_ok(r, app=app, slot=slot):
                return any(p[0] == app and p[1] == slot and p[3] == "ready" and p[4] for p in r["pods"])
            d_from = stable_from([dict(s, t=s["t0"]) for s in samples], dock_ok, t_ans, t_end)
            a_from = stable_from(pods, api_ok, t_ans, t_end)
            ready_t[a] = None if (d_from is None or a_from is None) else round(max(d_from, a_from) - t_ans, 2)
            detail[a] = {"engine_running_and_http_200_from_s": None if d_from is None else round(d_from - t_ans, 2),
                         "controllers_ready_from_s": None if a_from is None else round(a_from - t_ans, 2)}
        worst = max((v for v in ready_t.values() if v is not None), default=None)
        check(f"{tag}: every instance the view still lists is Ready within {bound} s of the engine answering again (interval {interval} + 30 + start and readiness {S})",
              all(v is not None and v <= bound for v in ready_t.values()) and bool(ready_t), bound_s=bound, ready_after_s=ready_t, worst_s=worst, detail=detail,
              calm_after=m["calm_after"])
        # --- one container per instance in this window (also covered by the RUN check; shown here per fault)
        viol = []
        for s in V:
            cnt = counts(s)
            for a in kept:
                if cnt.get(a, 0) != 1:
                    viol.append((round(s["t0"] - m["t_begin"], 1), a, cnt.get(a, 0)))
            viol += [(round(s["t0"] - m["t_begin"], 1), a, "unknown") for a in cnt if a not in KEPT_ALL]
        check(f"{tag}: in each of the {len(V)} valid samples of this fault every listed instance has exactly one container", not viol, valid_samples=len(V), samples_all=len(W), violations=viol[:8])
        # --- starts from the engine's events
        ev_w = [e for e in events if t_ans - 1.0 <= e["t"] <= t_end]
        starts = collections.Counter(e["alloc"] for e in ev_w if e["action"] == "start" and e["alloc"])
        dies = collections.Counter(e["alloc"] for e in ev_w if e["action"] == "die" and e["alloc"])
        creates = collections.Counter(e["alloc"] for e in ev_w if e["action"] in ("create", "destroy") and e["alloc"])
        ev_ids = {a: sorted({e["id"][:12] for e in ev_w if e["alloc"] == a and e["action"] == "start"}) for a in kept}
        never_down = {a: all(any(c["alloc"] == a and c["state"] == "running" for c in s["C"]) for s in V) for a in kept}
        ok_starts = all(starts.get(a, 0) == 1 or (starts.get(a, 0) == 0 and never_down[a]) for a in kept) and (kind != "hold" or starts.get(REMOVED, 0) == 0)
        check(f"{tag}: the engine's events show exactly one start for each listed instance after the engine answered (none for the removed one)", ok_starts,
              starts=dict(starts), die_events=dict(dies), create_or_destroy_events=dict(creates), start_container_ids=ev_ids, never_stopped=never_down,
              events=[(round(e["t"] - t_ans, 2), e["action"], e["alloc"], e["id"][:12], e["exit"]) for e in ev_w if e["alloc"]][:40])
        # --- the stateful volume
        sb, sa = m["snap_before"], m["snap_after"]
        keys = ["mount_source", "dir_inode", "stat payload", "stat payload.sha256", "checksum_file_sha256", "checksum_file_text", "payload_sha256", "payload_verifies"]
        first = markers[0]["snap_before"]
        same = {k: (sb.get(k) == sa.get(k) == first.get(k) and sb.get(k) is not None) for k in keys}
        check(f"{tag}: the stateful volume's checksum file is unchanged after the fault, in the same volume directory, and the payload still verifies", all(same.values()) and sa.get("payload_verifies") == "yes",
              mount_source=sa.get("mount_source"), dir_inode=sa.get("dir_inode"), checksum_file_sha256=sa.get("checksum_file_sha256"), checksum_file_stat_inode_size_mtime=sa.get("stat payload.sha256"),
              checksum_text=sa.get("checksum_file_text"), compared={k: v for k, v in same.items()}, boot_lines_before=sb.get("boot_lines"), boot_lines_after=sa.get("boot_lines"),
              container_before=sb.get("container"), container_after=sa.get("container"))
        # --- the daemon
        pw = {s["pid"] for s in W}
        check(f"{tag}: the daemon's main pid is the same in all {len(W)} samples of this fault and the unit has not restarted", pw == {pid0} and m["nca_after"].get("MainPID") == pid0 and
              m["nca_after"].get("NRestarts") == m["nca_before"].get("NRestarts"), pids=sorted(pw), nca_before=m["nca_before"], nca_after=m["nca_after"])
        if kind == "crash":
            jd = open(os.path.join(OUT, f"journal-{tag}-docker.txt")).read().splitlines()
            pick = [ln for ln in jd if any(x in ln for x in ("Main process exited", "Failed with result", "Scheduled restart", "Started docker.service", "Started Docker", "Stopped Docker", "Starting Docker"))]
            db, da = m.get("docker_before", ""), m.get("docker_after", "")

            def fld(t, k):
                return next((x.split("=", 1)[1] for x in t.split() if x.startswith(k + "=")), None)
            check(f"{tag}: after kill -9 systemd started the engine again by itself (new main pid, restart counter up by one) and it answered", fld(db, "MainPID") != fld(da, "MainPID") and
                  fld(da, "ActiveState") == "active" and int(fld(da, "NRestarts") or -1) == int(fld(db, "NRestarts") or -2) + 1 and "t_answer" in m,
                  before=db, after=da, after_0_3s=m.get("docker_after_0.3s"), answered_after_kill_s=round(t_ans - m["t_cmd"], 2), journal=pick[:10])
        # --- the removed pod
        if kind == "hold":
            wb, wa = m["web_before"], m["web_after_deploy"]
            top = max(r[0] for r in wb)
            check(f"{tag}: web has 5 slots, its highest slot 4 is on m2, and the scale-4 deploy was committed (the listing after it is recorded)",
                  top == 4 and [r for r in wb if r[0] == 4][0][1] == "m2" and "receipt" in m and "error" not in m["receipt"],
                  web_before=wb, receipt=m["receipt"], web_after_deploy=wa)
            during = [s for s in samples if m["t_cmd_end"] <= s["t0"] <= m["start_cmd"] and s["rc"] == 0]
            check(f"{tag}: the engine stayed down for at least {int(HOLD_S)} s with the deploy committed in between (no valid sample in the hold, deploy returned inside it)",
                  m["held_s"] >= HOLD_S and not during and m["t_cmd_end"] <= m["t_deploy_end"] <= m["start_cmd"] and m.get("answers") != "0",
                  held_s=m["held_s"], valid_samples_in_hold=len(during), deploy_start_s_after_stop=round(m["t_deploy"] - m["t_cmd_end"], 1), deploy_end_s_after_stop=round(m["t_deploy_end"] - m["t_cmd_end"], 1))
            after_samples = [s for s in valid if s["t0"] >= m["t_begin"]]
            run_after = [round(s["t0"] - t_ans, 1) for s in after_samples if any(c["alloc"] == REMOVED and c["state"] == "running" for c in s["C"])]
            first_sample = next((s for s in after_samples if s["t0"] >= t_ans), None)
            listed_first = None if first_sample is None else [(c["id"][:12], c["state"]) for c in first_sample["C"] if c["alloc"] == REMOVED]
            gone_t = next((s["t0"] for s in after_samples if s["t0"] >= t_ans and not any(c["alloc"] == REMOVED for c in s["C"])), None)
            ev_rm = [e for e in events if e["alloc"] == REMOVED and e["t"] >= m["t_begin"]]
            stopped_ev = [e for e in aev if e["type"] == "pod.stopped" and (e.get("pod_id") or "").startswith("web:4:") and e["t"] >= t_ans - 2]
            stopped_before = [e for e in aev if e["type"] == "pod.stopped" and (e.get("pod_id") or "").startswith("web:4:") and e["t"] < t_ans - 2]
            last_valid = valid[-1]
            api_last = pods[-1]
            web_slots = sorted(r[0] for r in m["web_end"])
            check(f"{tag}: the removed pod (web slot 4, on m2) is absent and confirmed: gone from the engine's listing, no start event, never running again, pod.stopped committed, absent from the controllers' lists",
                  gone_t is not None and not run_after and not [e for e in ev_rm if e["action"] in ("start", "create")] and bool(stopped_ev) and not stopped_before and
                  not any(c["alloc"] == REMOVED for c in last_valid["C"]) and web_slots == [0, 1, 2, 3] and not any(r[0] == "web" and r[1] == 4 for r in api_last["pods"]),
                  container_listed_first_sample_after_answer=listed_first, gone_after_answer_s=None if gone_t is None else round(gone_t - t_ans, 2), running_samples_after_hold_began=run_after,
                  events_of_the_removed_container=[(round(e["t"] - t_ans, 2), e["action"], e["id"][:12], e["exit"]) for e in ev_rm],
                  pod_stopped_events=[(round(e["t"] - t_ans, 2), e["pod_id"], "m" + (e.get("machine_id") or "?")[-1]) for e in stopped_ev], pod_stopped_before_answer=len(stopped_before),
                  web_slots_at_end=web_slots, web_end=m["web_end"], last_sample_has_removed=any(c["alloc"] == REMOVED for c in last_valid["C"]))
    observe("END_ANALYSIS", fails=fails)
    return 0 if not fails else 1


# ---- main -------------------------------------------------------------------------------------------------------------------

def main():
    t_start = time.time()
    os.makedirs(OUT, exist_ok=True)
    pp = prep()
    bound = pp["machine_reconcile_interval_s"] + 30 + pp["start_ready_s"]
    lib.log("START", {"mode": MODE, "plan": PLAN, "bound_s": bound, "uptime": " ".join(lib.loadavg())})
    ver = live.mx("m2", "nca", "--version").strip()
    sha = live.mx("m2", "sha256sum", "/usr/local/bin/nca").split()[0]
    cfg = lib.read_config(TARGET)
    observe("BINARY", version=ver, sha256_on_m2=sha, daemon_binary_on_host=os.environ.get("NCA_BIN_USED", ""), machine_reconcile_interval=cfg["machine_reconcile_interval"],
            docker=live.mx("m2", "docker", "version", "--format", "{{.Server.Version}}").strip(), unit=live.mx("m2", "systemctl", "show", "docker", "-p", "Restart", "-p", "RestartUSec", "-p", "Requires", "-p", "After").split("\n"),
            live_restore=live.mx("m2", "docker", "info", "--format", "{{.LiveRestoreEnabled}}").strip())
    c = lib.cluster("m1")
    st = c.status()
    check("three machines, three voters", st.machine_count == 3 and len(st.voter_ids) == 3, machines=st.machine_count, voters=st.voter_ids)
    for f in ("sampler.sh", "events.sh", "fault.sh", "snap.sh"):
        subprocess.run(["docker", "cp", os.path.join(HERE, f), f"{live.container(TARGET)}:/root/{f}"], check=True)
    if ready_set(c) != set(KEPT_ALL):
        c.deploy(*apps(5)).wait_ready(timeout="240s")
        time.sleep(10)
    pl = {key_of(a, p.slot): "m" + p.machine_id[-1] for a in ("web", "api", "aux", "db") for p in c.apps.pods(a)}
    observe("PLACEMENT", placement=dict(sorted(pl.items())), on_m2=sorted(k for k, v in pl.items() if v == "m2"))
    check("m2 hosts web slots 1 and 4, api slot 1, aux slot 1 and db slot 1, and web slot 4 is the highest slot of web", sorted(k for k, v in pl.items() if v == "m2") == sorted(KEPT_ALL) and max(int(k.split("/")[-1]) for k in pl if k.startswith("web/")) == 4)
    cursor0 = lib.events_after(c, 0)[-1]["id"]
    w = Watch(cursor0)
    w.write_targets(machine_pods(c))
    markers = []
    try:
        w.start()
        time.sleep(3)
        for i, kind in enumerate(PLAN, 1):
            try:
                one(i, kind, c, w, bound, markers)
            except Exception as e:
                import traceback
                traceback.print_exc()
                check(f"R{i}-{kind}: the fault ran to its end", False, error=f"{type(e).__name__}: {str(e)[:300]}")
                break
        time.sleep(2)
    finally:
        w.end()
    json.dump(markers, open(os.path.join(OUT, "markers.json"), "w"), indent=1, default=str)
    rc = analyse(OUT) if markers else 1
    observe("END", seconds=round(time.time() - t_start, 1), fails=fails, load_end=lib.loadavg())
    return 0 if not fails and rc == 0 else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--analyse"]:
        sys.exit(analyse(sys.argv[2]))
    sys.exit(main())
