#!/usr/bin/env python3
"""EDGE-006 live check: leaving the machine that serves the request. Expectations are in EXPECTATIONS.txt (fixed
before the first run; E1..E11, R1, R2). Usage: run.py OUT_DIR product|control

Needs the cluster of up.sh (five controllers m1..m5, three voters, two standbys), LIVE_PREFIX / LIVE_SUBNET_PREFIX /
LIVE_WORK in the environment, PYTHONPATH with the SDK of this clone. Standard library plus the SDK (for the App
declaration). Nothing here prints or stores the API key (it is read by helpers/shared/live.py and used only as a
bearer header).

Flow: deploy three apps (18 pods); start the samplers (cluster status every 100 ms, machines every 300 ms, pods
every 500 ms, all from controllers that stay), two read loops (every 250 ms), the cluster event stream, then
leave 1 (the leader voter) and leave 2 (the standby that remains), each as `docker exec <machine> nca machine leave`;
then, with the samplers stopped, the refusal cases R1 and R2 on the three remaining voters.
"""
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402

from nabedra_container_apps import App  # noqa: E402
from nabedra_container_apps._transport import API_VERSION  # noqa: E402

OUT = Path(sys.argv[1])
MODE = sys.argv[2] if len(sys.argv) > 2 else "product"
OUT.mkdir(parents=True, exist_ok=True)
T0 = time.time()
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
APPS = ["e6a", "e6b", "e6c"]
SCALE = 6
DESIRED = SCALE * len(APPS)
RESULTS = {"mode": MODE, "checks": [], "timeline": [], "notes": {}}
LOGF = open(OUT / "run.log", "w")


def mid(n):
    return f"{int(n[1:]):016d}"


NAME = {mid(f"m{i}"): f"m{i}" for i in range(1, 8)}


def say(text):
    line = f"[{time.time() - T0:7.1f}s] {text}"
    print(line, flush=True)
    LOGF.write(line + "\n")
    LOGF.flush()


def check(name, ok, **data):
    RESULTS["checks"].append({"check": name, "ok": bool(ok), **data})
    say("CHECK " + json.dumps(RESULTS["checks"][-1], sort_keys=True, default=str)[:1200])


def note(name, **data):
    RESULTS["timeline"].append({"t": round(time.time() - T0, 3), "wall": round(time.time(), 3), "event": name, **data})
    say(f"{name} {json.dumps(data, default=str)[:400]}")


def load():
    return open("/proc/loadavg").read().split()[0]


def dx(machine, *cmd, timeout=60, check_rc=False, inp=None):
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), *cmd], capture_output=True, text=True,
                       timeout=timeout, input=inp)
    if check_rc and r.returncode:
        raise RuntimeError(f"{machine}: {' '.join(cmd)} exited {r.returncode}: {r.stderr.strip()[:300]}")
    return r


def jparse(text):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


class Api:
    """Admin API of one machine over TLS (cluster CA only as trust anchor), one kept-alive connection."""
    _ctx = None

    def __init__(self, machine, timeout=8.0):
        self.machine, self.timeout, self.conn = machine, timeout, None
        if Api._ctx is None:
            Api._ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()

    def call(self, method, path, body=None):
        """(status, text, seconds, error)"""
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json",
                   "X-NCA-API-Version": str(API_VERSION), "X-Request-Id": f"req_{uuid.uuid4().hex}"}
        data = None
        if method != "GET":
            headers["Idempotency-Key"] = uuid.uuid4().hex
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json; charset=utf-8"
        t0 = time.perf_counter()
        try:
            if self.conn is None:
                self.conn = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=Api._ctx,
                                                        timeout=self.timeout)
            self.conn.request(method, path, body=data, headers=headers)
            r = self.conn.getresponse()
            text = r.read().decode("utf-8", "replace")
            return r.status, text, time.perf_counter() - t0, None
        except Exception as exc:  # noqa: BLE001
            try:
                self.conn.close()
            except Exception:  # noqa: BLE001
                pass
            self.conn = None
            return None, "", time.perf_counter() - t0, repr(exc)[:200]

    def get(self, path):
        s, t, secs, e = self.call("GET", path)
        return (jparse(t) if s == 200 else None), s, secs, e


def machines_of(api):
    d, s, _, _ = api.get("/v3/machines")
    return d.get("items") if isinstance(d, dict) else None


def status_of(api):
    d, s, _, _ = api.get("/v3/cluster/status")
    return d if isinstance(d, dict) else None


def pods_all(api):
    pods = []
    for a in APPS:
        d, s, _, _ = api.get(f"/v3/apps/{a}/pods")
        if not isinstance(d, dict):
            return None
        pods += d.get("items", [])
    return pods


def roles(items):
    v = sorted(NAME.get(m["id"], m["id"]) for m in items if m.get("raft_role") in ("leader", "follower"))
    l = sorted(NAME.get(m["id"], m["id"]) for m in items if m.get("raft_role") == "learner")
    return v, l


def ready_on(pods, machine_id):
    return sum(1 for p in pods if p.get("machine_id") == machine_id and p.get("state") == "ready" and p.get("ready"))


def containers_on(machine):
    r = dx(machine, "docker", "ps", "--format", "{{.Names}}|{{.Image}}|{{.Status}}")
    lines = [l for l in r.stdout.splitlines() if l.strip()]
    return lines, sum(1 for l in lines if "busybox" in l)


# ---------------------------------------------------------------- background observers
STOP = threading.Event()


def sampler(machine, fname, period, fn):
    api = Api(machine)
    n = 0
    with open(OUT / fname, "w") as f:
        while not STOP.is_set():
            t0 = time.time()
            rec = fn(api, n)
            rec["t"] = round(t0, 3)
            rec["t2"] = round(time.time(), 3)
            f.write(json.dumps(rec, separators=(",", ":")) + "\n")
            f.flush()
            n += 1
            wait = period - (time.time() - t0)
            if wait > 0:
                STOP.wait(wait)


def s1_fn(api, n):
    rec = {}
    d, s, secs, e = api.get("/v3/cluster/status")
    rec["cs"] = {"voters": sorted(NAME.get(v, v) for v in d.get("voter_ids", [])), "leader": NAME.get(d.get("leader_id"), d.get("leader_id")),
                 "q": d.get("quorum_available"), "revision": d.get("revision")} if d else {"err": e or s}
    if n % 3 == 0:
        items = machines_of(api)
        rec["ms"] = [[NAME.get(m["id"], m["id"]), m.get("state"), m.get("raft_role")] for m in items] if items is not None else None
    return rec


def s2_fn(api, n):
    pods = pods_all(api)
    if pods is None:
        return {"err": True}
    return {"p": [[p["id"], NAME.get(p.get("machine_id"), p.get("machine_id")), p.get("state"), bool(p.get("ready"))] for p in pods]}


def reader(machine, fname, path, period=0.25):
    api = Api(machine, timeout=5.0)
    with open(OUT / fname, "w") as f:
        while not STOP.is_set():
            t0 = time.time()
            s, text, secs, e = api.call("GET", path)
            f.write(json.dumps({"t": round(t0, 3), "s": s, "secs": round(secs, 4), "e": e}, separators=(",", ":")) + "\n")
            f.flush()
            wait = period - (time.time() - t0)
            if wait > 0:
                STOP.wait(wait)


def stream_lines(cmd, fname, stopper):
    """Run cmd, write each output line with its receive time; returns the Popen."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)

    def pump():
        with open(OUT / fname, "w") as f:
            for line in p.stdout:
                f.write(json.dumps({"t": round(time.time(), 3), "line": line.rstrip("\n")}) + "\n")
                f.flush()

    th = threading.Thread(target=pump, daemon=True)
    th.start()
    return p, th


def read_jsonl(fname):
    out = []
    with open(OUT / fname) as f:
        for line in f:
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ---------------------------------------------------------------- the leave
def run_leave(machine, tag, cap=300.0):
    """`nca machine leave` in the machine's own shell. Returns a dict with times (wall, seconds since start)."""
    # `-t`: the command runs on a pseudo terminal, as in an operator's shell. The CLI prints its acceptance line
    # ("... is leaving the cluster ... waiting...") only when stderr is a terminal (cli/mod.rs `note`).
    cmd = ["docker", "exec", "-t", live.container(machine), "nca", "machine", "leave"]
    lines = []
    t_start = time.time()
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1)

    def pump(stream, name):
        for line in stream:
            lines.append((time.time(), name, line.rstrip("\r\n")))

    ths = [threading.Thread(target=pump, args=(p.stdout, "stdout"), daemon=True),
           threading.Thread(target=pump, args=(p.stderr, "stderr"), daemon=True)]
    for t in ths:
        t.start()
    return {"p": p, "lines": lines, "t_start": t_start, "ths": ths, "cap": cap, "tag": tag, "machine": machine}


def finish_leave(h):
    p = h["p"]
    try:
        rc = p.wait(timeout=max(1.0, h["cap"] - (time.time() - h["t_start"])))
        timed_out = False
    except subprocess.TimeoutExpired:
        p.kill()
        rc, timed_out = None, True
    t_exit = time.time()
    for t in h["ths"]:
        t.join(timeout=2)
    ls = [{"dt": round(t - h["t_start"], 3), "stream": s, "line": l} for t, s, l in h["lines"]]
    (OUT / f"leave-{h['tag']}-output.txt").write_text("\n".join(f"{x['dt']:8.3f} {x['stream']}: {x['line']}" for x in ls) + f"\nexit {rc}\n")
    return {"rc": rc, "timed_out": timed_out, "seconds": round(t_exit - h["t_start"], 3), "t_exit": t_exit, "lines": ls}


def leave_and_watch(machine, tag, stay, expect_left_ids=True):
    """Run the leave; meanwhile poll (every second) `nca machines` on `stay` and the pods. Returns facts."""
    api = Api(stay[1])
    mid_ = mid(machine)
    dockev = None
    dockev, dth = stream_lines(["docker", "exec", live.container(machine), "docker", "events", "--format", "{{json .}}"],
                               f"dockerevents-{tag}.jsonl", None)
    time.sleep(0.5)
    h = run_leave(machine, tag)
    t_start = h["t_start"]
    facts = {"t_start": t_start, "load_start": load(), "machine": machine}
    t_left = t_pods = None
    first_cli_seen = None
    while True:
        now = time.time()
        if t_left is None:
            r = dx(stay[0], "nca", "--json", "machines")
            d = jparse(r.stdout)
            items = d.get("items") if isinstance(d, dict) else None
            if items is not None:
                mine = [m for m in items if m["id"] == mid_]
                if not mine or mine[0].get("state") == "left":
                    t_left = time.time()
                    facts["machines_cli_after_left"] = {"listed": bool(mine), "state": mine[0].get("state") if mine else None,
                                                         "count": len(items), "states": {NAME.get(m["id"]): m.get("state") for m in items}}
        if t_pods is None:
            pods = pods_all(api)
            if pods is not None and len(pods) == DESIRED and all(p.get("state") == "ready" and p.get("ready") for p in pods) \
                    and all(p.get("machine_id") != mid_ for p in pods):
                t_pods = time.time()
        done = h["p"].poll() is not None
        if (done and t_left is not None and t_pods is not None) or now - t_start > 150:
            break
        time.sleep(0.5)
    res = finish_leave(h)
    facts.update(res)
    facts["t_left_seen"] = None if t_left is None else round(t_left - t_start, 3)
    facts["t_pods_ready_elsewhere"] = None if t_pods is None else round(t_pods - t_start, 3)
    facts["load_end"] = load()
    time.sleep(2)
    dockev.kill()
    dth.join(timeout=2)
    dx(machine, "pkill", "-f", "docker events --format")
    return facts


def leftovers(machine, tag, t_start):
    d = OUT / f"left-{tag}"
    d.mkdir(exist_ok=True)
    o = {}

    def put(name, r):
        text = r.stdout + (("\n[stderr] " + r.stderr) if r.stderr.strip() else "")
        (d / name).write_text(text)
        return r

    st = put("nca-status.txt", dx(machine, "nca", "status"))
    put("nca-status.json", dx(machine, "nca", "--json", "status"))
    o["status_rc"] = st.returncode
    o["status_text"] = st.stdout.strip()[:600]
    js = jparse(dx(machine, "nca", "--json", "status").stdout) or {}
    o["status_left_object"] = (js.get("local") or {}).get("left") if isinstance(js, dict) else None
    ps = put("docker-ps-a.txt", dx(machine, "docker", "ps", "-a", "--format", "{{.Names}}|{{.Image}}|{{.Status}}"))
    o["containers_all"] = [l for l in ps.stdout.splitlines() if l.strip()]
    o["unit_active"] = dx(machine, "systemctl", "is-active", "nca").stdout.strip()
    put("dirs.txt", dx(machine, "sh", "-c", "ls -A /var/lib/nca /etc/nca /run/nca 2>&1"))
    o["dirs"] = dx(machine, "sh", "-c", "for d in /var/lib/nca /etc/nca /run/nca; do printf '%s=' $d; ls -A $d 2>/dev/null | wc -l; done").stdout.split()
    links = put("ip-link.txt", dx(machine, "ip", "-o", "link"))
    o["nca_devices"] = [l.split(":")[1].strip() for l in links.stdout.splitlines() if "nca" in l]
    o["nftables_nca_tables"] = [l for l in dx(machine, "nft", "list", "tables").stdout.splitlines() if "nca" in l]
    ss = put("listening.txt", dx(machine, "ss", "-ltnuH"))
    o["listening"] = [" ".join(l.split()[:5]) for l in ss.stdout.splitlines()]
    sock = put("local-status.txt", dx(machine, "curl", "-sS", "--max-time", "5", "--unix-socket", "/run/nca/nca.sock",
                                       "-H", f"X-NCA-API-Version: {API_VERSION}", "http://localhost/v3/local/status"))
    o["socket_status"] = sock.returncode
    j = dx(machine, "journalctl", "-u", "nca", "--since", f"@{int(t_start - 3)}", "--no-pager", "-o", "short-iso-precise", timeout=60)
    (d / "journal.txt").write_text(j.stdout[-60000:])
    return o


# ---------------------------------------------------------------- analysis
def analyse_leave(tag, leaver, facts, s1, s2, voters_before, leaver_is_voter):
    lid = leaver
    t0, t1 = facts["t_start"], facts["t_exit"]
    rows = [r for r in s1 if t0 - 1.0 <= r["t"] <= t1 + 3.0]
    cs_rows = [r for r in rows if "voters" in r.get("cs", {})]
    before = [r for r in s1 if r["t"] < t0 and "voters" in r.get("cs", {})]
    out = {"samples_cs": len(cs_rows), "samples_total_s1": len(rows)}
    gaps = [b["t"] - a["t"] for a, b in zip(cs_rows, cs_rows[1:])]
    out["cs_max_gap"] = round(max(gaps), 3) if gaps else None
    out["cs_median_gap"] = round(sorted(gaps)[len(gaps) // 2], 3) if gaps else None
    out["cs_failed_samples"] = [(round(r["t"] - t0, 2), r["cs"].get("err")) for r in rows if "err" in r.get("cs", {})]
    # voter-set transitions (relative to the command start)
    trans = []
    last = None
    for r in cs_rows:
        v = tuple(r["cs"]["voters"])
        if v != last:
            trans.append({"dt": round(r["t"] - t0, 3), "voters": list(v), "leader": r["cs"]["leader"]})
            last = v
    out["voter_transitions"] = trans
    lt = []
    last = None
    for r in cs_rows:
        if r["cs"]["leader"] != last:
            lt.append({"dt": round(r["t"] - t0, 3), "leader": r["cs"]["leader"]})
            last = r["cs"]["leader"]
    out["leader_transitions"] = lt
    after_start = [r for r in cs_rows if r["t"] >= t0]
    out["min_voters"] = min((len(r["cs"]["voters"]) for r in after_start), default=None)
    out["max_voters"] = max((len(r["cs"]["voters"]) for r in after_start), default=None)
    out["quorum_false_samples"] = [round(r["t"] - t0, 2) for r in after_start if r["cs"].get("q") is False]
    new = None
    t_added = t_removed = None
    for r in after_start:
        v = set(r["cs"]["voters"])
        if t_added is None and (v - set(voters_before)):
            t_added = round(r["t"] - t0, 3)
            new = sorted(v - set(voters_before))
        if t_removed is None and lid in set(voters_before) and lid not in v:
            t_removed = round(r["t"] - t0, 3)
    out["t_new_voter_first_seen"], out["new_voters"], out["t_leaver_out_of_voters"] = t_added, new, t_removed
    # at the first sample without the leaver, was the new voter already there
    first_without = next((r for r in after_start if lid not in r["cs"]["voters"]), None)
    out["voters_at_first_sample_without_leaver"] = first_without["cs"]["voters"] if first_without else None
    # machine record transitions
    ms_rows = [r for r in rows if r.get("ms")]
    st = []
    last = None
    t_gone = None
    for r in ms_rows:
        rec = next((m for m in r["ms"] if m[0] == lid), None)
        key = None if rec is None else (rec[1], rec[2])
        if key != last:
            st.append({"dt": round(r["t"] - t0, 3), "state_role": key})
            last = key
        if rec is None and t_gone is None and r["t"] >= t0:
            t_gone = round(r["t"] - t0, 3)
    out["leaver_record_transitions"] = st
    out["t_leaver_record_gone"] = t_gone
    # pods on the leaver (S2)
    prow = [r for r in s2 if "p" in r and t0 - 1.0 <= r["t"] <= t1 + 5.0]
    first_draining = zero_on = all_ready_elsewhere = None
    for r in prow:
        on = [p for p in r["p"] if p[1] == lid]
        if first_draining is None and r["t"] >= t0 and any(p[2] != "ready" for p in on):
            first_draining = round(r["t"] - t0, 3)
        if zero_on is None and r["t"] >= t0 and not on:
            zero_on = round(r["t"] - t0, 3)
        if all_ready_elsewhere is None and r["t"] >= t0 and not on and len(r["p"]) == DESIRED and all(p[2] == "ready" and p[3] for p in r["p"]):
            all_ready_elsewhere = round(r["t"] - t0, 3)
    out["t_first_pod_not_ready_on_leaver"] = first_draining
    out["t_no_pod_listed_on_leaver"] = zero_on
    out["t_all_pods_ready_elsewhere"] = all_ready_elsewhere
    pg = [b["t"] - a["t"] for a, b in zip(prow, prow[1:])]
    out["pods_samples"] = len(prow)
    out["pods_max_gap"] = round(max(pg), 3) if pg else None
    pc = []
    last = None
    for r in prow:
        on = tuple(sorted(Counter_(p[2] for p in r["p"] if p[1] == lid).items()))
        total = Counter_(p[2] for p in r["p"])
        key = (on, tuple(sorted(total.items())))
        if key != last:
            pc.append({"dt": round(r["t"] - t0, 3), "on_leaver": dict(on), "all": dict(total)})
            last = key
    out["pod_state_transitions"] = pc
    return out


def Counter_(it):
    c = {}
    for x in it:
        c[x] = c.get(x, 0) + 1
    return c


def analyse_docker_events(tag):
    evs = []
    for r in read_jsonl(f"dockerevents-{tag}.jsonl"):
        e = jparse(r["line"])
        if isinstance(e, dict) and e.get("Type") == "container":
            evs.append((r["t"], e))
    per = {}
    for t, e in evs:
        a = e.get("Actor", {})
        attrs = a.get("Attributes", {})
        if "busybox" not in attrs.get("image", ""):
            continue
        cid = a.get("ID", "")[:12]
        d = per.setdefault(cid, {"name": attrs.get("name")})
        act = e.get("Action", "")
        if act == "kill":
            d["kill_t"] = e.get("timeNano", 0) / 1e9
            d["signal"] = attrs.get("signal")
        elif act == "die":
            d["die_t"] = e.get("timeNano", 0) / 1e9
            d["exit"] = attrs.get("exitCode")
    rows = []
    for cid, d in per.items():
        rows.append({"id": cid, "name": d.get("name"), "signal": d.get("signal"), "exit": d.get("exit"),
                     "kill_to_die": None if "kill_t" not in d or "die_t" not in d else round(d["die_t"] - d["kill_t"], 3)})
    return rows


def analyse_reads(fname, t_from, t_to):
    rs = [r for r in read_jsonl(fname) if t_from <= r["t"] <= t_to]
    bad = [r for r in rs if not (r["s"] and 200 <= r["s"] < 300) or r["secs"] > 5.0]
    secs = sorted(r["secs"] for r in rs)
    gaps = [b["t"] - a["t"] for a, b in zip(rs, rs[1:])]
    return {"requests": len(rs), "failures": [{"t": round(r["t"] - T0, 2), "status": r["s"], "secs": r["secs"], "err": r["e"]} for r in bad],
            "max_secs": max(secs) if secs else None, "p99_secs": secs[int(len(secs) * 0.99) - 1] if len(secs) > 1 else None,
            "slow_over_1s": sum(1 for s in secs if s > 1.0), "max_gap": round(max(gaps), 3) if gaps else None}


def steady(api, machines_n, voters_n, learners_n, limit=180):
    t0 = time.time()
    while time.time() - t0 < limit:
        items = machines_of(api)
        pods = pods_all(api)
        if items is not None and pods is not None and len(items) == machines_n and all(m["state"] == "active" for m in items):
            v, l = roles(items)
            if len(v) == voters_n and len(l) == learners_n and len(pods) == DESIRED and all(p["state"] == "ready" and p["ready"] for p in pods):
                return round(time.time() - t0, 1), v, l
        time.sleep(1)
    return None, None, None


# ---------------------------------------------------------------- main
def main():
    say(f"EDGE-006 {MODE}; load {load()}; uptime {open('/proc/uptime').read().split()[0]}s")
    RESULTS["load_start"] = open("/proc/loadavg").read().strip()
    RESULTS["uptime_start"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    api2 = Api("m2")
    items = machines_of(api2)
    cs = status_of(api2)
    v, l = roles(items or [])
    leader = NAME.get(cs.get("leader_id")) if cs else None
    note("start", machines=[(NAME.get(m["id"]), m["role"], m["state"], m["raft_role"]) for m in items], voters=v, standbys=l, leader=leader)
    check("S1 five machines, all controllers, all active", len(items) == 5 and all(m["role"] == "controller" and m["state"] == "active" for m in items))
    check("S2 three voters and two standbys before the first leave", len(v) == 3 and len(l) == 2, voters=v, standbys=l, leader=leader)
    stay = [m for m in v if m != leader]
    if len(stay) < 2 or leader is None:
        say("cannot choose the observers")
        sys.exit(2)
    # apps
    cmd = ["sh", "-c", "trap 'exit 0' TERM; sleep 3600 & wait"]
    resources = [{"kind": "app", "spec": App(a, image=IMAGE, port=None, command=cmd, scale=SCALE, stop_timeout="20s",
                                              reserved_cpu=0.05, reserved_memory="32Mi").to_dict()} for a in APPS]
    s, text, secs, e = Api(stay[0]).call("POST", "/v3/deploy", {"resources": resources, "refresh_images": False, "dry_run": False, "adopt": []})
    check("S3 deploy of the three apps answers 200", s == 200, status=s, seconds=round(secs, 3), body=text[:200] if s != 200 else None)
    t_dep = time.time()
    secs_ready, vv, ll = steady(Api(stay[0]), 5, 3, 2, limit=300)
    check("S4 18 pods ready and the cluster steady (5 active, 3 voters, 2 standbys)", secs_ready is not None, seconds=secs_ready)
    if secs_ready is None:
        sys.exit(2)
    pods = pods_all(Api(stay[0]))
    note("pods placed", per_machine={NAME.get(k, k): ready_on(pods, k) for k in {p["machine_id"] for p in pods}})
    time.sleep(5)

    # observers
    threads = [
        threading.Thread(target=sampler, args=(stay[0], "s1-cluster-machines.jsonl", 0.1, s1_fn), daemon=True),
        threading.Thread(target=sampler, args=(stay[1], "s2-pods.jsonl", 0.5, s2_fn), daemon=True),
        threading.Thread(target=reader, args=(stay[0], "read-loop-1.jsonl", "/v3/cluster/status"), daemon=True),
        threading.Thread(target=reader, args=(stay[1], "read-loop-2.jsonl", "/v3/machines"), daemon=True),
    ]
    for t in threads:
        t.start()
    evp, evth = stream_lines(["docker", "exec", live.container(stay[0]), "nca", "--json", "events", "--follow"], "events-follow.jsonl", None)
    time.sleep(3)
    RESULTS["notes"]["observers"] = {"cluster_status_sampler_on": stay[0], "pods_sampler_on": stay[1], "read_loop_1": [stay[0], "GET /v3/cluster/status", "every 250 ms"],
                                     "read_loop_2": [stay[1], "GET /v3/machines", "every 250 ms"], "events_follow_on": stay[0]}

    results = {}
    voters_before = list(v)
    leavers = [("L1", leader)]
    for tag, leaver in leavers:
        pass

    def one_leave(tag, leaver, voters_before, leaver_is_voter, stay):
        # E1
        pods = pods_all(Api(stay[1]))
        n_api = ready_on(pods, mid(leaver))
        lines, n_docker = containers_on(leaver)
        (OUT / f"precondition-{tag}.txt").write_text("\n".join(lines) + f"\nready pods by the API on {leaver}: {n_api}\nbusybox containers by docker ps: {n_docker}\n")
        check(f"{tag} E1 {leaver} hosts at least 2 ready pods before the leave (API) and 2 containers (docker ps)", n_api >= 2 and n_docker >= 2,
              ready_pods_api=n_api, containers_docker=n_docker, load=load())
        pre_status = dx(leaver, "nca", "--json", "status").stdout
        (OUT / f"nca-status-before-{tag}.json").write_text(pre_status)
        note(f"{tag} leave starts", machine=leaver, load=load())
        facts = leave_and_watch(leaver, tag, stay)
        note(f"{tag} leave command ended", rc=facts["rc"], seconds=facts["seconds"], t_left_seen=facts["t_left_seen"], t_pods=facts["t_pods_ready_elsewhere"])
        lines = facts["lines"]
        first = lines[0] if lines else None
        last = lines[-1] if lines else None
        check(f"{tag} E2 exit code 0", facts["rc"] == 0, rc=facts["rc"], timed_out=facts["timed_out"])
        check(f"{tag} E3 the command exits within 5.0 s", facts["seconds"] <= 5.0, seconds=facts["seconds"], load=facts["load_start"])
        accept_ok = first is not None and "is leaving the cluster" in first["line"] and first["dt"] <= 5.0
        complete = last is not None and last["line"].startswith(f"machine {mid(leaver)} left cluster") and facts["rc"] == 0
        check(f"{tag} E4 acceptance line within 5.0 s, then the complete final line", accept_ok and complete,
              first=first, last=last, line_count=len(lines))
        check(f"{tag} E5 within 120 s of the start another machine's `nca machines` does not list it (or lists it left)",
              facts["t_left_seen"] is not None and facts["t_left_seen"] <= 120, seconds=facts["t_left_seen"], seen=facts.get("machines_cli_after_left"))
        check(f"{tag} E6 within 120 s of the start all {DESIRED} pods ready on other machines, none listed on {leaver}",
              facts["t_pods_ready_elsewhere"] is not None and facts["t_pods_ready_elsewhere"] <= 120, seconds=facts["t_pods_ready_elsewhere"])
        # E7 after the leave, through another machine, by CLI
        cs = jparse(dx(stay[0], "nca", "--json", "cluster", "status").stdout) or {}
        vids = sorted(NAME.get(x, x) for x in cs.get("voter_ids", []))
        (OUT / f"cluster-status-after-{tag}.json").write_text(json.dumps(cs, indent=1))
        mcli = jparse(dx(stay[0], "nca", "--json", "machines").stdout) or {}
        (OUT / f"machines-after-{tag}.json").write_text(json.dumps(mcli, indent=1))
        check(f"{tag} E7 `nca cluster status` on another machine lists exactly 3 voters, none is {leaver}",
              len(vids) == 3 and leaver not in vids, voters=vids, leader=NAME.get(cs.get("leader_id")), quorum=cs.get("quorum_available"))
        facts["voters_after"] = vids
        time.sleep(2)
        o = leftovers(leaver, tag, facts["t_start"])
        facts["leftovers"] = o
        no_cont = not o["containers_all"]
        check(f"{tag} E9 {leaver} afterwards: own `nca status` reports left, no container, no nca device or table, socket answers",
              o["status_rc"] == 0 and bool(o["status_left_object"]) and no_cont and not o["nca_devices"] and not o["nftables_nca_tables"] and o["socket_status"] == 0,
              status_left=o["status_left_object"], containers=o["containers_all"], devices=o["nca_devices"], nft=o["nftables_nca_tables"],
              unit=o["unit_active"], dirs=o["dirs"], listening=o["listening"])
        results[tag] = facts
        return facts

    # ---- leave 1
    f1 = one_leave("L1", leader, voters_before, True, stay)
    secs_steady, v2, l2 = steady(Api(stay[0]), 4, 3, 1, limit=180)
    note("steady after L1", seconds=secs_steady, voters=v2, standbys=l2)
    check("L1 steady: 4 machines active, 3 voters, 1 standby, 18 pods ready", secs_steady is not None, seconds=secs_steady, voters=v2, standbys=l2)
    if secs_steady is None:
        STOP.set()
        finalize(results, voters_before, leader)
        return
    # ---- leave 2 on the remaining standby
    standby = l2[0]
    voters_mid = list(v2)
    time.sleep(3)
    f2 = one_leave("L2", standby, voters_mid, False, stay)
    time.sleep(8)
    secs_steady2, v3, l3 = steady(Api(stay[0]), 3, 3, 0, limit=120)
    note("steady after L2", seconds=secs_steady2, voters=v3, standbys=l3)
    # stop observers
    STOP.set()
    time.sleep(1)
    evp.kill()
    dx(stay[0], "pkill", "-f", "nca --json events --follow")
    # ---- analysis of L1 and L2
    s1 = read_jsonl("s1-cluster-machines.jsonl")
    s2 = read_jsonl("s2-pods.jsonl")
    # flatten s1 record layout for analysis
    for r in s1:
        r.setdefault("cs", {})
        if "voters" in r["cs"]:
            pass
    a1 = analyse_leave("L1", leader, f1, [{"t": r["t"], "cs": r["cs"], "ms": r.get("ms")} for r in s1], s2, voters_before, True)
    a2 = analyse_leave("L2", standby, f2, [{"t": r["t"], "cs": r["cs"], "ms": r.get("ms")} for r in s1], s2, voters_mid, False)
    RESULTS["analysis"] = {"L1": a1, "L2": a2}
    check("L1 E8 voter replaced first: a standby is a voter before the leader leaves the voter set; never fewer than 3 voters in any sample",
          a1["min_voters"] is not None and a1["min_voters"] >= 3 and a1["t_new_voter_first_seen"] is not None and a1["t_leaver_out_of_voters"] is not None
          and a1["t_new_voter_first_seen"] <= a1["t_leaver_out_of_voters"] and len(a1["voters_at_first_sample_without_leaver"] or []) == 3,
          min_voters=a1["min_voters"], max_voters=a1["max_voters"], t_new_voter=a1["t_new_voter_first_seen"], new=a1["new_voters"],
          t_leaver_out=a1["t_leaver_out_of_voters"], voters_when_leaver_first_absent=a1["voters_at_first_sample_without_leaver"],
          t_record_gone=a1["t_leaver_record_gone"], t_first_pod_not_ready=a1["t_first_pod_not_ready_on_leaver"], t_no_pod_listed=a1["t_no_pod_listed_on_leaver"],
          cs_max_gap=a1["cs_max_gap"], transitions=a1["voter_transitions"])
    order_ok = (a1["t_leaver_out_of_voters"] is not None and a1["t_leaver_record_gone"] is not None
                and a1["t_leaver_out_of_voters"] <= a1["t_leaver_record_gone"] + 0.35
                and (a1["t_no_pod_listed_on_leaver"] is None or a1["t_no_pod_listed_on_leaver"] <= a1["t_leaver_record_gone"] + 0.6))
    check("L1 E8b the leader's record is gone after it left the voter set and after its last pod left it", order_ok,
          t_leaver_out=a1["t_leaver_out_of_voters"], t_record_gone=a1["t_leaver_record_gone"], t_no_pod=a1["t_no_pod_listed_on_leaver"])
    same = all(set(t["voters"]) == set(voters_mid) for t in a2["voter_transitions"]) and a2["min_voters"] == 3 and a2["max_voters"] == 3
    check("L2 E8 the voter set is the same in every sample during the standby's leave", same, transitions=a2["voter_transitions"],
          min_voters=a2["min_voters"], max_voters=a2["max_voters"])
    # E10
    t_a, t_b = f1["t_start"] - 2, f2["t_exit"] + 5
    r1 = analyse_reads("read-loop-1.jsonl", t_a, t_b)
    r2 = analyse_reads("read-loop-2.jsonl", t_a, t_b)
    RESULTS["analysis"]["reads"] = {"read-loop-1": r1, "read-loop-2": r2}
    check(f"E10 read loop on {stay[0]} (GET /v3/cluster/status every 250 ms) from 2 s before leave 1 to 5 s after leave 2: every request 2xx within 5 s",
          not r1["failures"], **r1)
    check(f"E10 read loop on {stay[1]} (GET /v3/machines every 250 ms): every request 2xx within 5 s", not r2["failures"], **r2)
    # E11
    for tag in ("L1", "L2"):
        rows = analyse_docker_events(tag)
        RESULTS["analysis"][f"dockerevents-{tag}"] = rows
        ok = len(rows) >= 2 and all(r["signal"] == "15" and r["exit"] == "0" and r["kill_to_die"] is not None and r["kill_to_die"] <= 5.0 for r in rows)
        check(f"{tag} E11 each pod container on the leaver got SIGTERM (15), exited 0, within 5 s of the kill", ok, containers=len(rows),
              signals=sorted({str(r["signal"]) for r in rows}), exits=sorted({str(r["exit"]) for r in rows}),
              max_kill_to_die=max((r["kill_to_die"] for r in rows if r["kill_to_die"] is not None), default=None))
    # events summary
    evs = []
    for r in read_jsonl("events-follow.jsonl"):
        e = jparse(r["line"])
        if isinstance(e, dict) and str(e.get("type", "")).startswith(("machine.", "pod.draining", "pod.stopped")):
            evs.append({"recv": round(r["t"] - f1["t_start"], 3), "type": e.get("type"), "machine": NAME.get(e.get("machine_id"), e.get("machine_id")),
                        "pod": e.get("pod_id") or e.get("data", {}).get("pod_id")})
    (OUT / "events-summary.json").write_text(json.dumps(evs, indent=1))
    RESULTS["analysis"]["events_machine"] = [e for e in evs if e["type"].startswith("machine.")]

    # ---- refusal cases on the three remaining machines (all voters, no standby)
    refusal(results, stay, leader, standby, v3)
    finalize(results, voters_before, leader)


def refusal(results, stay, leader0, standby, voters_now):
    note("refusal cases begin", voters=voters_now)
    api = Api(stay[0])
    items = machines_of(api)
    cs = status_of(api)
    leader = NAME.get(cs.get("leader_id")) if cs else None
    vs = [m for m in voters_now]
    others = [m for m in vs if m != leader]
    if len(others) < 2:
        check("R0 three voters before the refusal cases", False, voters=voters_now)
        return
    X, Y = others[0], others[1]
    note("R1 stop the daemon of X, leave on Y", leader=leader, stopped=X, leaving=Y)
    r = dx(X, "systemctl", "stop", "nca", timeout=90)
    time.sleep(1)
    t0 = time.time()
    h = run_leave(Y, "R1", cap=90)
    res = finish_leave(h)
    (OUT / "R1-result.json").write_text(json.dumps({k: v for k, v in res.items() if k != "t_exit"}, indent=1))
    ap = Api(leader)
    mi = machines_of(ap)
    cs2 = status_of(ap)
    ystate = next((m["state"] for m in (mi or []) if NAME.get(m["id"]) == Y), "absent")
    vids = sorted(NAME.get(x, x) for x in (cs2 or {}).get("voter_ids", []))
    text = " ".join(x["line"] for x in res["lines"])
    check("R1 with one other voter down, the leave of a voter is refused (exit non-zero, conflict, within 5 s) and nothing changes",
          res["rc"] not in (0, None) and "cannot leave" in text and res["seconds"] <= 5.0 and ystate == "active" and len(vids) == 3,
          rc=res["rc"], seconds=res["seconds"], output=text[:400], leaver_state=ystate, voters=vids)
    dx(X, "systemctl", "start", "nca", timeout=90)
    t_up = time.time()
    ok = False
    while time.time() - t_up < 120:
        mi = machines_of(Api(leader))
        c = status_of(Api(leader))
        if mi and len(mi) == 3 and all(m["state"] == "active" for m in mi) and c and c.get("quorum_available"):
            ok = True
            break
        time.sleep(1)
    time.sleep(10)
    note("R1 X back", seconds=round(time.time() - t_up, 1), ok=ok)
    check("R1b the stopped voter came back: 3 machines active, quorum", ok)
    # R2: all up, no standby
    cs3 = status_of(Api(leader))
    leader_now = NAME.get(cs3.get("leader_id")) if cs3 else leader
    Y2 = next(m for m in vs if m != leader_now)
    note("R2 leave of a voter with all voters up and no standby", leaving=Y2, leader=leader_now)
    h = run_leave(Y2, "R2", cap=240)
    res = finish_leave(h)
    (OUT / "R2-result.json").write_text(json.dumps({k: v for k, v in res.items() if k != "t_exit"}, indent=1))
    time.sleep(3)
    other = next(m for m in vs if m != Y2)
    mi = machines_of(Api(other))
    cs4 = status_of(Api(other))
    vids = sorted(NAME.get(x, x) for x in (cs4 or {}).get("voter_ids", []))
    mine = [m for m in (mi or []) if NAME.get(m["id"]) == Y2]
    pods = pods_all(Api(other)) or []
    check("R2 (documents: accepted) a voter leaves with all voters up and no standby: exit 0, machine gone or left, 2 voters remain",
          res["rc"] == 0 and (not mine or mine[0]["state"] == "left") and len(vids) == 2, rc=res["rc"], seconds=res["seconds"],
          output=" | ".join(x["line"] for x in res["lines"])[:500], voters=vids, machine_listed=bool(mine),
          pods_ready=sum(1 for p in pods if p["state"] == "ready" and p["ready"]), pods_total=len(pods))
    RESULTS["notes"]["R2_refused_by_product"] = res["rc"] != 0


def finalize(results, voters_before, leader):
    RESULTS["load_end"] = open("/proc/loadavg").read().strip()
    RESULTS["uptime_end"] = subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()
    RESULTS["leave_facts"] = {k: {kk: vv for kk, vv in v.items() if kk not in ("lines", "t_exit")} for k, v in results.items()}
    for k, v in results.items():
        RESULTS["leave_facts"][k]["lines"] = v["lines"]
    (OUT / "results.json").write_text(json.dumps(RESULTS, indent=1, sort_keys=True, default=str))
    bad = [c["check"] for c in RESULTS["checks"] if not c["ok"]]
    say(f"SUMMARY {len(RESULTS['checks']) - len(bad)} of {len(RESULTS['checks'])} checks hold; failed: {bad}")
    sys.exit(1 if bad else 0)


try:
    main()
finally:
    STOP.set()
