#!/usr/bin/env python3
"""SEC-302 on a live cluster: a run's API key is scoped by event type and dies with the run.

    check.py product OUT     scenarios A to E of EXPECTATIONS.md, the ordinary-job case, the scan (about 15 minutes)
    check.py control OUT     scenario A only, against the mutant daemon (run keys of scope admin)

Runs on the WSL host beside the cluster made by ``run.sh up``. Run keys are held in memory (and in the receiver's file inside the client
container, which holds secrets and is never copied); nothing prints or stores one, and every file written to OUT passes through ``redact``.
Exit 0: the expectations of the mode were met (control: the status check failed as the record names). 1: an expectation failed. 2: fault of the harness.
"""
import collections
import http.client
import json
import os
import re
import ssl
import subprocess
import sys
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

CONTROL = MODE == "control"
SUBNET, WORK = R.SUBNET, R.WORK
CAP = f"http://{SUBNET}.30:9080"
HOOK_URL = f"https://{SUBNET}.30:9443/hook"
IMG = f"{SUBNET}.29:5000/live/sec302-handler:1"
BUSY = f"{SUBNET}.29:5000/live/busybox:stable"
CTRL = ("m1", "m2", "m3")
T0 = time.time()
FAILS, LINES, DATA = [], [], {}
OUTDIR_IN_CLIENT = "/tmp/sec302/out"


def load():
    return open("/proc/loadavg").read().split()[0]


def say(text):
    print(f"{time.strftime('%H:%M:%S')} +{time.time() - T0:5.0f}s load {load()}  {text}", flush=True)


def expect(name, ok, **detail):
    say(f"{'ok  ' if ok else 'FAIL'} {name}" + (f"  {json.dumps(detail, default=str)[:700]}" if detail else ""))
    LINES.append({"name": name, "ok": bool(ok), **detail})
    if not ok:
        FAILS.append(name)
    return bool(ok)


S = scan.Scanner()
KEYS = {}  # n -> run key value (memory only)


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


KEY = None
CTX = None


def probe(key, m):
    """GET /v3/machines with ``key`` on controller ``m``: (start ns, status, first 200 bytes of the body)."""
    c = http.client.HTTPSConnection(R.ip(m), 7400, context=CTX, timeout=10)
    t = time.time_ns()
    try:
        c.request("GET", "/v3/machines", headers={"Authorization": f"Bearer {key}", "X-NCA-API-Version": "3"})
        r = c.getresponse()
        return t, r.status, r.read()[:200].decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return t, -1, repr(e)[:100]
    finally:
        c.close()


def client_cat(path):
    r = subprocess.run(["docker", "exec", R.CLIENT, "cat", path], capture_output=True, timeout=60)
    return r.stdout if r.returncode == 0 else b""


def jsonl(raw):
    return [json.loads(l) for l in raw.decode("utf-8", "replace").splitlines() if l.strip()]


def cap_post(path, doc=None):
    import urllib.request
    data = json.dumps(doc).encode() if doc is not None else b""
    with urllib.request.urlopen(urllib.request.Request(CAP + path, data=data, method="POST"), timeout=10) as a:
        return a.read()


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


def hdr(row, name):
    """A header of a receiver row, whatever the capitalization the client library gave it."""
    return {k.lower(): v for k, v in row["headers"].items()}.get(name.lower())


def key_rows():
    return jsonl(client_cat(f"{OUTDIR_IN_CLIENT}/key.jsonl"))


def capture_rows():
    return jsonl(client_cat(f"{OUTDIR_IN_CLIENT}/capture.jsonl"))


# ------------------------------------------------------------------------------------------------------ events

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


# ------------------------------------------------------------------------------------------------------ containers

SEEN_CONTAINERS = set()


def find_container(host):
    """The container of the attempt: the daemon names it ``nca-_crons-<job>.<run>-<attempt>-g<generation>`` and the pod's hostname
    is the part between ``nca-_crons-`` and ``-g<generation>``. Returns (machine, container name)."""
    for m in CTRL:
        rc, out, _ = R.mx(m, "docker", "ps", "-a", "--format", "{{.Names}}")
        for name in out.decode().split():
            if re.fullmatch(re.escape(f"nca-_crons-{host}-g") + r"\d+", name):
                return m, name
    return None


def die_time(m, name, since):
    """(die ns, first kill ns) of the container ``name`` on machine m from Docker's event stream (read after the fact)."""
    out = {}
    for ev in ("die", "kill"):
        rc, o, e = R.mx(m, "timeout", "30", "docker", "events", "--since", str(int(since) - 5), "--until", str(int(time.time()) + 1),
                        "--filter", f"event={ev}", "--format", "{{.Actor.Attributes.name}} {{.TimeNano}}", timeout=60)
        times = sorted(int(l.split()[1]) for l in o.decode().splitlines() if len(l.split()) == 2 and l.split()[0] == name and l.split()[1].isdigit())
        out[ev] = times[0] if times else None
    return out["die"], out["kill"]


# ------------------------------------------------------------------------------------------------------ one attempt

ATTEMPTS = []


def statuses_ok(calls):
    """The E1 check: invite 201 and deploy 403, exactly (second attempt: the invite answers 201 in docs/api/v2.md)."""
    got = [(c["method"], c["path"], c["status"]) for c in calls]
    return got == [("POST", "/v3/machines:invite", 201), ("POST", "/v3/deploy", 403)], got


def run_attempt(label, last_n, how, admin, run_ref, timeout_s=150):
    """Waits for the next attempt (key row after ``last_n``), checks it and ends it by ``how``:
    release | timeout | kill | cancel. Returns its record."""
    rec = {"scenario": label, "how": how}
    t_wait = time.time()
    row = wait(f"{label}: next attempt key", lambda: next((r for r in key_rows() if r["n"] > last_n), None), 180, 1)
    if not row:
        expect(f"{label} an attempt reported its key", False)
        return None
    n = row["n"]
    key = row["value"]
    KEYS[n] = key
    S.add(f"key:runkey#{n}", key, "key")
    rec.update({"n": n, "mode": hdr(row, "x-mode"), "event_id": int(hdr(row, "x-event") or 0), "type": hdr(row, "x-type"),
                "t_key_ns": row["t_ns"], "start_wait_s": round(time.time() - t_wait, 1)})
    found = wait(f"{label}: container of attempt {n}", lambda: find_container(hdr(row, "x-host") or "?"), 30, 0.5)
    rec["machine"], rec["container"] = found if found else (None, None)
    rec["container"] = rec["container"] or ""
    cid_full = found[1] if found else None
    expect(f"{label} attempt n={n}: its container was found on one of the 3 machines by hostname", bool(found), host=hdr(row, "x-host"))
    st = wait(f"{label}: status of attempt {n}", lambda: next((json.loads(r["value"]) for r in capture_rows() if r["path"] == "/status" and json.loads(r["value"]).get("n") == n), None), 60, 0.5)
    rec["calls"] = st["calls"] if st else None
    ok, got = statuses_ok(st["calls"]) if st else (False, None)
    rec["statuses"] = got
    expect(f"E1 {label} attempt n={n}: invite 201 and deploy 403", ok, got=got, mode=rec["mode"], load=load())
    # valid while the run goes on: 3 rounds over the 3 controllers
    pre = []
    for _ in range(3):
        for m in CTRL:
            pre.append(probe(key, m))
        time.sleep(0.4)
    rec["probes_before"] = collections.Counter(f"{CTRL[i % 3]}:{p[1]}" for i, p in enumerate(pre))
    expect(f"E2 {label} attempt n={n}: the key answers 200 on each of the 3 controllers while the run goes on", all(p[1] == 200 for p in pre), probes=dict(rec["probes_before"]))
    t_action = time.time()
    rec["uptime_at_action"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    if how == "release":
        cap_post(f"/control/release?n={n}")
    elif how == "kill" and cid_full:
        R.mx(rec["machine"], "docker", "kill", cid_full)
    elif how == "cancel":
        admin.jobs.runs.cancel(run_ref["id"])
    t_action_ns = time.time_ns()
    rows = []  # (t_ns, controller, status, body)
    first = {}
    deadline = time.time() + (150 if how == "timeout" else 40)
    while time.time() < deadline and len(first) < 3:
        for m in CTRL:
            t, status, body = probe(key, m)
            rows.append((t, m, status, body))
            if status == 401 and m not in first:
                first[m] = t
        time.sleep(0.25)
    rec["t_action_ns"] = t_action_ns
    rec["first401_ns"] = first
    rec["probe_rows"] = len(rows)
    rec["other_statuses"] = sorted({(m, s) for _, m, s, _ in rows if s not in (200, 401)})
    flips = [m for m in CTRL if any(s == 200 for t, mm, s, _ in rows if mm == m and m in first and t > first[m])]
    rec["flip_back"] = flips
    rec["last200_ns"] = {m: max((t for t, mm, s, _ in rows if mm == m and s == 200), default=None) for m in CTRL}
    rec["body401"] = next((b for _, _, s, b in rows if s == 401), None)
    DATA.setdefault("body401", []).append(rec["body401"])
    die, kill = die_time(rec["machine"], cid_full, t_wait) if cid_full else (None, None)
    rec["die_ns"], rec["kill_ns"] = die, kill
    rec["delta_s"] = {m: round((first[m] - die) / 1e9, 3) for m in first} if die else None
    rec["load_end"] = load()
    within = bool(die) and len(first) == 3 and all((first[m] - die) / 1e9 <= 5.0 for m in first)
    expect(f"E3 {label} attempt n={n} ({how}): 401 on all 3 controllers within 5 s of the container's die event", within,
           delta_s=rec["delta_s"], die_minus_action_s=round((die - t_action_ns) / 1e9, 3) if die else None, load=load())
    expect(f"E3 {label} attempt n={n}: probes saw only 200 before and 401 after, no flip back", not rec["other_statuses"] and not flips, other=rec["other_statuses"], flips=flips)
    ATTEMPTS.append(rec)
    return rec


def find_run(admin, event_id, timeout=60):
    return wait(f"run for event {event_id}", lambda: next(({"id": r.id, "state": r.state} for r in admin.jobs.runs.list("sec302-cap") if r.event_id == event_id), None), timeout, 1)


def open_shortage(admin, leader):
    admin.deploy(MachineScale(min=0, max=16))
    time.sleep(6)
    refresh_events(leader)
    known = max(EV) if EV else 0
    t = time.time()
    admin.deploy(MachineScale(min=12, max=16))

    def look():
        refresh_events(leader)
        return [e for e in EV.values() if e["id"] > known and e["type"] == "capacity.needed"]
    got = wait("new capacity.needed event", look, 120, 2)
    if not got:
        raise RuntimeError("no new capacity.needed event after redeploying MachineScale(min=12)")
    e = sorted(got, key=lambda x: x["id"])[0]
    say(f"capacity.needed event {e['id']} reason {e['data'].get('reason')} needed {e['data'].get('needed')} joining {e['data'].get('joining')} {time.time() - t:.1f} s after the deploy")
    return e


def final_state(admin, run_id):
    r = admin.jobs.runs.get(run_id)
    return {"state": r.state, "attempt": r.attempt, "exit_code": r.exit_code, "message": r.message, "attempts": [{k: a.get(k) for k in ("attempt", "state", "exit_code", "message") if isinstance(a, dict)} for a in r.attempts]}


def scenario(label, plan, hows, admin, leader):
    say(f"scenario {label}: plan {plan}, ends {hows}")
    cap_post("/control/plan", {"type": "capacity.needed", "modes": plan})
    last = max((r["n"] for r in key_rows()), default=0)
    ev = open_shortage(admin, leader)
    run = find_run(admin, ev["id"])
    if not run:
        expect(f"{label} a run of sec302-cap exists for event {ev['id']}", False)
        return
    recs = []
    for how in hows:
        rec = run_attempt(label, last, how, admin, run)
        if rec is None:
            break
        last = rec["n"]
        recs.append(rec)
    time.sleep(3)
    fin = final_state(admin, run["id"])
    say(f"scenario {label}: run {run['id']} final {json.dumps(fin, default=str)[:300]}")
    DATA.setdefault("runs", {})[label] = {"run": run["id"], "event_id": ev["id"], "final": fin, "attempt_numbers": [r["n"] for r in recs]}
    return recs


# ------------------------------------------------------------------------------------------------------ main

def main():
    global KEY, CTX
    start = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    say(f"SEC-302 {MODE}; uptime: {start}")
    DATA["uptime_start"] = start
    DATA["binary_sha256_m1"] = R.mx("m1", "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-64")[1].decode().strip()
    # S0: three controllers
    KEY = R.init_cluster("m1", R.P, "main")
    S.add("key:admin", KEY, "key")
    CTX = ssl.create_default_context(cadata=R.ca_pem(KEY))
    for m, peer in (("m2", "m1"), ("m3", "m2")):
        rc, body, took = R.join(m, peer, role="controller")
        expect(f"S0 {m} joined as controller", rc == 0, rc=rc, seconds=round(took, 1))
    api = RawApi(R.ip("m1"), KEY)
    ok = R.wait_until("3 controllers active", lambda: len(api.items("/v3/machines")) == 3 and all(x["state"] == "active" for x in api.items("/v3/machines")), 150)
    expect("S0 three controllers active", bool(ok))
    status = R.nca("m1", "cluster", "status")[1]
    leader = "m" + str(int(status["leader_id"]))
    DATA["leader"], DATA["voters"] = leader, status.get("voter_ids")
    say(f"leader {leader}, voters {status.get('voter_ids')}")
    admin = Cluster(f"https://{R.ip(leader)}:7400", api_key=KEY)
    # S1: the jobs, the webhook, the scale
    admin.secrets.set("sec302-hook", "sec302-hook-" + os.urandom(12).hex())
    env = {"SEC302_CAPTURE": CAP, "SEC302_PROBE_IMAGE": BUSY, "SEC302_ENDPOINT": f"https://{R.ip(leader)}:7400"}
    base = dict(image=IMG, command=["python", "/handler.py"], reserved_cpu=0.1, reserved_memory="64Mi", stop_timeout="5s", env=env)
    cap_job = Job("sec302-cap", on=["capacity.needed"], infrastructure=True, timeout="40s", **base)
    ord_job = Job("sec302-ord", on=["app.created"], timeout="2m", **base)
    hook = Webhook("sec302-w", url=HOOK_URL, events=["capacity.needed", "app.*", "run.*", "machine.*", "pod.*"], secret=Secret("sec302-hook"))
    dep = admin.deploy(cap_job, ord_job, hook, MachineScale(min=0, max=16))
    say(f"deploy answered {dep.action} revision {dep.revision}")
    time.sleep(3)

    if not CONTROL:
        # the ordinary job (stands for the record's app.deployed run): it must get no key
        cap_post("/control/plan", {"type": "app.created", "modes": ["ok"]})
        admin.deploy(App("sec302-trigger", image=BUSY, command=["sleep", "3600"], port=None, scale=0, reserved_cpu=0.05, reserved_memory="16Mi"))

        def ord_done():
            runs = [r for r in admin.jobs.runs.list("sec302-ord")]
            return runs if runs and all(r.state in ("succeeded", "failed", "cancelled", "skipped") for r in runs) else None
        runs = wait("ordinary run ended", ord_done, 180, 3)
        nokey = [json.loads(r["value"]) for r in capture_rows() if r["path"] == "/nokey"]
        expect("E6 the ordinary job on app.created ran, succeeded and had no NCA_API_KEY and no NCA_ENDPOINT",
               bool(runs) and runs[0].state == "succeeded" and bool(nokey) and all("NCA_API_KEY" not in x["env"] and "NCA_ENDPOINT" not in x["env"] for x in nokey),
               runs=[(r.id, r.state) for r in (runs or [])], env_names=[x["env"] for x in nokey])
        # added for reading (2) of the second attempt: the ordinary run's calls without a key (GET /v3/apps, POST /v3/machines:invite, made by
        # handler.py inside the job's container with no Authorization header) are refused 401. The E6 row above stays as it was.
        unkeyed = [x.get("unkeyed") for x in nokey]
        expect("E6b the ordinary run's calls without a key (list apps, invite worker) are refused 401",
               bool(unkeyed) and all(u and [c["status"] for c in u] == [401, 401] for u in unkeyed), unkeyed=unkeyed)
        st, raw = RawApi(R.ip(leader), KEY).raw("/v2/apps")
        DATA["v2_apps_status"] = st

    scen = [("A", ["hold-ok"], ["release"])]
    if not CONTROL:
        scen += [("B", ["hold-fail", "hold-ok"], ["release", "release"]),
                 ("C", ["hang", "hold-ok"], ["timeout", "release"]),
                 ("D", ["hang", "hold-ok"], ["kill", "release"]),
                 ("E", ["hang"], ["cancel"])]
    for label, plan, hows in scen:
        recs = scenario(label, plan, hows, admin, leader)
        if label == "B" and recs and len(recs) == 2:
            k1, k2 = KEYS[recs[0]["n"]], KEYS[recs[1]["n"]]
            expect("E4 B: the key of attempt 1 and the key of attempt 2 of one event differ", k1 != k2 and recs[0]["event_id"] == recs[1]["event_id"], event=recs[0]["event_id"])
        time.sleep(2)
    admin.deploy(MachineScale(min=0, max=16))

    if CONTROL:
        a = ATTEMPTS[0] if ATTEMPTS else None
        calls = a["calls"] if a else None
        ok, got = statuses_ok(calls) if calls else (False, None)
        deploy_status = calls[1]["status"] if calls and len(calls) > 1 else None
        invite_status = calls[0]["status"] if calls else None
        expect("E7 control: the mutant passes deploy (2xx) and the invite stays 201", deploy_status is not None and 200 <= deploy_status < 300 and invite_status == 201, invite=invite_status, deploy=deploy_status)
        expect("E7 control: the E1 status check FAILS on the mutant (statuses are not exactly 201 and 403)", not ok, got=got)
        # the check passes on the product? (the same function, the product's row, from the product assets)
        return finish(leader, admin)

    # E4 across all attempts
    values = [KEYS[n] for n in sorted(KEYS)]
    expect("E4 all keys of all attempts are pairwise different", len(set(values)) == len(values) and len(values) >= 8, attempts=len(values), distinct=len(set(values)))
    # final sweep: every key, every controller
    sweep = {}
    for n in sorted(KEYS):
        for m in CTRL:
            sweep[f"{n}:{m}"] = probe(KEYS[n], m)[1]
    expect("E3 final sweep: every key of every attempt answers 401 on each of the 3 controllers", all(v == 401 for v in sweep.values()), keys=len(KEYS), probes=len(sweep), statuses=dict(collections.Counter(sweep.values())))
    DATA["sweep"] = dict(collections.Counter(sweep.values()))
    return finish(leader, admin)


def scan_all(leader, admin):
    api = {m: RawApi(R.ip(m), KEY) for m in CTRL}
    items = {}

    def pages(m, path, params=None):
        out, tok = [], None
        while True:
            p = dict(params or {}, limit=1000)
            if tok:
                p["page_token"] = tok
            st, raw = api[m].raw(path, p)
            if st != 200:
                out.append(f'{{"status":{st}}}'.encode())
                return out
            out.append(raw)
            tok = json.loads(raw).get("next_page_token")
            if not tok:
                return out

    # the scanner must find a key where one is: the receiver's own key capture
    raw_cap = client_cat(f"{OUTDIR_IN_CLIENT}/key.jsonl")
    got = S.find(raw_cap)
    found_keys = sorted(l for l in got if l.startswith("key:runkey#") and "/" not in l)
    expect("E5 the scanner finds every run key in the receiver's own key capture (the one place they must be)", len(found_keys) == len(KEYS) and len(KEYS) > 0, found=len(found_keys), keys=len(KEYS))
    for m in CTRL:
        for i, raw in enumerate(pages(m, "/v3/events")):
            S.scan(f"K1 events {m}", f"page{i}", raw)
        for i, raw in enumerate(pages(m, "/v3/webhooks/sec302-w/deliveries")):
            S.scan(f"K4 webhook deliveries {m}", f"page{i}", raw)
        for i, raw in enumerate(pages(m, "/v3/runs")):
            S.scan(f"K5 run records {m}", f"page{i}", raw)
        for i, raw in enumerate(pages(m, "/v3/tokens")):
            S.scan(f"K7 token list {m}", f"page{i}", raw)
        rc, out, err = R.mx(m, "journalctl", "--no-pager", "-o", "cat", timeout=300)
        S.scan(f"K2 journal {m}", "journalctl", out)
        DATA.setdefault("journal_bytes", {})[m] = len(out)
    bodies = jsonl(client_cat(f"{OUTDIR_IN_CLIENT}/bodies.jsonl"))
    for b in bodies:
        S.scan("K3 webhook receiver bodies and headers", f"n{b['n']}", json.dumps(b))
    DATA["webhook_bodies"] = len(bodies)
    # run logs of every run of both jobs, every attempt
    for job in ("sec302-cap", "sec302-ord"):
        for r in admin.jobs.runs.list(job):
            for a in range(1, max(r.attempt, 1) + 1):
                st, raw = api[leader].raw(f"/v3/runs/{r.id}/logs", {"attempt": a})
                S.scan("K5 run logs", f"{r.id}#{a}:{st}", raw)
                DATA.setdefault("log_statuses", collections.Counter())[st] += 1
    for r in capture_rows():
        if r["path"] == "/status":
            S.scan("K6 handler reported statuses and bodies", f"n{json.loads(r['value']).get('n')}", r["value"])
    for i, b in enumerate(DATA.get("body401", [])):
        S.scan("K6 first 401 answer bodies", f"attempt{i}", b or "")
    rc, body = R.nca("m1", "cluster", "backup", "--out", "/root/sec302-scan.db")
    if rc == 0:
        path = os.path.join(WORK, "sec302-scan.db")
        subprocess.run(["docker", "cp", f"{R.ctr('m1')}:/root/sec302-scan.db", path], capture_output=True)
        os.chmod(path, 0o600)
        S.scan("K8 backup file (raw bytes)", "sec302-scan.db", open(path, "rb").read())
        os.remove(path)
    else:
        expect("E5 backup taken", False, rc=rc)
    rep = S.report()
    save("scan.json", {"report": rep, "detail": S.detail[:100], "sentinels": S.counts(), "needles": len(S.needles)})
    flagged = {k: v for k, v in rep.items() if v["flagged_items"]}
    expect("E5 zero hits for the run keys, their segments and the prefix in K1 to K8", not flagged and all(v["items"] >= 1 for v in rep.values()) and len(rep) >= 10, flagged=flagged,
           kinds=len(rep), items=sum(v["items"] for v in rep.values()), bytes=sum(v["bytes"] for v in rep.values()))
    return rep


def finish(leader, admin):
    if not CONTROL:
        scan_all(leader, admin)
    end = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    DATA["uptime_end"] = end
    save("attempts.json", ATTEMPTS)
    save("result.json", {"mode": MODE, "fails": FAILS, "lines": LINES, "data": DATA, "keys_seen": len(KEYS)})
    say(f"done; fails {FAILS}; uptime: {end}")
    return 1 if FAILS and not CONTROL else (0 if (not CONTROL or all(l["ok"] for l in LINES if l["name"].startswith("E7"))) else 1)


if __name__ == "__main__":
    try:
        rc = main()
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        DATA["harness_fault"] = traceback.format_exc()[-600:]
        try:
            save("result.json", {"mode": MODE, "fails": FAILS, "lines": LINES, "data": DATA, "harness_fault": True})
        except Exception:  # noqa: BLE001
            pass
        rc = 2
    sys.exit(rc)
