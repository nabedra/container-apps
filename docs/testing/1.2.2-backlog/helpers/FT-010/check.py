#!/usr/bin/env python3
"""FT-010 on a live cluster of three machines (run.sh makes it): a failed start is retried in place with
backoff, one ``pod.failed`` per transition, and the pod is Ready within the cap plus 30 s of the cause going.
EXPECTED.md beside this file says what each check expects and why.

Every machine's ``start_backoff_max`` is set to 20 s in /etc/nca/config.json and its daemon restarted
(``lib.set_machine_interval``) before anything is deployed. Then one cause after the other, each with its own
app of scale 1 (FT010_CAUSES, in the order given):

absent  ``<registry>/live/ft010@sha256:<D>``, ``D`` of an image the registry does not have for 300 s; then push.
error   the same kind of reference behind a registry that answers 500 for 300 s; then it answers again.
creds   the same behind a registry that asks a login, the secret holding a wrong password for 300 s; then
        the secret is set right.
exit    a command that exits 1 until a small server serves a file ``go``; the file is made after 150 s. After
        Ready the file is removed and the container killed once, for a second transition into ``failed``.

Attempt times of the pulls come from the registry's request log (absent) or the failing registry's own log
(error, creds), and from the docker daemon's debug journal on the pod's machine. Exit and start times come
from ``docker events`` on the machines. The committed side comes from the events and a pod sample each second.

The numbers that decide a check are fixed here, before the counted run.
Environment: FT010_MODE=product|mutant (a label), FT010_CAUSES, OUT (directory for raw files).
"""

import dataclasses
import gzip
import json
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "COR-068"))  # lib.py of COR-068: SDK client, config edit, docker journal
import lib  # noqa: E402
from lib import live, log  # noqa: E402

MODE = os.environ.get("FT010_MODE", "product")
CAUSES = os.environ.get("FT010_CAUSES", "absent,error,creds,exit").split(",")
OUT = os.environ["OUT"]
MACHINES = ["m1", "m2", "m3"]
REG = f"{live.SUBNET}.29:5000"
REG_CTR = live.container("registry")
GATE_CTR = live.container("gate")
FLAG_CTR = live.container("flag")
FLAG_URL = f"http://{live.SUBNET}.28/go"
SECRET = "ft010-registry"
PULLS = {
    "absent": {"app": "ft010", "host": REG, "status": 404},
    "error": {"app": "ft010err", "host": f"{live.SUBNET}.27:5000", "status": 500},
    "creds": {"app": "ft010auth", "host": f"{live.SUBNET}.27:5001", "status": 401},
}
APPX = "ft010x"

# ---- numbers fixed before the run ----------------------------------------------------------------------
CAP_S = 20.0               # start_backoff_max set on every machine
ABSENT_S = float(os.environ.get("FT010_ABSENT_S", "300"))  # a pull cause lasts this long (300 in every counted run)
GROUP_S = 0.5              # requests of one machine closer than this are one attempt
FIRST_RETRY = (0.9, 2.0)   # first gap: 1 s backoff, 0.9 for timer slop, +1 s of pass and pull or start time
EARLY_S = 0.1              # a later gap may be this much shorter than its backoff
SLACK_S = 2.0              # and this much longer (the record's own 22 = 20 + 2)
MAX_GAP_S = 22.0
MIN_ATTEMPTS = 15          # 1+2+4+8+16 = 31 s, then 20 s steps: about 19 attempts in 300 s
READY_BOUND_S = 50.0       # cap + 30 s after the cause is gone
SHRINK_PLATEAU_S = 2.0     # between two capped gaps the second may be this much shorter
CRASH_S = float(os.environ.get("FT010_CRASH_S", "150"))  # how long the process exits at start (150 in every counted run)
fails = []


def check(name, ok, **data):
    if not ok:
        fails.append(name)
    lib.log("CHECK", {"check": name, "ok": bool(ok), **data})


def observe(tag, **data):
    lib.log(tag, data)


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%H:%M:%S.%f")[:-3]


def parse_time(stamp):
    """Epoch of a Go RFC3339Nano stamp such as 2026-12-15T20:01:02.123456789Z."""
    main, _, frac = stamp.rstrip("Z").partition(".")
    return datetime.strptime(main, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp() + float("0." + (frac or "0")[:9])


def save(name, text):
    path = os.path.join(OUT, name)
    if len(text) > 30_000:
        with gzip.open(path + ".gz", "wt") as f:
            f.write(text)
    else:
        with open(path, "w") as f:
            f.write(text)


def machine_of(pod):
    return None if not pod.machine_id else "m" + str(int(pod.machine_id, 16))


def backoff(n):
    """The delays before retries 1..n: 1 s doubling to the cap."""
    return [min(1.0 * 2 ** k, CAP_S) for k in range(n)]


def outside(gaps):
    return [(i + 1, round(g, 3), e) for i, (g, e) in enumerate(zip(gaps, backoff(len(gaps)))) if not (e - EARLY_S <= g <= e + SLACK_S)]


def shrinks(gaps):
    """Every gap shorter than the one before, and those that are too much so."""
    every = [(i + 1, round(gaps[i] - gaps[i + 1], 3)) for i in range(len(gaps) - 1) if gaps[i + 1] < gaps[i]]
    return every, [(i, s) for i, s in every if (i <= 4 or s > SHRINK_PLATEAU_S)]


# ---- the registries' request logs -----------------------------------------------------------------------

def docker_log(container, *args):
    r = subprocess.run(["docker", "logs", *args, container], capture_output=True, timeout=60)
    return (r.stdout + r.stderr).decode("utf-8", "replace")


def registry_requests():
    """Every request line of the fixture registry."""
    # The registry writes one access line per request (client address, request, status), without sub-second time;
    # `docker logs --timestamps` adds the time Docker received the line, a few ms after the response.
    text = docker_log(REG_CTR, "--timestamps")
    rows = []
    access = re.compile(r'^(\S+Z) (\d+\.\d+\.\d+\.\d+) - - \[[^\]]+\] "(\w+) (\S+) HTTP/[\d.]+" (\d+) ')
    for line in text.splitlines():
        m = access.match(line)
        if not m:
            continue
        rows.append({"start": parse_time(m.group(1)), "ip": m.group(2), "method": m.group(3), "uri": m.group(4), "status": int(m.group(5))})
    rows.sort(key=lambda r: r["start"])
    return rows, text


def gate_requests():
    """Every request line of the failing registries (gate.py): the time is when the request arrived."""
    text = docker_log(GATE_CTR)
    rows = []
    for line in text.splitlines():
        if line.startswith("{"):
            x = json.loads(line)
            rows.append({"start": x["t"], "ip": x["ip"], "method": x["method"], "uri": x["path"], "status": x["status"], "login": x["login"]})
    rows.sort(key=lambda r: r["start"])
    return rows, text


def group(rows):
    """Attempts: consecutive requests (of one source) less than GROUP_S apart are one."""
    out = []
    for r in rows:
        if out and r["start"] - out[-1]["last"] < GROUP_S:
            out[-1]["requests"].append(r)
            out[-1]["last"] = r["start"]
        else:
            out.append({"start": r["start"], "last": r["start"], "requests": [r]})
    return out


# ---- observers ------------------------------------------------------------------------------------------

EV_FMT = ('{{.TimeNano}}\t{{.Action}}\t{{.ID}}\t{{index .Actor.Attributes "nca.alloc"}}\t{{index .Actor.Attributes "exitCode"}}'
          '\t{{index .Actor.Attributes "image"}}')


def start_docker_events():
    handles = []
    for m in MACHINES:
        f = open(os.path.join(OUT, f"docker-events-{m}.tsv"), "w")
        p = subprocess.Popen(["docker", "exec", live.container(m), "docker", "events", "--filter", "type=container"] +
                             [x for a in ("create", "start", "die", "destroy") for x in ("--filter", f"event={a}")] +
                             ["--format", EV_FMT], stdout=f, stderr=subprocess.STDOUT)
        handles.append((m, p, f))
    return handles


def stop_docker_events(handles):
    for m, p, f in handles:
        p.terminate()
        live.mx(m, "sh", "-c", "pkill -f 'docker events'; true", check=False)
    for m, p, f in handles:
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
        f.close()


def read_docker_events(prefix):
    rows = []
    for m in MACHINES:
        with open(os.path.join(OUT, f"docker-events-{m}.tsv")) as f:
            for line in f:
                p = line.rstrip("\n").split("\t")
                if len(p) == 6 and p[0].isdigit() and p[3].startswith(prefix):
                    rows.append({"t": int(p[0]) / 1e9, "machine": m, "action": p[1], "id": p[2], "alloc": p[3], "exit": p[4], "image": p[5]})
    rows.sort(key=lambda r: r["t"])
    return rows


class Sampler(threading.Thread):
    """One row per second for one app: its pods as the controllers list them; every 5 s the deployment's status."""

    def __init__(self, app, path):
        super().__init__(daemon=True)
        self.app, self.path, self.stop_flag = app, path, threading.Event()
        self.rows = []
        self.deployment = None  # the Deployment receipt, set by the main thread
        self.c = lib.cluster("m1")

    def run(self):
        n = 0
        with open(self.path, "w") as f:
            while not self.stop_flag.is_set():
                t0 = time.time()
                row = {"t": round(t0, 3)}
                try:
                    row["pods"] = [{"id": p.id, "machine": machine_of(p), "generation": p.generation, "state": str(p.state),
                                    "ready": p.ready, "message": p.message} for p in self.c.apps.pods(self.app)]
                except Exception as e:  # the app does not exist yet, or the cluster answered slowly
                    row["error"] = str(e)[:120]
                if self.deployment is not None and n % 5 == 0:
                    try:
                        st = self.deployment.status()
                        row["deployment"] = dataclasses.asdict(st) if dataclasses.is_dataclass(st) else repr(st)
                    except Exception as e:
                        row["deployment_error"] = str(e)[:120]
                row["t_end"] = round(time.time(), 3)
                self.rows.append(row)
                f.write(json.dumps(row, default=str) + "\n")
                f.flush()
                n += 1
                self.stop_flag.wait(max(0.0, 1.0 - (time.time() - t0)))

    def stop(self):
        self.stop_flag.set()
        self.join(10)
        if os.path.getsize(self.path) > 30_000:
            with open(self.path, "rb") as f, gzip.open(self.path + ".gz", "wb") as g:
                g.write(f.read())
            os.remove(self.path)

    def pods(self):
        """The samples that list a pod."""
        return [r for r in list(self.rows) if r.get("pods")]

    def deployment_changes(self, since):
        out = []
        for r in self.rows:
            dep = r.get("deployment")
            if not isinstance(dep, dict):
                continue
            apps = dep.get("apps") or [{}]
            key = [str(dep.get("state")), str(apps[0].get("state")), apps[0].get("ready_pods"), apps[0].get("message")]
            if not out or out[-1][1] != key:
                out.append([round(r["t"] - since, 1), key])
        return out


def wait_for(predicate, deadline, every=0.5):
    """The first non-None answer of ``predicate`` before ``deadline`` (Unix seconds), else None."""
    while time.time() < deadline:
        got = predicate()
        if got is not None:
            return got
        time.sleep(every)
    return None


def ready_time(sampler, after):
    return next((r["t_end"] for r in sampler.pods() if r["t_end"] > after and r["pods"][0]["ready"]), None)


def sleep_until(when):
    while time.time() < when:
        time.sleep(min(10.0, max(0.1, when - time.time())))


def ts(e):
    return float(e["timestamp"]) / 1000.0  # milliseconds since the epoch


def events_of(c, cursor, app):
    return [e for e in lib.events_after(c, cursor) if e.get("app_id") == app]


def last_event_id(c):
    return lib.events_after(c, 0)[-1]["id"]


def event_rows(events, since):
    return [{"id": e["id"], "type": e["type"], "t_s": round(ts(e) - since, 3),
             "message": (e.get("data") or {}).get("message") if isinstance(e.get("data"), dict) else None} for e in events]


# ---- the configuration ------------------------------------------------------------------------------------

def configure():
    """start_backoff_max = 20 s on every machine, the documented way: the key in /etc/nca/config.json, the
    daemon restarted. Returns what each machine holds afterwards."""
    results = {}
    for m in MACHINES:
        r = lib.set_machine_interval(m, CAP_S, key="start_backoff_max")
        results[m] = r
        observe("CONFIG_SET", machine=m, key=r["key"], before=r["before"], read_back=r["read_back"],
                other_keys_unchanged=r["other_keys_unchanged"], main_pid_before=r["main_pid_before"], main_pid_after=r["main_pid_after"])
    c = lib.cluster("m1")

    def settled():
        ms = list(c.machines.list())
        return len(ms) == 3 and all(str(x.state) == "active" for x in ms)

    live.wait_until("three active machines after the restarts", settled, 180, every=3)
    installed = {}
    for m in MACHINES:
        cfg = lib.read_config(m)
        installed[m] = {k: cfg[k] for k in ("start_backoff_min", "start_backoff_max", "machine_reconcile_interval")}
        installed[m]["unit_active"] = lib.sh(m, "systemctl is-active nca").strip()
    observe("CONFIG_INSTALLED", **installed)
    ok = all(v["start_backoff_min"] == {"secs": 1, "nanos": 0} and v["start_backoff_max"] == {"secs": 20, "nanos": 0} and v["unit_active"] == "active"
             for v in installed.values())
    check("S1: start_backoff_min 1 s and start_backoff_max 20 s installed and active on all 3 machines", ok, installed=installed)
    for m in MACHINES:
        lib.docker_debug(m)
    time.sleep(3)
    return results, installed


# ---- the pull causes --------------------------------------------------------------------------------------

def read_work(name):
    with open(os.path.join(live.WORK, name)) as f:
        return f.read().strip()


def fault(c, cause, on):
    """Make the cause present, or remove it (the absent image is removed by the push, not here)."""
    if cause == "error":
        subprocess.run(["docker", "exec", GATE_CTR, "sh", "-c", "touch /state/error" if on else "rm -f /state/error"],
                       check=True, capture_output=True)
    elif cause == "creds":
        c.secrets.set(SECRET, "not-the-password-of-the-fixture" if on else read_work("gate/password"))


def push_absent(app, digest):
    local = f"{live.PREFIX}-{app}:1"
    host_port = subprocess.run(["docker", "port", REG_CTR, "5000/tcp"], capture_output=True, text=True, check=True).stdout.split()[0]
    tag = f"{host_port}/live/{app}:late"
    subprocess.run(["docker", "tag", local, tag], check=True, capture_output=True)
    push = subprocess.run(["docker", "push", tag], capture_output=True, text=True, timeout=300)
    subprocess.run(["docker", "image", "rm", tag], capture_output=True)
    m = re.search(r"digest: (sha256:[0-9a-f]{64})", push.stdout + push.stderr)
    return push.returncode, m.group(1) if m else None


def deploy_under_fault(c, cause, declare, sampler):
    """Get the app committed and placed while the cause is present. A direct deploy first; where the cluster
    refuses that (it checks a login before it commits), the app is committed while the registry is well, with a
    placement no machine meets, and placed by a machine label once the cause is present.
    Returns the deployment, the time from which the machine's attempts count, and the way taken."""
    fault(c, cause, True)
    try:
        dep = c.deploy(declare({}))
        returned = time.time()
        sampler.deployment = dep
        observe(f"DEPLOY_{cause}", way="direct", id=dep.id, action=dep.action, revision=dep.revision, t=iso(returned))
        return dep, returned, "direct"
    except Exception as e:
        observe(f"DEPLOY_REFUSED_{cause}", error=type(e).__name__, message=str(e)[:400])
    fault(c, cause, False)
    dep = c.deploy(declare({"ft010gate": cause}))
    sampler.deployment = dep
    time.sleep(8)
    held = [r["pods"][0] for r in sampler.pods()]
    observe(f"HELD_{cause}", id=dep.id, pods=held[-1:] if held else None, samples_on_a_machine=sum(1 for p in held if p["machine"]))
    fault(c, cause, True)
    m3 = next(m.id for m in c.machines.list() if int(m.id, 16) == 3)
    t0 = time.time()  # no machine has the pod before this call, so no machine has pulled
    c.machines.label(m3, {"ft010gate": cause})
    observe(f"DEPLOY_{cause}", way="label", id=dep.id, labelled="m3", t=iso(t0), label_call_s=round(time.time() - t0, 3))
    return dep, t0, "label"


def run_pull(c, cause):
    from nabedra_container_apps import App, Login, PrivateImage, Secret
    cfg = PULLS[cause]
    app, host = cfg["app"], cfg["host"]
    digest = dict(line.split() for line in read_work("digests").splitlines())[app]
    ref = f"{host}/live/{app}@{digest}"
    image = PrivateImage(ref, credentials=Login(username="ft010", password=Secret(SECRET))) if cause == "creds" else ref

    def declare(requires):
        return App(app, image=image, port=8080, health="/health", scale=1, reserved_cpu=0.1, reserved_memory="32Mi",
                   stop_timeout="3s", requires=requires)

    observe(f"DIGEST_{cause}", digest=digest, ref=ref, uptime=" ".join(lib.loadavg()))
    cursor = last_event_id(c)
    sampler = Sampler(app, os.path.join(OUT, f"pods-{cause}.jsonl"))
    sampler.start()
    try:
        dep, t0, way = deploy_under_fault(c, cause, declare, sampler)
        placed = wait_for(lambda: next((r for r in sampler.pods() if r["t"] >= t0 and r["pods"][0]["machine"]), None), t0 + 30)
        check(f"{cause}/D1: the digest reference is committed and the pod is placed within 30 s, with the cause present", placed is not None,
              way=way, placed_at_s=None if placed is None else round(placed["t_end"] - t0, 2), pod=None if placed is None else placed["pods"][0])
        if placed is None:
            return
        machine = placed["pods"][0]["machine"]
        sleep_until(t0 + ABSENT_S)
        t_off0 = time.time()
        if cause == "absent":
            rc, pushed = push_absent(app, digest)
            t_off1 = time.time()
            check("absent/T1: the push happens at least 300 s after the deploy was accepted and its digest is the one deployed",
                  rc == 0 and pushed == digest and t_off0 - t0 >= ABSENT_S, pushed=pushed, digest=digest, absent_s=round(t_off0 - t0, 2))
        else:
            fault(c, cause, False)
            t_off1 = time.time()
        observe(f"CAUSE_REMOVED_{cause}", start=iso(t_off0), end=iso(t_off1), seconds=round(t_off1 - t_off0, 3), present_for_s=round(t_off0 - t0, 2))
        t_ready = wait_for(lambda: ready_time(sampler, t_off1), t_off1 + 120)
        time.sleep(6)
        events = events_of(c, cursor, app)
    finally:
        sampler.stop()
    check_attempts(cause, app, machine, t0, t_ready or time.time())
    check_committed(cause, sampler, events, t0, t_off0, t_off1, t_ready)
    c.apps.remove(app)
    time.sleep(10)


def check_attempts(cause, app, machine, t0, t_until):
    """Attempt times from the registry's log and from dockerd's journal, the gaps, the one-source rule."""
    rows, text = registry_requests() if cause == "absent" else gate_requests()
    save(f"registry-{cause}.log", "".join(l + "\n" for l in text.splitlines() if f"/live/{app}/" in l))
    ip = live.ip_of(machine)
    machine_ips = {live.ip_of(m) for m in MACHINES}
    repo = [x for x in rows if x["uri"].startswith(f"/v2/live/{app}/") and x["ip"] in machine_ips]
    # A request made before the pod could be pulled for (the deploy call's own check) is not an attempt of the pod.
    before = [x for x in repo if x["start"] < t0]
    observe(f"REQUESTS_BEFORE_{cause}", n=len(before), requests=[{"t": iso(x["start"]), "ip": x["ip"], "method": x["method"], "status": x["status"]} for x in before][:12])
    since = [x for x in repo if x["start"] >= t0 and x["start"] <= t_until + 1]
    manifests = [x for x in since if "/manifests/" in x["uri"]]
    mine = [x for x in manifests if x["ip"] == ip]
    others = [x for x in since if x["ip"] != ip]
    groups = group(mine)
    ok_idx = next((i for i, g in enumerate(groups) if any(q["status"] == 200 for q in g["requests"])), None)
    attempts = groups if ok_idx is None else groups[:ok_idx]  # the attempts that failed
    success = None if ok_idx is None else groups[ok_idx]
    failed_requests = [q for g in attempts for q in g["requests"]]
    starts = [a["start"] for a in attempts]
    gaps = [b - a for a, b in zip(starts, starts[1:])]
    statuses = sorted({x["status"] for x in failed_requests})
    observe(f"ATTEMPTS_REGISTRY_{cause}", n=len(attempts), requests_per_attempt=[len(a["requests"]) for a in attempts], statuses=statuses,
            logins=sorted({x.get("login") for x in failed_requests if x.get("login")}),
            starts=[iso(s) for s in starts], gaps=[round(g, 3) for g in gaps],
            first_request_example={k: failed_requests[0][k] for k in ("method", "uri", "status", "ip")} if failed_requests else None)
    gap_to_success = None if success is None or not starts else success["start"] - starts[-1]
    observe(f"SUCCESS_ATTEMPT_{cause}", start=None if success is None else iso(success["start"]),
            gap_after_last_failed_s=None if gap_to_success is None else round(gap_to_success, 3),
            statuses=None if success is None else [x["status"] for x in success["requests"]])

    want = PULLS[cause]["status"]
    check(f"{cause}/A0: every manifest request while the cause was present was answered {want}", statuses == [want], statuses=statuses)
    check(f"{cause}/A1: at least {MIN_ATTEMPTS} attempts in 300 s", len(attempts) >= MIN_ATTEMPTS, attempts=len(attempts))
    first_ok = bool(gaps) and FIRST_RETRY[0] <= gaps[0] <= FIRST_RETRY[1]
    check(f"{cause}/A2: the first retry follows the first attempt after {FIRST_RETRY[0]} to {FIRST_RETRY[1]} s", first_ok, first_gap=None if not gaps else round(gaps[0], 3))
    check(f"{cause}/A3: every gap is its backoff (1, 2, 4, 8, 16, then 20 s) minus 0.1 s to plus 2 s", len(gaps) > 0 and not outside(gaps), outside=outside(gaps))
    every, bad = shrinks(gaps)
    check(f"{cause}/A4: gaps never shrink (strictly while doubling; within 2 s between two capped gaps)", len(gaps) > 0 and not bad, shrinks=every, bad=bad)
    maxgap = max(gaps + ([gap_to_success] if gap_to_success else [])) if gaps else None
    check(f"{cause}/A5: no gap exceeds {MAX_GAP_S} s, the gap to the attempt that succeeds included", maxgap is not None and maxgap <= MAX_GAP_S,
          max_gap_s=None if maxgap is None else round(maxgap, 3), gap_to_success=None if gap_to_success is None else round(gap_to_success, 3))
    check(f"{cause}/A6: the cap is reached (at least 3 gaps of 18 s or more)", sum(1 for g in gaps if g >= 18.0) >= 3, gaps_at_cap=sum(1 for g in gaps if g >= 18.0))
    check(f"{cause}/A7: no other machine asks the registry for the repository while the pod is retried", not others,
          other_requests=len(others), other_ips=sorted({x["ip"] for x in others}))

    # the docker daemon's journal on the pod's machine: the daemon's own pull calls
    pull = re.compile(rf"live(%2F|/){app}(&|$)")
    calls = [t for t, method, path in lib.docker_calls(machine, t0 - 0.05, t_until + 5) if method == "POST" and "images/create" in path and pull.search(path)]
    d_times = [g["start"] for g in group([{"start": t} for t in calls])]
    observe(f"ATTEMPTS_DOCKERD_{cause}", n=len(d_times), starts=[iso(t) for t in d_times], gaps=[round(b - a, 3) for a, b in zip(d_times, d_times[1:])])
    reg_all = starts + ([success["start"]] if success else [])
    diffs = [round(rs - ds, 3) for rs, ds in zip(reg_all, d_times)]
    check(f"{cause}/A8: dockerd's journal (POST /images/create) shows the same attempts, the successful one included: same count, each within 1 s of the registry's",
          len(d_times) == len(reg_all) and all(abs(x) <= 1.0 for x in diffs), n_registry=len(reg_all), n_dockerd=len(d_times),
          largest_lag_s=max((abs(x) for x in diffs), default=None))


def check_committed(cause, sampler, events, t0, t_off0, t_off1, t_ready):
    observe(f"EVENTS_{cause}", events=event_rows(events, t0))
    failed = [e for e in events if e["type"] == "pod.failed"]
    in_window = [e for e in failed if ts(e) < t_off0]
    check(f"{cause}/E1: exactly one pod.failed event while the cause was present, and none after", len(in_window) == 1 and len(failed) == 1,
          in_window=len(in_window), total=len(failed), first_failed_at_s=None if not failed else round(ts(failed[0]) - t0, 2))
    rows = sampler.pods()
    window = [x for x in rows if t0 <= x["t"] and x["t_end"] <= t_off0]
    first_failed = next((x for x in window if x["pods"][0]["state"] == "failed"), None)
    after_first = [x for x in window if first_failed and x["t"] >= first_failed["t"]]
    not_failed = [x for x in after_first if x["pods"][0]["state"] != "failed"]
    states = {}
    for x in window:
        states[x["pods"][0]["state"]] = states.get(x["pods"][0]["state"], 0) + 1
    messages = sorted({x["pods"][0]["message"] for x in after_first if x["pods"][0]["message"]})
    check(f"{cause}/P1: from the first failed sample until the cause goes every sample shows the pod failed, with a message",
          first_failed is not None and len(after_first) >= 250 and not not_failed and bool(messages),
          samples=len(after_first), not_failed=len(not_failed), states=states, messages=[m[:300] for m in messages][:4],
          first_failed_at_s=None if not first_failed else round(first_failed["t"] - t0, 2))
    # the same machine and the same allocation (the pod id carries the allocation), from its placement to Ready
    held = [x for x in rows if x["t"] >= t0 and x["t_end"] <= (t_ready or time.time())]
    placed_at = next((i for i, x in enumerate(held) if x["pods"][0]["machine"]), len(held))
    seen = sorted({(x["pods"][0]["id"], x["pods"][0]["machine"] or "", x["pods"][0]["generation"]) for x in held[placed_at:]})
    npods = sorted({len(x["pods"]) for x in held})
    check(f"{cause}/P2: one pod, one machine, one generation in every sample from the placement to Ready", len(seen) == 1 and npods == [1],
          distinct=seen, pods_per_sample=npods)
    ready_s = None if not t_ready else t_ready - t_off1
    check(f"{cause}/L1: Ready within {READY_BOUND_S:.0f} s of the cause being removed, no operator action", ready_s is not None and ready_s <= READY_BOUND_S,
          ready_after_s=None if ready_s is None else round(ready_s, 2))
    observe(f"DEPLOYMENT_{cause}", changes=sampler.deployment_changes(t0))


# ---- the process that exits at start ----------------------------------------------------------------------

CRASH_CMD = f"mkdir -p /www; echo ok > /www/health; wget -q -T 3 -O- {FLAG_URL} 2>/dev/null | grep -qx ok || exit 1; exec httpd -f -p 8080 -h /www"


def flag(present):
    subprocess.run(["docker", "exec", FLAG_CTR, "sh", "-c", "echo ok > /srv/go" if present else "rm -f /srv/go"], check=True, capture_output=True)


def failed_transitions(rows):
    """How often the samples go from another state into ``failed``."""
    states = [r["pods"][0]["state"] for r in rows]
    return sum(1 for i, s in enumerate(states) if s == "failed" and (i == 0 or states[i - 1] != "failed"))


def run_exit(c):
    from nabedra_container_apps import App
    app = App(APPX, image=f"{REG}/live/busybox:stable", port=8080, health="/health", scale=1, command=["sh", "-c", CRASH_CMD],
              reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="3s")
    cursor = last_event_id(c)
    sampler = Sampler(APPX, os.path.join(OUT, "pods-exit.jsonl"))
    sampler.start()
    try:
        flag(False)
        t0 = time.time()
        sampler.deployment = c.deploy(app)
        observe("DEPLOY_exit", id=sampler.deployment.id, action=sampler.deployment.action, t=iso(t0), uptime=" ".join(lib.loadavg()))
        sleep_until(t0 + CRASH_S)
        t_flag = time.time()
        flag(True)
        observe("CAUSE_REMOVED_exit", t=iso(t_flag), after_deploy_s=round(t_flag - t0, 1))
        t_ready = wait_for(lambda: ready_time(sampler, t_flag), t_flag + 90)
        time.sleep(15)  # the pod is ready longer than the 10 s that settle a rollout
        first_events = events_of(c, cursor, APPX)
        # The second transition: the cause comes back and the running container is killed once.
        starts = [d for d in read_docker_events(f"{APPX}/") if d["action"] == "start"]
        t_kill = None
        if t_ready and starts:
            flag(False)
            t_kill = time.time()
            live.mx(starts[-1]["machine"], "docker", "kill", starts[-1]["id"])
            observe("SECOND_TRANSITION", t=iso(t_kill), machine=starts[-1]["machine"])
            time.sleep(45)
        events = events_of(c, cursor, APPX)
    finally:
        sampler.stop()
    check_exit(sampler, events, first_events, t0, t_flag, t_ready, t_kill)
    c.apps.remove(APPX)
    time.sleep(10)


def check_exit(sampler, events, first_events, t0, t_flag, t_ready, t_kill):
    dock = read_docker_events(f"{APPX}/")
    until = t_ready or time.time()
    starts = [d for d in dock if d["action"] == "start"]
    dies = [d for d in dock if d["action"] == "die"]
    creates = [d for d in dock if d["action"] == "create"]
    pairs = []  # (exit, the start that follows it)
    for die in [d for d in dies if d["t"] < until]:
        nxt = next((s for s in starts if s["t"] > die["t"]), None)
        if nxt:
            pairs.append((die, nxt))
    gaps = [s["t"] - d["t"] for d, s in pairs]
    lifetimes = [round(die["t"] - max(s["t"] for s in starts if s["t"] < die["t"]), 3) for die, _ in pairs]
    observe("EXITS", creates=len(creates), starts=len([s for s in starts if s["t"] < until]), exits=len(pairs),
            exit_codes=sorted({d["exit"] for d, _ in pairs}), machines=sorted({s["machine"] for s in starts}),
            containers=len({s["id"] for s in starts}), start_times=[iso(s["t"]) for s in starts], exit_times=[iso(d["t"]) for d in dies],
            gaps_exit_to_start_s=[round(g, 3) for g in gaps], run_lengths_s=lifetimes,
            gaps_start_to_start_s=[round(b["t"] - a["t"], 3) for a, b in zip(starts, starts[1:]) if b["t"] <= until + 1])

    rows = sampler.pods()
    ids = sorted({(r["pods"][0]["id"], r["pods"][0]["machine"] or "", r["pods"][0]["generation"]) for r in rows if r["pods"][0]["machine"]})
    check("exit/X0: one pod, one machine, one generation, one container throughout, each exit with code 1 before the cause goes",
          len(ids) == 1 and len({s["id"] for s in starts}) == 1 and {d["exit"] for d, _ in pairs} == {"1"},
          pods=ids, containers=len({s["id"] for s in starts}), exit_codes=sorted({d["exit"] for d, _ in pairs}))
    first_ok = bool(gaps) and FIRST_RETRY[0] <= gaps[0] <= FIRST_RETRY[1]
    check(f"exit/X2: the first restart follows the first exit after {FIRST_RETRY[0]} to {FIRST_RETRY[1]} s", first_ok, first_gap=None if not gaps else round(gaps[0], 3))
    check("exit/X3: every gap from an exit to the next start is its backoff (1, 2, 4, 8, 16, then 20 s) minus 0.1 s to plus 2 s",
          len(gaps) > 0 and not outside(gaps), outside=outside(gaps))
    every, bad = shrinks(gaps)
    check("exit/X4: gaps never shrink (strictly while doubling; within 2 s between two capped gaps)", len(gaps) > 0 and not bad, shrinks=every, bad=bad)
    check(f"exit/X5: no gap exceeds {MAX_GAP_S} s, the gap to the start that stays up included", bool(gaps) and max(gaps) <= MAX_GAP_S,
          max_gap_s=None if not gaps else round(max(gaps), 3))
    check("exit/X6: the cap is reached (at least 3 gaps of 18 s or more)", sum(1 for g in gaps if g >= 18.0) >= 3, gaps_at_cap=sum(1 for g in gaps if g >= 18.0))

    observe("EVENTS_exit", events=event_rows(events, t0))
    failed_first = [e for e in first_events if e["type"] == "pod.failed"]
    window = [r for r in rows if t0 <= r["t"] and r["t_end"] <= t_flag]
    first_failed = next((r for r in window if r["pods"][0]["state"] == "failed"), None)
    after_first = [r for r in window if first_failed and r["t"] >= first_failed["t"]]
    not_failed = [r for r in after_first if r["pods"][0]["state"] != "failed"]
    states = {}
    for r in window:
        states[r["pods"][0]["state"]] = states.get(r["pods"][0]["state"], 0) + 1
    check("exit/X7: from the first failed sample until the cause goes the pod shows failed, and exactly one pod.failed is committed for that transition",
          len(failed_first) == 1 and first_failed is not None and not not_failed,
          pod_failed_events=len(failed_first), exits=len(pairs), states=states, not_failed_after_first=len(not_failed),
          first_failed_at_s=None if not first_failed else round(first_failed["t"] - t0, 2))
    ready_s = None if not t_ready else t_ready - t_flag
    check(f"exit/X8: Ready within {READY_BOUND_S:.0f} s of the cause being removed, no operator action", ready_s is not None and ready_s <= READY_BOUND_S,
          ready_after_s=None if ready_s is None else round(ready_s, 2))
    failed_all = [e for e in events if e["type"] == "pod.failed"]
    again = [r for r in rows if t_kill and r["t"] >= t_kill]
    again_dies = [d for d in dies if t_kill and d["t"] >= t_kill]
    check("exit/X9: a second transition into failed commits exactly one more pod.failed, over several exits",
          t_kill is not None and len(failed_all) == 2 and len(again_dies) >= 2,
          pod_failed_events_total=len(failed_all), exits_after_kill=len(again_dies), transitions_in_samples=failed_transitions(rows),
          failed_samples_after_kill=sum(1 for r in again if r["pods"][0]["state"] == "failed"), samples_after_kill=len(again))
    observe("DEPLOYMENT_exit", changes=sampler.deployment_changes(t0))


# ---- main -------------------------------------------------------------------------------------------------

def main():
    lib.log("START", {"mode": MODE, "causes": CAUSES, "uptime": " ".join(lib.loadavg())})
    observe("BINARY", version=live.mx("m1", "nca", "--version").strip(), sha256_on_m1=live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0],
            daemon_binary_on_host=os.environ.get("NCA_BIN_USED", ""))
    cfg_results, installed = configure()
    c = lib.cluster("m1")
    handles = start_docker_events()
    try:
        for cause in CAUSES:
            run_exit(c) if cause == "exit" else run_pull(c, cause)
            observe("LOAD", after=cause, load=lib.loadavg())
    finally:
        stop_docker_events(handles)
        save("config-results.json", json.dumps({"set": cfg_results, "installed": installed}, indent=1, default=str))
        for m in MACHINES:
            save(f"journal-{m}.log", lib.sh(m, "journalctl -u nca --no-pager -o short-iso-precise", timeout=120, check=False))
    lib.log("END", {"fails": fails, "mode": MODE})
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
