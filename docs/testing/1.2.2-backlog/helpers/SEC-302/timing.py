#!/usr/bin/env python3
"""SEC-302, timing part: how long after a run's container ends does its API key still answer 200 on a controller (TIMING-EXPECTATIONS.md).

    timing.py product OUT     exit0 x10, exit1 x5 (both attempts), timeout x5, kill x5; about 40 minutes plus the load gate
    timing.py dry OUT         one run of each case, no load gate (a test of the harness; its numbers are not reported)

Runs on the WSL host beside the cluster made by ``timing.sh up`` (3 controllers m1 to m3, worker m4). Each key is probed from the host on each of the 3
controllers every 100 ms (``GET /v3/machines``, one request per probe, its own connection) from before the end of the run until 15 s after the ``die`` event
of its container, read from ``docker events`` streams on the controllers. Keys are held in memory (and in the receiver's file inside the client container,
which holds secrets and is never copied); every file written to OUT passes through ``redact``.
Exit 0: every expectation of TIMING-EXPECTATIONS.md was met. 1: an expectation was not met (a result of the product). 2: fault of the harness.
"""
import collections
import concurrent.futures
import gzip
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
sys.path[:0] = [os.path.join(HERE, "..", "shared"), os.path.join(ROOT, "sdk", "python", "src"), HERE]
MODE, OUT = sys.argv[1], sys.argv[2]
os.makedirs(OUT, exist_ok=True)
import restore_lib as R  # noqa: E402
import scan  # noqa: E402
from nabedra_container_apps import App, Cluster, Job, MachineScale, Secret, Webhook  # noqa: E402

DRY = MODE == "dry"
COUNTS = {"exit0": 1, "exit1": 1, "timeout": 1, "kill": 1} if DRY else {"exit0": 10, "exit1": 5, "timeout": 5, "kill": 5}
FLAG_S = 0.5 if DRY else 5.0  # a key with a first 401 later than this after die gets a timeline
GATE_BELOW, GATE_EVERY, GATE_MAX = 8.0, 30, (0 if DRY else 1800)
PROBE_EVERY = 0.1
AFTER_DIE_S = 15.0
PRE_ROLL_S = 3.0
SUBNET, WORK = R.SUBNET, R.WORK
CAP = f"http://{SUBNET}.30:9080"
HOOK_URL = f"https://{SUBNET}.30:9443/hook"
IMG = f"{SUBNET}.29:5000/live/sec302-handler:1"
BUSY = f"{SUBNET}.29:5000/live/busybox:stable"
CTRL = ("m1", "m2", "m3")
MACHINES = ("m1", "m2", "m3", "m4")
OUTDIR_IN_CLIENT = "/tmp/sec302/out"
T0 = time.time()
FAILS, LINES, DATA = [], [], {}
S = scan.Scanner()
KEYS = {}  # n -> run key (memory only)
KEY = None
CTX = None


def load():
    return open("/proc/loadavg").read().split()[0]


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def say(text):
    print(f"{time.strftime('%H:%M:%S')} +{time.time() - T0:5.0f}s load {load()}  {text}", flush=True)


def expect(name, ok, **detail):
    say(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  {json.dumps(detail, default=str)[:600]}" if detail else ""))
    LINES.append({"name": name, "ok": bool(ok), **detail})
    if not ok:
        FAILS.append(name)
    return bool(ok)


def redact(obj):
    if isinstance(obj, str):
        hits = S.find(obj.encode())
        return f"<REDACTED {','.join(sorted(hits))}>" if hits else obj
    if isinstance(obj, dict):
        return {redact(k) if isinstance(k, str) else k: redact(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [redact(v) for v in obj]
    return obj


def save(name, obj):
    with open(os.path.join(OUT, name), "w", encoding="utf-8") as f:
        json.dump(redact(obj), f, indent=1, default=str, sort_keys=True)


def save_text_gz(name, text):
    hits = S.find(text.encode())
    if hits:  # a line with a key: drop those lines
        text = "\n".join(l if not S.find(l.encode()) else "<REDACTED LINE>" for l in text.split("\n"))
    with gzip.open(os.path.join(OUT, name), "wt", encoding="utf-8") as f:
        f.write(text)


class RawApi(R.Api):
    def raw(self, path, params=None, method="GET", timeout=60):
        if params:
            path += "?" + "&".join(f"{k}={v}" for k, v in params.items())
        c = http.client.HTTPSConnection(self.host, 7400, context=self.ctx, timeout=timeout)
        try:
            c.request(method, path, headers={"Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3"})
            r = c.getresponse()
            return r.status, r.read()
        finally:
            c.close()


def client_cat(path):
    r = subprocess.run(["docker", "exec", R.CLIENT, "cat", path], capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 else b""


def jsonl(raw):
    return [json.loads(l) for l in raw.decode("utf-8", "replace").splitlines() if l.strip()]


def key_rows():
    return jsonl(client_cat(f"{OUTDIR_IN_CLIENT}/key.jsonl"))


def capture_rows():
    return jsonl(client_cat(f"{OUTDIR_IN_CLIENT}/capture.jsonl"))


def cap_post(path, doc=None):
    import urllib.request
    data = json.dumps(doc).encode() if doc is not None else b""
    with urllib.request.urlopen(urllib.request.Request(CAP + path, data=data, method="POST"), timeout=10) as a:
        return a.read()


def hdr(row, name):
    return {k.lower(): v for k, v in row["headers"].items()}.get(name.lower())


def wait(what, fn, timeout, every=1.0):
    end = time.time() + timeout
    while time.time() < end:
        try:
            v = fn()
            if v:
                return v
        except Exception as e:  # noqa: BLE001
            DATA.setdefault("wait_errors", []).append(f"{what}: {repr(e)[:120]}")
        time.sleep(every)
    return None


# ------------------------------------------------------------------------------------------------------ load

LOAD_SAMPLES = []  # (ns, load1)


def load_sampler():
    while True:
        try:
            LOAD_SAMPLES.append((time.time_ns(), float(load())))
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)


def load_at(ns):
    if not LOAD_SAMPLES:
        return None
    return min(LOAD_SAMPLES, key=lambda s: abs(s[0] - ns))[1]


def gate(what):
    """Wait for the 1-minute load average to be below 8 (every 30 s, up to 30 minutes); then go ahead and say so."""
    t0 = time.time()
    while True:
        l = float(load())
        if l < GATE_BELOW:
            return {"what": what, "passed": True, "waited_s": round(time.time() - t0), "load": l}
        if time.time() - t0 >= GATE_MAX:
            say(f"load gate for {what} not passed after {GATE_MAX} s (load {l}); going ahead")
            return {"what": what, "passed": False, "waited_s": round(time.time() - t0), "load": l}
        time.sleep(GATE_EVERY)


# ------------------------------------------------------------------------------------------------------ docker events of the controllers

FMT = "{{.Status}}|{{.Actor.Attributes.name}}|{{.Actor.Attributes.signal}}|{{.Actor.Attributes.exitCode}}|{{.TimeNano}}"


class Events:
    def __init__(self):
        self.rows = []
        self.procs = {}
        for m in CTRL:
            self.start(m)

    def start(self, m):
        p = subprocess.Popen(["docker", "exec", R.ctr(m), "docker", "events", "--filter", "type=container", "--format", FMT],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.procs[m] = p
        threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            parts = line.rstrip("\n").split("|")
            if len(parts) != 5 or not parts[4].isdigit():
                continue
            self.rows.append({"m": m, "status": parts[0], "name": parts[1], "signal": parts[2], "exit": parts[3], "ns": int(parts[4]), "recv_ns": time.time_ns()})

    def alive(self):
        dead = [m for m, p in self.procs.items() if p.poll() is not None]
        return not dead, dead

    def of(self, name, status=None):
        return sorted((r for r in list(self.rows) if r["name"] == name and (status is None or r["status"] == status)), key=lambda r: r["ns"])

    def stop(self):
        for p in self.procs.values():
            p.terminate()


# ------------------------------------------------------------------------------------------------------ the probes

POOL = concurrent.futures.ThreadPoolExecutor(max_workers=64)


def probe_once(key, ci):
    """GET /v3/machines with ``key`` on controller ``ci``. (ci, send ns, answer ns, status; -1 on a transport error)."""
    c = http.client.HTTPSConnection(R.ip(CTRL[ci]), 7400, context=CTX, timeout=10)
    t = time.time_ns()
    try:
        c.connect()
        t = time.time_ns()  # the send time: after the connection is made, before the request is written
        c.request("GET", "/v3/machines", headers={"Authorization": f"Bearer {key}", "X-NCA-API-Version": "3"})
        r = c.getresponse()
        r.read()
        return ci, t, time.time_ns(), r.status
    except Exception:  # noqa: BLE001
        return ci, t, time.time_ns(), -1
    finally:
        c.close()


class Prober(threading.Thread):
    """One probe per controller every 100 ms on a fixed schedule; a slow request does not delay the next."""

    def __init__(self, key):
        super().__init__(daemon=True)
        self.key = key
        self.rows = []
        self.stop_flag = threading.Event()
        self.inflight = 0
        self.lock = threading.Lock()
        self.late_ticks = 0
        self.t_start_ns = None

    def _one(self, ci):
        try:
            self.rows.append(probe_once(self.key, ci))
        finally:
            with self.lock:
                self.inflight -= 1

    def run(self):
        self.t_start_ns = time.time_ns()
        nxt = time.monotonic()
        while not self.stop_flag.is_set():
            for ci in range(3):
                with self.lock:
                    self.inflight += 1
                POOL.submit(self._one, ci)
            nxt += PROBE_EVERY
            d = nxt - time.monotonic()
            if d > 0:
                time.sleep(d)
            elif d < -1.0:
                self.late_ticks += 1
                nxt = time.monotonic()

    def finish(self):
        self.stop_flag.set()
        self.join(5)
        end = time.time() + 20
        while self.inflight > 0 and time.time() < end:
            time.sleep(0.05)


def analyze(rows, die_ns, window_from_ns):
    """Per controller: first 401, last 200, flips, other statuses, largest spacing of send times from 3 s before die to the first 401."""
    out = {}
    for ci, m in enumerate(CTRL):
        r = sorted((x for x in rows if x[0] == ci), key=lambda x: x[1])
        s200 = [x for x in r if x[3] == 200]
        s401 = [x for x in r if x[3] == 401]
        f401 = min((x[1] for x in s401), default=None)
        l200 = max((x[1] for x in s200), default=None)
        flips = [x for x in r if f401 is not None and x[1] > f401 and x[3] == 200]
        errs = [x for x in r if x[3] == -1]
        others = collections.Counter(x[3] for x in r if x[3] not in (200, 401, -1))
        # from 3 s before the earlier of die and the first 401 to 0.2 s after the later of them (a timeout kill refuses the key before the container dies)
        lo = min(die_ns, f401 if f401 is not None else die_ns) - 3_000_000_000
        hi = max(die_ns, f401 if f401 is not None else die_ns + 15_000_000_000) + 200_000_000
        win = [x[1] for x in r if lo <= x[1] <= hi]
        gap = max((b - a for a, b in zip(win, win[1:])), default=None)
        before = [x for x in s200 if x[1] < die_ns]
        out[m] = {
            "probes": len(r), "n200": len(s200), "n401": len(s401), "errors": len(errs), "other_statuses": dict(others),
            "first401_ns": f401, "last200_ns": l200,
            "d401_s": None if f401 is None else round((f401 - die_ns) / 1e9, 3),
            "d200_s": None if l200 is None else round((l200 - die_ns) / 1e9, 3),
            "first401_answer_minus_die_s": None if f401 is None else round((min(x[2] for x in s401 if x[1] == f401) - die_ns) / 1e9, 3),
            "flips_200_after_401": len(flips),
            "n200_before_die": len(before),
            "last_probe_status": r[-1][3] if r else None,
            "max_spacing_s": None if gap is None else round(gap / 1e9, 3),
            "load_at_first401": load_at(f401) if f401 else None,
            "load_at_last200": load_at(l200) if l200 else None,
        }
    return out


# ------------------------------------------------------------------------------------------------------ cluster and runs

EV = {}


def refresh_events(m):
    a = RawApi(R.ip(m), KEY)
    cursor = max(EV) if EV else 0
    tok = None
    while True:
        p = {"limit": 1000, "types": "capacity.needed"}
        if tok:
            p["page_token"] = tok
        elif cursor:
            p["cursor"] = cursor
        st, raw = a.raw("/v3/events", p)
        if st != 200:
            raise RuntimeError(f"GET /v3/events -> {st}")
        body = json.loads(raw)
        for e in body["items"]:
            EV[e["id"]] = e
        tok = body.get("next_page_token")
        if not tok:
            return


def find_container(host):
    """The container of the attempt: ``nca-_crons-<host>-g<generation>``. Returns (machine, container name)."""
    for m in CTRL:
        rc, out, _ = R.mx(m, "docker", "ps", "-a", "--format", "{{.Names}}")
        for name in out.decode().split():
            if re.fullmatch(re.escape(f"nca-_crons-{host}-g") + r"\d+", name):
                return m, name
    return None


def find_run(admin, event_id, timeout=60):
    return wait(f"run for event {event_id}", lambda: next(({"id": r.id, "state": r.state} for r in admin.jobs.runs.list("sec302-cap") if r.event_id == event_id), None), timeout, 1)


def open_shortage(admin, leader):
    admin.deploy(MachineScale(min=0, max=16))
    time.sleep(6)
    refresh_events(leader)
    known = max(EV) if EV else 0
    admin.deploy(MachineScale(min=12, max=16))

    def look():
        refresh_events(leader)
        return [e for e in EV.values() if e["id"] > known and e["type"] == "capacity.needed"]
    got = wait("new capacity.needed event", look, 120, 2)
    if not got:
        raise RuntimeError("no new capacity.needed event after redeploying MachineScale(min=12)")
    return sorted(got, key=lambda x: x["id"])[0]


def run_record(admin, run_id):
    r = admin.jobs.runs.get(run_id)
    return {"state": r.state, "attempt": r.attempt, "exit_code": r.exit_code, "message": r.message, "started_at": r.started_at, "finished_at": r.finished_at,
            "attempts": [{k: a.get(k) for k in a} for a in r.attempts if isinstance(a, dict)]}


ALL_ROWS = []  # (case, run, attempt, ci, send_rel_die, recv_rel_die, status) for probes.csv.gz
ATTEMPTS = []
RUNS = []


def attempt(case, idx, k, how, ev, last_n, events):
    """Waits for the attempt's key, probes it, ends it by ``how`` (release | timeout | kill) and measures. Returns its record or None."""
    rec = {"case": case, "run": idx, "attempt": k, "how": how, "event_id": ev["id"]}
    row = wait(f"{case}#{idx} attempt {k}: key", lambda: next((r for r in key_rows() if r["n"] > last_n and int(hdr(r, "x-event") or 0) == ev["id"]), None), 180, 0.5)
    if not row:
        expect(f"{case}#{idx} attempt {k}: the attempt reported its key", False)
        return None
    n, key = row["n"], row["value"]
    KEYS[n] = key
    S.add(f"key:runkey#{n}", key, "key")
    rec.update({"n": n, "mode": hdr(row, "x-mode"), "host": hdr(row, "x-host")})
    prober = Prober(key)
    prober.start()
    found = wait(f"{case}#{idx} attempt {k}: container", lambda: find_container(rec["host"] or "?"), 30, 0.3)
    if not found:
        prober.finish()
        expect(f"{case}#{idx} attempt {k}: its container was found on one of the 3 controllers", False)
        return None
    rec["machine"], rec["container"] = found
    st = wait(f"{case}#{idx} attempt {k}: statuses", lambda: next((json.loads(r["value"]) for r in capture_rows() if r["path"] == "/status" and json.loads(r["value"]).get("n") == n), None), 60, 0.3)
    rec["call_statuses"] = [(c["method"], c["path"], c["status"]) for c in st["calls"]] if st else None
    while time.time_ns() - prober.t_start_ns < PRE_ROLL_S * 1e9:
        time.sleep(0.1)
    rec["uptime_at_action"] = uptime()
    rec["load_at_action"] = float(load())
    t_action = time.time_ns()
    if how == "release":
        cap_post(f"/control/release?n={n}")
    elif how == "kill":
        rc, out, err = R.mx(rec["machine"], "docker", "kill", rec["container"])
        rec["docker_kill_rc"] = rc
    t_action_done = time.time_ns()
    limit = 160 if how == "timeout" else 60
    die = wait(f"{case}#{idx} attempt {k}: die event", lambda: next(iter(events.of(rec["container"], "die")), None), limit, 0.1)
    if not die:
        prober.finish()
        expect(f"{case}#{idx} attempt {k}: a die event of the container was read", False, how=how)
        return None
    die_ns = die["ns"]
    while time.time_ns() < die_ns + AFTER_DIE_S * 1e9 + 300_000_000:
        time.sleep(0.1)
    prober.finish()
    kills = events.of(rec["container"], "kill")
    rec.update({"die_ns": die_ns, "die_exit_code": die["exit"], "t_action_ns": t_action, "action_returned_after_s": round((t_action_done - t_action) / 1e9, 3),
                "die_minus_action_s": round((die_ns - t_action) / 1e9, 3),
                "kill_events": [{"signal": x["signal"], "minus_die_s": round((x["ns"] - die_ns) / 1e9, 3)} for x in kills],
                "probe_rows": len(prober.rows), "late_ticks": prober.late_ticks, "probe_start_minus_die_s": round((prober.t_start_ns - die_ns) / 1e9, 3)})
    rec["controllers"] = analyze(prober.rows, die_ns, prober.t_start_ns)
    rec["max_d401_s"] = max((c["d401_s"] for c in rec["controllers"].values() if c["d401_s"] is not None), default=None)
    for r in prober.rows:
        ALL_ROWS.append((case, idx, k, r[0], round((r[1] - die_ns) / 1e9, 4), round((r[2] - die_ns) / 1e9, 4), r[3]))
    # expectations
    c = rec["controllers"]
    t1 = all(v["d401_s"] is not None and v["d401_s"] <= 5.0 for v in c.values())
    expect(f"T1 {case}#{idx} attempt {k} ({how}): first 401 within 5.0 s of die on all 3 controllers", t1,
           d401_s={m: v["d401_s"] for m, v in c.items()}, d200_s={m: v["d200_s"] for m, v in c.items()}, machine=rec["machine"], load=rec["load_at_action"])
    t2 = all(v["flips_200_after_401"] == 0 and not v["other_statuses"] for v in c.values())
    expect(f"T2 {case}#{idx} attempt {k}: no 200 after a 401, no status other than 200 and 401", t2,
           flips={m: v["flips_200_after_401"] for m, v in c.items()}, other={m: v["other_statuses"] for m, v in c.items()}, errors={m: v["errors"] for m, v in c.items()})
    t3 = all(v["n200_before_die"] >= 1 and v["last_probe_status"] == 401 for v in c.values())
    expect(f"T3 {case}#{idx} attempt {k}: 200 before the end on all 3 controllers and 401 on the last probe of each", t3,
           n200_before_die={m: v["n200_before_die"] for m, v in c.items()}, last={m: v["last_probe_status"] for m, v in c.items()})
    t5 = all(v["max_spacing_s"] is not None and v["max_spacing_s"] <= 0.25 for v in c.values())
    expect(f"T5 {case}#{idx} attempt {k}: probes spaced 0.25 s or less around the change", t5, max_spacing_s={m: v["max_spacing_s"] for m, v in c.items()}, late_ticks=prober.late_ticks)
    ATTEMPTS.append(rec)
    return rec


def timeline(rec, ev, events, admin, leader):
    """The journals of the four machines, docker events and the events API around the end of the attempt (for a first 401 later than FLAG_S)."""
    die_ns = rec["die_ns"]
    w0, w1 = die_ns - 12 * 10**9, die_ns + int((max(rec["max_d401_s"] or 0, 0) + 3) * 1e9)
    tag = f"{rec['case']}-{rec['run']}-a{rec['attempt']}"
    tl = {"tag": tag, "die_ns": die_ns, "window_s": [round((w0 - die_ns) / 1e9, 1), round((w1 - die_ns) / 1e9, 1)], "controllers": rec["controllers"]}
    tl["docker_events"] = [{"m": r["m"], "status": r["status"], "name": r["name"], "signal": r["signal"], "exit": r["exit"], "t_rel_die_s": round((r["ns"] - die_ns) / 1e9, 3)}
                           for r in list(events.rows) if w0 <= r["ns"] <= w1 and r["name"].startswith("nca-_crons-")]
    items = []
    a = RawApi(R.ip(leader), KEY)
    tok = None
    while True:
        p = {"limit": 1000, "cursor": max(ev["id"] - 1, 0)}
        if tok:
            p = {"limit": 1000, "page_token": tok}
        st, raw = a.raw("/v3/events", p)
        if st != 200:
            break
        body = json.loads(raw)
        items += body["items"]
        tok = body.get("next_page_token")
        if not tok:
            break
    out = []
    for e in items:
        t = e["timestamp"] / 1000  # epoch milliseconds
        if w0 / 1e9 - 1 <= t <= w1 / 1e9 + 1:
            out.append({"id": e["id"], "type": e["type"], "t_rel_die_s": round(t - die_ns / 1e9, 3), "run_id": e.get("run_id"), "machine_id": e.get("machine_id"),
                        "data": json.dumps(e.get("data"))[:240]})
    tl["events_api"] = out
    save(f"timeline-{tag}.json", tl)
    for m in MACHINES:
        rc, o, e = R.mx(m, "journalctl", "--no-pager", "--utc", "-o", "short-precise", "--since", f"@{w0 // 10**9}", "--until", f"@{w1 // 10**9 + 1}", timeout=120)
        text = f"# journal of {m}, window {tl['window_s']} s around die (die at epoch ns {die_ns})\n" + o.decode("utf-8", "replace")
        save_text_gz(f"timeline-{tag}-journal-{m}.txt.gz", text)
    say(f"timeline of {tag} saved ({len(out)} events, {len(tl['docker_events'])} docker events)")


def one_run(case, idx, plan, hows, admin, leader, events):
    g = gate(f"{case}#{idx}")
    rec = {"case": case, "run": idx, "plan": plan, "gate": g, "uptime_start": uptime(), "load_start": float(load())}
    say(f"{case}#{idx}: plan {plan}, measured ends {hows}; gate {g}")
    ok, dead = events.alive()
    if not ok:
        for m in dead:
            events.start(m)
        DATA.setdefault("events_stream_restarts", []).append({"case": case, "run": idx, "machines": dead})
    cap_post("/control/plan", {"type": "capacity.needed", "modes": plan})
    last = max((r["n"] for r in key_rows()), default=0)
    ev = open_shortage(admin, leader)
    run = find_run(admin, ev["id"])
    if not run:
        expect(f"{case}#{idx}: a run of sec302-cap exists for event {ev['id']}", False)
        return
    rec.update({"event_id": ev["id"], "run_id": run["id"], "attempts": []})
    for k, how in enumerate(hows, 1):
        a = attempt(case, idx, k, how, ev, last, events)
        if a is None:
            break
        last = a["n"]
        rec["attempts"].append({"n": a["n"], "machine": a["machine"], "max_d401_s": a["max_d401_s"]})
        if a["max_d401_s"] is None or a["max_d401_s"] > FLAG_S:
            try:
                timeline(a, ev, events, admin, leader)
            except Exception as e:  # noqa: BLE001
                DATA.setdefault("timeline_errors", []).append(f"{case}#{idx}: {repr(e)[:200]}")
    # the run ends (the retry of a timeout or a kill exits 0 at once)
    wait(f"{case}#{idx}: the run ended", lambda: run_record(admin, run["id"])["state"] in ("succeeded", "failed", "cancelled", "skipped"), 90, 1)
    rec["final"] = run_record(admin, run["id"])
    # the run record's own time of each attempt's end (epoch ms, the leader's clock at the commit) beside the container's die event
    for a in ATTEMPTS:
        if a["case"] == case and a["run"] == idx:
            done = next((x for x in rec["final"]["attempts"] if x.get("attempt") == a["attempt"]), None)
            a["record_finished_at_ms"] = done.get("finished_at") if done else None
            a["record_state"] = done.get("state") if done else None
            a["record_exit_code"] = done.get("exit_code") if done else None
            a["commit_minus_die_s"] = round(done["finished_at"] / 1000 - a["die_ns"] / 1e9, 3) if done and done.get("finished_at") else None
    rec["uptime_end"] = uptime()
    rec["load_end"] = float(load())
    RUNS.append(rec)
    say(f"{case}#{idx}: run {run['id']} final {rec['final']['state']} attempt {rec['final']['attempt']}; uptime end: {rec['uptime_end']}")


def voters():
    rc, st = R.nca("m1", "cluster", "status")
    return (st.get("voter_ids") if isinstance(st, dict) else None), (st if isinstance(st, dict) else {})


def main():
    global KEY, CTX
    start = uptime()
    say(f"SEC-302 timing {MODE}; uptime: {start}; counts {COUNTS}")
    DATA["uptime_start"] = start
    DATA["binary_sha256"] = {m: R.mx(m, "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-64")[1].decode().strip() for m in MACHINES}
    threading.Thread(target=load_sampler, daemon=True).start()
    KEY = R.init_cluster("m1", R.P, "main")
    S.add("key:admin", KEY, "key")
    CTX = ssl.create_default_context(cadata=R.ca_pem(KEY))
    for m, peer, role in (("m2", "m1", "controller"), ("m3", "m2", "controller"), ("m4", "m1", "worker")):
        rc, body, took = R.join(m, peer, role=role)
        expect(f"S0 {m} joined as {role}", rc == 0, rc=rc, seconds=round(took, 1))
    api = RawApi(R.ip("m1"), KEY)
    ok = R.wait_until("4 machines active", lambda: len(api.items("/v3/machines")) == 4 and all(x["state"] == "active" for x in api.items("/v3/machines")), 150)
    expect("S0 four machines active", bool(ok))
    v = R.wait_until("3 voters", lambda: (lambda ids: ids if ids and len(ids) == 3 else None)(voters()[0]), 300, 3)
    v0, status = voters()
    DATA["voter_ids_before"] = v0
    DATA["cluster_status_before"] = {k: status.get(k) for k in ("leader_id", "voter_ids", "term", "members") if k in status}
    expect("T4 voter_ids has 3 members before the first case", bool(v) and len(v0 or []) == 3, voter_ids=v0)
    leader = "m" + str(int(status["leader_id"]))
    DATA["leader"] = leader
    say(f"leader {leader}, voters {v0}")
    roles = {m["id"]: (m.get("role"), m.get("state")) for m in api.items("/v3/machines")}
    DATA["machines"] = roles
    admin = Cluster(f"https://{R.ip(leader)}:7400", api_key=KEY)
    admin.secrets.set("sec302-hook", "sec302-hook-" + os.urandom(12).hex())
    env = {"SEC302_CAPTURE": CAP, "SEC302_PROBE_IMAGE": BUSY}
    base = dict(image=IMG, command=["python", "/handler.py"], reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="5s", env=env)
    cap_job = Job("sec302-cap", on=["capacity.needed"], infrastructure=True, timeout="40s", **base)
    ord_job = Job("sec302-ord", on=["app.created"], timeout="2m", **base)
    hook = Webhook("sec302-w", url=HOOK_URL, events=["capacity.needed", "app.*", "run.*", "machine.*", "pod.*"], secret=Secret("sec302-hook"))
    dep = admin.deploy(cap_job, ord_job, hook, MachineScale(min=0, max=16))
    say(f"deploy answered {dep.action} revision {dep.revision}")
    time.sleep(3)
    events = Events()
    time.sleep(1)
    plans = {"exit0": (["hold-ok"], ["release"]), "exit1": (["hold-fail", "hold-ok"], ["release", "release"]),
             "timeout": (["hang", "ok"], ["timeout"]), "kill": (["hang", "ok"], ["kill"])}
    for case in ("exit0", "exit1", "timeout", "kill"):
        g = gate(f"case {case}")
        DATA.setdefault("case_start", {})[case] = {"uptime": uptime(), "gate": g}
        for idx in range(1, COUNTS[case] + 1):
            plan, hows = plans[case]
            one_run(case, idx, plan, hows, admin, leader, events)
        DATA.setdefault("case_end", {})[case] = {"uptime": uptime()}
    admin.deploy(MachineScale(min=0, max=16))
    # end: voters, a last sweep of every key on every controller
    v1, status1 = voters()
    DATA["voter_ids_end"] = v1
    expect("T4 voter_ids has 3 members at the end", bool(v1) and len(v1) == 3, voter_ids=v1)
    sweep = {f"{n}:{m}": probe_once(KEYS[n], ci)[3] for n in sorted(KEYS) for ci, m in enumerate(CTRL)}
    DATA["final_sweep"] = dict(collections.Counter(sweep.values()))
    expect("T3 final sweep: every key answers 401 on each of the 3 controllers", all(s == 401 for s in sweep.values()), keys=len(KEYS), statuses=DATA["final_sweep"])
    return finish(events)


def write_outputs():
    """The summary per case and controller, then every table; also called after a fault of the harness so that what was measured is kept."""
    summary = {}
    for case in COUNTS:
        for m in CTRL:
            rows = [(a, a["controllers"][m]) for a in ATTEMPTS if a["case"] == case]
            if not rows:
                continue
            a401 = max((x for x in rows if x[1]["d401_s"] is not None), key=lambda x: x[1]["d401_s"], default=None)
            a200 = max((x for x in rows if x[1]["d200_s"] is not None), key=lambda x: x[1]["d200_s"], default=None)
            summary[f"{case}/{m}"] = {
                "keys": len(rows),
                "max_d401_s": a401[1]["d401_s"] if a401 else None, "max_d401_run": f"{a401[0]['run']}a{a401[0]['attempt']}" if a401 else None,
                "load_at_that_first401": a401[1]["load_at_first401"] if a401 else None, "load_at_that_action": a401[0]["load_at_action"] if a401 else None,
                "max_d200_s": a200[1]["d200_s"] if a200 else None, "max_d200_run": f"{a200[0]['run']}a{a200[0]['attempt']}" if a200 else None,
                "load_at_that_last200": a200[1]["load_at_last200"] if a200 else None,
                "n_above_5s": sum(1 for x in rows if x[1]["d401_s"] is not None and x[1]["d401_s"] > 5.0),
                "d401_all_s": sorted(x[1]["d401_s"] for x in rows if x[1]["d401_s"] is not None),
            }
    save("summary.json", summary)
    save("attempts.json", ATTEMPTS)
    save("runs.json", RUNS)
    with gzip.open(os.path.join(OUT, "probes.csv.gz"), "wt") as f:
        f.write("case,run,attempt,controller,send_rel_die_s,answer_rel_die_s,status\n")
        for r in ALL_ROWS:
            f.write(f"{r[0]},{r[1]},{r[2]},m{r[3] + 1},{r[4]},{r[5]},{r[6]}\n")
    with open(os.path.join(OUT, "load.csv"), "w") as f:
        f.write("epoch_ns,load1\n")
        for ns, l in LOAD_SAMPLES:
            f.write(f"{ns},{l}\n")


def finish(events):
    events.stop()
    DATA["uptime_end"] = uptime()
    expected = sum(COUNTS.values()) + COUNTS["exit1"]
    expect("every planned key was measured", len(ATTEMPTS) == expected, measured=len(ATTEMPTS), planned=expected)
    write_outputs()
    save("result.json", {"mode": MODE, "fails": FAILS, "lines": LINES, "data": DATA, "keys_seen": len(KEYS)})
    say(f"done; fails {FAILS}; uptime: {DATA['uptime_end']}")
    return 1 if FAILS else 0


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        DATA["harness_fault"] = traceback.format_exc()[-800:]
        try:
            write_outputs()
            save("result.json", {"mode": MODE, "fails": FAILS, "lines": LINES, "data": DATA, "harness_fault": True})
        except Exception:  # noqa: BLE001
            pass
        rc = 2
    sys.exit(rc)
