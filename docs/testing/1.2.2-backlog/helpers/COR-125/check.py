#!/usr/bin/env python3
"""COR-125 on a live cluster: the cluster status equals committed state.

Runs on the WSL host. ``run-live.sh`` makes the cluster (five machines, one join at a time) and calls this
script with the step to observe. Standard library plus the SDK of this clone (PYTHONPATH).

Machines: m1 (init), m2, m4 and m5 controllers, m3 worker. With four controllers the Raft group has three voters
and one standby (m5), so a controller that is not a voter answers too.

Ten steps, each followed by "no write is in flight" and a read through every machine:
  1 init of m1   2 join m2 (controller)   3 join m3 (worker)   4 join m4 (controller)   5 join m5 (controller)
  6 deploy: app ``a`` (3 pods that run) and app ``p`` (2 pods that cannot be placed: they require a label no machine
    has), one SDK batch     7 scale ``a`` up to 5 (SDK)     8 scale ``a`` down to 2 (SDK)
  9 remove ``a`` (CLI ``nca app remove``; ``p`` and its 2 pending pods stay)     10 the leave of the worker m3 (CLI)
  11 (after the ten) the quorum is lost and comes back: the two voters that do not lead (m2 and m4) are stopped one
    after the other, the survivors (the leader and the standby m5) are polled every 20 ms, the voters are started, read.

Second attempt (on the release that carries the leader's quorum flag in every append): besides the steps above,
  - every controller's ``quorum_available`` is polled every 250 ms from step 1 to the end of step 10, and during an
    idle window of 180 s after step 5 (``watch``): any answer that says false is a failure and is listed;
  - step 11 measures when the survivors turn false (and true again): the leader's first false answer at most one
    lease (2 s) after the second voter is gone, the standby's at most one heartbeat (250 ms) plus delivery after the
    leader's, none turns true again while the voters are down; while only one voter is down both stay true.

"No write is in flight" (fixed before the run): the signature (event head, every controller's full status answer,
every machine's id/state, every pod's id/state/machine) is identical in 10 consecutive samples one second apart, every
pod is ``ready`` or ``pending``, every machine ``active``. The signature is taken again after the reads of the step;
if it changed, the step is read again (at most 3 times).

Compared at every step on every controller (voter or standby), through three forms (raw HTTPS, the SDK
``cluster.status()``, the CLI ``nca cluster status`` on the machine): ``revision`` equals the revision the newest
committing call returned (0 before the first); ``voter_ids`` equals the machines whose own ``nca status`` says role
``voter``; ``machine_count``, ``app_count``, ``pod_count`` equal the lengths of the machine, app and pod lists read with
page size 2 and every ``next_page_token`` followed (and the SDK lists' lengths); ``leader_id`` equals the machine whose
own status names itself leader; ``quorum_available`` is true; all controllers and all three forms give equal answers.
A worker's TLS listener answers 403 ``forbidden`` (raw HTTPS, certificate not verified because a worker's certificate comes
from the worker CA; what the SDK does against it is recorded, not judged). Usage: check.py OUT_DIR STEP...   (see run-live.sh)
"""
import hashlib
import http.client
import json
import os
import gzip
import ssl
import subprocess
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

import nabedra_container_apps as nca  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

OUT = sys.argv[1]
MACHINES = ["m1", "m2", "m3", "m4", "m5"]
WORKERS = {"m3"}
IMG = f"{live.SUBNET}.29:5000/live/busybox:stable"
LOOP = 'trap "exit 0" TERM; while :; do sleep 1 & wait $!; done'
QUIET_SAMPLES = 10
PAGE = 2
T0 = time.monotonic()
LOG = []
FAILS = []
CHECKS = [0]
HEAD = [0]
STATE = {"revision": 0, "apps": {}, "enrolled": [], "left": []}
PHASE = ["start"]
LEASE_S = 2.0        # one leader lease (election_timeout_max)
HEARTBEAT_S = 0.25   # raft_heartbeat
POLL_SLACK_S = 0.1   # resolution of a 20 ms poll with a kept-alive connection, declared before the run


def say(msg):
    print(f"[{time.monotonic() - T0:7.1f}s] {msg}", flush=True)


def rec(kind, **data):
    LOG.append({"kind": kind, "t": round(time.monotonic() - T0, 1), "wall": round(time.time(), 3), **data})


def load():
    return open("/proc/loadavg").read().split()[:3]


def judge(step, ok, what):
    CHECKS[0] += 1
    if not ok:
        FAILS.append(f"{step}: {what}")
        rec("FAIL", step=step, what=what)
        say(f"FAIL {step}: {what}")


# ------------------------------------------------------------------------------------------------ raw HTTPS

_CTX = {}


def raw(machine, method, path, timeout=15, verify=True):
    """(status, parsed JSON or None) of one request to a machine's TLS listener. The key is never printed.
    ``verify=False`` is for a worker only: its listener's certificate is issued by the worker CA, not the cluster CA
    (SEC-037), so it cannot be verified against the cluster CA in the API key."""
    if verify:
        if "ctx" not in _CTX:
            _CTX["ctx"] = ssl.create_default_context(cadata=live.ca_pem())
        ctx = _CTX["ctx"]
    else:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=ctx, timeout=timeout)
    try:
        conn.request(method, path, headers={"Authorization": f"Bearer {live.api_key()}", "X-NCA-API-Version": "3",
                                            "Accept": "application/json"})
        r = conn.getresponse()
        body = r.read()
        try:
            return r.status, json.loads(body) if body else None
        except ValueError:
            return r.status, body.decode("utf-8", "replace")[:200]
    finally:
        conn.close()


def paged(machine, path):
    """Every item of a list, PAGE items per request, each next_page_token followed. Returns (items, requests)."""
    items, token, calls = [], None, 0
    while True:
        q = f"{path}?limit={PAGE}" + (f"&page_token={token}" if token else "")
        status, body = raw(machine, "GET", q)
        calls += 1
        if status != 200:
            raise RuntimeError(f"{machine} GET {q}: {status} {str(body)[:120]}")
        items += body["items"]
        token = body.get("next_page_token")
        if not token:
            return items, calls
        if calls > 5000:
            raise RuntimeError("paging does not end")


_SDK = {}


def sdk(machine):
    if machine not in _SDK:
        _SDK[machine] = Cluster(f"https://{live.ip_of(machine)}:7400", api_key=live.api_key(), timeout="15s")
    return _SDK[machine]


def cli_json(machine, *args, timeout=60):
    r = subprocess.run(["docker", "exec", "-i", live.container(machine), "nca", "--json", *args],
                       capture_output=True, text=True, timeout=timeout)
    try:
        body = json.loads(r.stdout) if r.stdout.strip() else None
    except ValueError:
        body = r.stdout[:300]
    return r.returncode, body, r.stderr.strip()[:300]


def idstr(v):
    return v if isinstance(v, str) else json.dumps(v)


# ------------------------------------------------------------------------------------------------ the pollers

class Poller(threading.Thread):
    """Reads ``GET /v3/cluster/status`` of one controller again and again over one kept-alive connection and keeps
    the ``quorum_available`` of every answer. ``samples`` (``keep_all``) hold (send, recv, value) with the monotonic
    clock; ``events`` hold every answer that said false and every failure to answer, with the phase it happened in."""

    def __init__(self, machine, interval, keep_all=False):
        super().__init__(daemon=True)
        self.machine, self.interval, self.keep_all = machine, interval, keep_all
        self.halt = threading.Event()
        self.ctx = ssl.create_default_context(cadata=live.ca_pem())
        self.key = live.api_key()
        self.conn = None
        self.polls = {}      # phase -> [answers, false, failures]
        self.events = []
        self.samples = []
        self.rtt_max = 0.0

    def run(self):
        while not self.halt.is_set():
            t0 = time.monotonic()
            phase = PHASE[0]
            value, body = None, None
            try:
                if self.conn is None:
                    self.conn = http.client.HTTPSConnection(live.ip_of(self.machine), live.ADMIN_PORT, context=self.ctx, timeout=5)
                self.conn.request("GET", "/v3/cluster/status", headers={
                    "Authorization": f"Bearer {self.key}", "X-NCA-API-Version": "3", "Accept": "application/json"})
                r = self.conn.getresponse()
                raw_body = r.read()
                if r.status == 200:
                    body = json.loads(raw_body)
                    value = body["quorum_available"]
                else:
                    body = f"HTTP {r.status}"
                    self.conn.close()
                    self.conn = None
            except Exception as e:  # noqa: BLE001
                body = f"{type(e).__name__}: {str(e)[:100]}"
                if self.conn is not None:
                    self.conn.close()
                self.conn = None
            t1 = time.monotonic()
            self.rtt_max = max(self.rtt_max, t1 - t0)
            c = self.polls.setdefault(phase, [0, 0, 0])
            if value is None:
                c[2] += 1
                self.events.append({"t": round(t0 - T0, 3), "phase": phase, "kind": "no answer", "body": body})
            else:
                c[0] += 1
                if value is not True:
                    c[1] += 1
                    self.events.append({"t": round(t0 - T0, 3), "phase": phase, "kind": "false", "body": body})
            if self.keep_all:
                self.samples.append((t0, t1, value))
            self.halt.wait(max(0.0, self.interval - (time.monotonic() - t0)))
        if self.conn is not None:
            self.conn.close()


WATCH = {}


def phase(label):
    PHASE[0] = label


def sync_watch():
    """A poller (250 ms) for every controller that is enrolled and has none yet."""
    for m in controllers():
        if m not in WATCH:
            WATCH[m] = Poller(m, 0.25)
            WATCH[m].start()


def stop_watch(step):
    """Stops the pollers, judges that no controller said false and every poll was answered, returns the summary."""
    for p in WATCH.values():
        p.halt.set()
    for p in WATCH.values():
        p.join(10)
    summary = {}
    for m, p in sorted(WATCH.items()):
        answers = sum(c[0] for c in p.polls.values())
        false = sum(c[1] for c in p.polls.values())
        failed = sum(c[2] for c in p.polls.values())
        summary[m] = {"answers": answers, "false": false, "no_answer": failed, "per_phase": p.polls,
                      "rtt_max_s": round(p.rtt_max, 3), "events": p.events[:50]}
        judge(step, false == 0, f"{m}: quorum_available was false in {false} of {answers} answers (first: {p.events[:3]})")
        judge(step, failed == 0, f"{m}: {failed} polls without an answer (first: {p.events[:3]})")
    rec("watch", summary=summary)
    for m, s in summary.items():
        say(f"watch {m}: {s['answers']} answers, {s['false']} false, {s['no_answer']} without answer, slowest {s['rtt_max_s']} s")
    WATCH.clear()
    return summary


# ------------------------------------------------------------------------------------------------ the signature

def controllers():
    return [m for m in STATE["enrolled"] if m not in WORKERS]


def signature():
    """What changes when anything commits, read through the controllers and the lists."""
    sig = {}
    for m in controllers():
        status, body = raw(m, "GET", "/v3/cluster/status")
        sig[f"status-{m}"] = body if status == 200 else f"HTTP {status}"
    m0 = controllers()[0]
    sig["machines"] = sorted((x["id"], x["state"]) for x in paged(m0, "/v3/machines")[0])
    pods = []
    apps = paged(m0, "/v3/apps")[0]
    for a in apps:
        for p in paged(m0, f"/v3/apps/{a['id']}/pods")[0]:
            pods.append((p["id"], p["state"], p.get("machine_id")))
    sig["pods"] = sorted(pods)
    sig["apps"] = sorted(a["id"] for a in apps)
    head = HEAD[0]
    while True:
        status, ev = raw(m0, "GET", f"/v3/events?cursor={head}&limit=500")
        items = ev["items"] if status == 200 else []
        if items:
            head = items[-1]["id"]
        if len(items) < 500:
            break
    HEAD[0] = head
    sig["event_head"] = head
    return sig


def digest(sig):
    return hashlib.sha256(json.dumps(sig, sort_keys=True, default=str).encode()).hexdigest()[:16]


def settle(step, timeout=240):
    start = time.monotonic()
    same, last = 0, None
    while True:
        try:
            sig = signature()
        except Exception as e:  # a machine still starting
            same, last = 0, None
            if time.monotonic() - start > timeout:
                judge(step, False, f"no quiet window after {timeout} s: {e}")
                return None, None
            time.sleep(1)
            continue
        transient = [p for p in sig["pods"] if p[1] not in ("ready", "pending")]
        inactive = [m for m in sig["machines"] if m[1] != "active"]
        d = digest(sig)
        if d == last and not transient and not inactive:
            same += 1
        else:
            same, last = 1 if (not transient and not inactive) else 0, d
        if same >= QUIET_SAMPLES:
            return sig, round(time.monotonic() - start, 1)
        if time.monotonic() - start > timeout:
            judge(step, False, f"a write is still in flight after {timeout} s: transient pods {transient}, "
                               f"machines not active {inactive}, signature {d}")
            return sig, round(time.monotonic() - start, 1)
        time.sleep(1)


# ------------------------------------------------------------------------------------------------ one step

def status_dict(s):
    return {"id": s.id, "name": s.name, "revision": s.revision, "leader_id": s.leader_id, "voter_ids": list(s.voter_ids),
            "quorum_available": s.quorum_available, "machine_count": s.machine_count, "app_count": s.app_count,
            "pod_count": s.pod_count}


def read_all(step):
    out = {"own": {}, "answers": {}, "workers": {}}
    for m in STATE["enrolled"]:
        rc, body, err = cli_json(m, "status")
        local = (body or {}).get("local") if isinstance(body, dict) else None
        out["own"][m] = {"rc": rc, "local": local, "err": err}
    for m in STATE["enrolled"]:
        role = (out["own"][m]["local"] or {}).get("role")
        if m in WORKERS:
            st, body = raw(m, "GET", "/v3/cluster/status", verify=False)
            try:
                sdk(m).status()
                sdk_res = "answered"
            except Exception as e:  # noqa: BLE001
                sdk_res = f"{type(e).__name__}"
            out["workers"][m] = {"role": role, "raw_status": st, "raw_code": (body or {}).get("error", {}).get("code")
                                 if isinstance(body, dict) else None, "sdk": sdk_res}
            continue
        st, body = raw(m, "GET", "/v3/cluster/status")
        sdk_status = status_dict(sdk(m).status())
        rc, cli_body, err = cli_json(m, "cluster", "status")
        machines, c1 = paged(m, "/v3/machines")
        apps, c2 = paged(m, "/v3/apps")
        pods, calls, per_app = 0, c1 + c2, {}
        for a in apps:
            p, c = paged(m, f"/v3/apps/{a['id']}/pods")
            pods += len(p)
            calls += c
            per_app[a["id"]] = len(p)
        c = sdk(m)
        sdk_lists = {"machines": len(c.machines.list()), "apps": len(c.apps.list()),
                     "pods": sum(len(c.apps.pods(a["id"])) for a in apps)}
        out["answers"][m] = {"role": role, "raw": body if st == 200 else None, "raw_http": st, "sdk": sdk_status,
                             "cli": cli_body if rc == 0 else None, "cli_err": err,
                             "listed": {"machines": len(machines), "apps": len(apps), "pods": pods, "per_app": per_app,
                                        "page_requests": calls}, "sdk_lists": sdk_lists}
    return out


def observe(step, expect_machines):
    sig, waited = settle(step)
    for attempt in (1, 2, 3):
        t = time.monotonic()
        res = read_all(step)
        sig2 = signature()
        moved = sig is not None and digest(sig) != digest(sig2)
        if not moved or attempt == 3:
            break
        say(f"{step}: the signature moved during the reads, reading again")
        sig, _ = settle(step)
    if moved:
        judge(step, False, "the signature moved during the reads of the third attempt")
    own = res["own"]
    STATE["roles"] = {m: (o["local"] or {}).get("role") for m, o in own.items()}
    voters = {m: idstr(o["local"]["machine"]) for m, o in own.items() if o["local"] and o["local"].get("role") == "voter"}
    selfleaders = [m for m, o in own.items() if o["local"] and o["local"].get("role") == "voter"
                   and o["local"].get("leader") == o["local"].get("machine")]
    judge(step, len(selfleaders) == 1, f"machines naming themselves leader: {selfleaders}")
    leader_id = idstr(own[selfleaders[0]]["local"]["machine"]) if selfleaders else None
    STATE["leader_machine"] = selfleaders[0] if selfleaders else None
    for m, o in own.items():
        if o["local"] and o["local"].get("role") == "voter":
            judge(step, idstr(o["local"].get("leader")) == leader_id, f"{m} own status names leader {o['local'].get('leader')}, expected {leader_id}")
    want_voters = 3 if len(controllers()) >= 3 else 1
    judge(step, len(voters) == want_voters, f"EXTRA voters by design {want_voters}, own status says {sorted(voters)}")
    first = None
    for m, a in res["answers"].items():
        who = f"{m} ({a['role']})"
        raw_s = a["raw"]
        if raw_s is None:
            judge(step, False, f"{who}: raw status HTTP {a['raw_http']}")
            continue
        judge(step, raw_s["revision"] == STATE["revision"], f"{who}: revision {raw_s['revision']}, newest committing call returned {STATE['revision']}")
        judge(step, set(raw_s["voter_ids"]) == set(voters.values()) and raw_s["voter_ids"] == sorted(raw_s["voter_ids"]),
              f"{who}: voter_ids {raw_s['voter_ids']}, the voters' own status {sorted(voters.values())}")
        l = a["listed"]
        judge(step, raw_s["machine_count"] == l["machines"], f"{who}: machine_count {raw_s['machine_count']}, {l['machines']} machines listed")
        judge(step, raw_s["app_count"] == l["apps"], f"{who}: app_count {raw_s['app_count']}, {l['apps']} apps listed")
        judge(step, raw_s["pod_count"] == l["pods"], f"{who}: pod_count {raw_s['pod_count']}, {l['pods']} pods listed {l['per_app']}")
        judge(step, raw_s["leader_id"] == leader_id, f"{who}: leader_id {raw_s['leader_id']}, the machine naming itself leader is {leader_id}")
        judge(step, raw_s["quorum_available"] is True, f"{who}: quorum_available {raw_s['quorum_available']}")
        judge(step, a["sdk"] == raw_s, f"{who}: SDK status {a['sdk']} differs from raw {raw_s}")
        judge(step, a["cli"] == raw_s, f"{who}: CLI status {a['cli']} differs from raw {raw_s} ({a['cli_err']})")
        sl = a["sdk_lists"]
        judge(step, (sl["machines"], sl["apps"], sl["pods"]) == (l["machines"], l["apps"], l["pods"]), f"{who}: SDK list lengths {sl} differ from paged lists {l}")
        if first is None:
            first = (m, raw_s)
        else:
            judge(step, raw_s == first[1], f"{who}: answer {raw_s} differs from {first[0]}'s {first[1]}")
        wanted_pods = sum(v[0] + v[1] for v in STATE["apps"].values())
        judge(step, raw_s["machine_count"] == expect_machines, f"EXTRA {who}: machine_count {raw_s['machine_count']}, {expect_machines} machines enrolled")
        judge(step, raw_s["app_count"] == len(STATE["apps"]), f"EXTRA {who}: app_count {raw_s['app_count']}, {len(STATE['apps'])} deployed")
        judge(step, raw_s["pod_count"] == wanted_pods, f"EXTRA {who}: pod_count {raw_s['pod_count']}, {wanted_pods} wanted")
    for m, w in res["workers"].items():
        judge(step, w["raw_status"] == 403 and w["raw_code"] == "forbidden", f"worker {m}: raw status HTTP {w['raw_status']} code {w['raw_code']}")
    judge(step, set(res["answers"]) == set(controllers()), f"controllers read {sorted(res['answers'])}, enrolled {controllers()}")
    rec("step", step=step, expected_revision=STATE["revision"], quiet_wait_s=waited, uptime=load(),
        signature=digest(sig2), result=res)
    say(f"{step}: revision {STATE['revision']} read through {sorted(res['answers'])} and workers {sorted(res['workers'])}; "
        f"quiet after {waited} s; load {load()}")


# ------------------------------------------------------------------------------------------------ the steps

def sh(*cmd, **kw):
    r = subprocess.run(list(cmd), capture_output=True, text=True, **kw)
    if r.returncode:
        raise RuntimeError(f"{cmd[:3]} exited {r.returncode}: {r.stderr[-300:]}")
    return r.stdout


def app(id, scale, requires=None):
    return App(id, image=IMG, port=None, command=["sh", "-c", LOOP], reserved_cpu=0.1, reserved_memory="32Mi",
               scale=scale, requires=requires)


def wait_pods(step, want):
    """want: app -> (ready, pending). Waits until the pod lists show exactly that."""
    deadline = time.monotonic() + 240
    while time.monotonic() < deadline:
        try:
            ok = True
            for a, (r, p) in want.items():
                pods = sdk("m1").apps.pods(a)
                ok &= len(pods) == r + p and sum(x.state == "ready" for x in pods) == r and sum(x.state == "pending" for x in pods) == p
            if ok:
                return
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
    judge(step, False, f"pods not as deployed after 240 s: {want}")


LIVE5 = os.path.join(HERE, "live5.sh")
JOINS = [("m2", "m1", "controller", ["--ingress"]), ("m3", "m2", "worker", []),
         ("m4", "m2", "controller", []), ("m5", "m2", "controller", [])]


def main():
    rec("start", uptime=load(), sdk=nca.__file__)
    # 1. init
    phase("1 init of m1")
    sh("bash", LIVE5, "init")
    STATE["enrolled"] = ["m1"]
    sync_watch()
    observe("1 init of m1", 1)
    # 2-5. joins
    for n, (m, peer, role, flags) in enumerate(JOINS, start=2):
        say(f"join {m} as {role} through {peer}")
        phase(f"{n} join of {m} ({role})")
        sh("bash", LIVE5, "join", m, peer, role, *flags)
        STATE["enrolled"].append(m)
        live.wait_until(f"{m} active", lambda: len(live.cli("m1", "machines")["items"]) == n
                        and all(x["state"] == "active" for x in live.cli("m1", "machines")["items"]), 180, every=2)
        sync_watch()
        observe(f"{n} join of {m} ({role})", n)
    # idle window: nothing writes, every controller is polled every 250 ms
    phase("idle 180 s after step 5")
    say("idle window of 180 s")
    time.sleep(180)
    # 6. deploy
    phase("6 deploy")
    dep = sdk("m2").deploy(app("a", 3), app("p", 2, {"gpu": "yes"}))
    STATE["revision"] = dep.revision
    rec("write", call="SDK deploy a=3 p=2 via m2", revision=dep.revision, action=dep.action, deployment_kind=dep.kind)
    STATE["apps"] = {"a": (3, 0), "p": (0, 2)}
    wait_pods("6 deploy", STATE["apps"])
    observe("6 deploy (a=3 running, p=2 pending)", 5)
    # 7. scale up
    phase("7 scale up")
    dep = sdk("m4").deploy(app("a", 5))
    STATE["revision"] = dep.revision
    rec("write", call="SDK deploy a=5 via m4", revision=dep.revision, action=dep.action)
    STATE["apps"]["a"] = (5, 0)
    wait_pods("7 scale up", STATE["apps"])
    observe("7 scale up a to 5", 5)
    # 8. scale down
    phase("8 scale down")
    dep = sdk("m5").deploy(app("a", 2))
    STATE["revision"] = dep.revision
    rec("write", call="SDK deploy a=2 via m5", revision=dep.revision, action=dep.action)
    STATE["apps"]["a"] = (2, 0)
    wait_pods("8 scale down", STATE["apps"])
    observe("8 scale down a to 2", 5)
    # 9. remove
    phase("9 remove")
    rc, body, err = cli_json("m1", "app", "remove", "a")
    rec("write", call="CLI app remove a on m1", rc=rc, body=body, err=err)
    judge("9 remove", rc == 0 and isinstance(body, dict) and "revision" in body, f"nca app remove: rc {rc} body {body} {err}")
    STATE["revision"] = body["revision"]
    del STATE["apps"]["a"]
    wait_pods("9 remove", STATE["apps"])
    observe("9 remove app a (p stays, 2 pending pods)", 5)
    # 10. leave of a non-voter
    phase("10 leave")
    rc, body, err = cli_json("m3", "machine", "leave")
    rec("write", call="CLI machine leave on m3", rc=rc, body=body, err=err)
    judge("10 leave", rc == 0, f"nca machine leave on m3: rc {rc} {err}")
    try:
        live.wait_until("m3 no longer initialised", lambda: cli_json("m3", "status")[1]["local"].get("initialised") is False, 120, every=2)
    except TimeoutError as e:
        rec("note", what=str(e))
    STATE["enrolled"].remove("m3")
    STATE["left"].append("m3")
    WORKERS.discard("m3")
    try:
        live.wait_until("4 machines", lambda: len(live.cli("m1", "machines")["items"]) == 4, 120, every=2)
    except TimeoutError as e:
        rec("note", what=str(e), machines=live.cli("m1", "machines"))
    observe("10 leave of the worker m3", 4)
    stop_watch("watch: steps 1 to 10 and the idle window")
    quorum()
    with open(os.path.join(OUT, "results.json"), "w") as f:
        json.dump({"log": LOG, "checks": CHECKS[0], "failures": FAILS}, f, indent=1, default=str)
    say(f"{CHECKS[0]} checks, {len(FAILS)} failed")
    print("RESULT", json.dumps({"checks": CHECKS[0], "failures": len(FAILS)}))
    for f in FAILS:
        print("FAILED", f)
    sys.exit(1 if FAILS else 0)


def flip(samples, after, value):
    """The first sample sent at or after ``after`` whose value is ``value``, and the last sample before it."""
    prev = None
    for s in samples:
        if s[0] < after:
            continue
        if s[2] is value:
            return s, prev
        prev = s
    return None, prev


def quorum():
    """The last step. The two voters that do not lead are stopped one after the other; the survivors (the leader and
    the standby) are polled every 20 ms. One voter down: the quorum is still reachable, both must stay true. Two
    down: the leader's first false answer is at most one lease after the second voter is gone, the standby's at most
    one heartbeat plus delivery after the leader's, and neither turns true again while the voters are down. The voters
    are started and both turn true again."""
    step = "11 quorum lost and back"
    roles = STATE["roles"]
    leader = STATE.get("leader_machine")
    voters = sorted(m for m, r in roles.items() if r == "voter")
    standby = sorted(m for m, r in roles.items() if r == "standby")
    judge(step, leader in voters and len(standby) >= 1, f"leader {leader}, voters {voters}, standby {standby}")
    survivors = [leader] + standby[:1]  # the leader and the standby
    stop = [v for v in voters if v != leader]
    rec("quorum-plan", roles=roles, survivors=survivors, stop=stop, uptime=load())
    phase("11 quorum")
    pol = {m: Poller(m, 0.02, keep_all=True) for m in survivors}
    for p in pol.values():
        p.start()
    time.sleep(3)
    now = time.monotonic
    # one voter down: leader and one voter of three are a quorum
    ta0 = now()
    live.mx(stop[0], "systemctl", "stop", "nca")
    ta1 = now()
    time.sleep(6)
    # the second voter down: no quorum
    tb0 = now()
    live.mx(stop[1], "systemctl", "stop", "nca")
    tb1 = now()
    say(f"voters {stop[0]} stopped at +{ta0 - T0:.1f}..{ta1 - T0:.1f} s, {stop[1]} at +{tb0 - T0:.1f}..{tb1 - T0:.1f} s")
    deadline = tb1 + 90
    while now() < deadline and not all(flip(list(p.samples), tb0, False)[0] for p in pol.values()):
        time.sleep(0.1)
    while now() < tb1 + 12:  # hold: the answers must stay false
        time.sleep(0.1)
    tsnap = now()
    snap = {m: list(p.samples) for m, p in pol.items()}
    # one voter down
    for m, s in snap.items():
        window = [x for x in s if ta1 <= x[0] < tb0]
        bad = [x for x in window if x[2] is not True]
        rec("quorum-one-down", machine=m, polls=len(window), not_true=len(bad))
        judge(step, len(window) > 0 and not bad, f"{m}: with one voter of three stopped {len(bad)} of {len(window)} polls were not true")
    # the flip of each survivor
    result = {}
    for m, s in snap.items():
        ff, last_true = flip(s, tb0, False)
        result[m] = {"first_false_send_after_second_stop_end": round(ff[0] - tb1, 3) if ff else None,
                     "first_false_recv_after_second_stop_end": round(ff[1] - tb1, 3) if ff else None,
                     "last_true_send_after_second_stop_end": round(last_true[0] - tb1, 3) if last_true else None,
                     "first_false_send_after_second_stop_start": round(ff[0] - tb0, 3) if ff else None,
                     "polls": len(s), "rtt_max_s": round(pol[m].rtt_max, 3)}
        judge(step, ff is not None, f"{m} did not answer quorum_available false within 90 s of the second voter stopping")
        if ff:
            after = [x for x in s if x[0] >= ff[0] and x[0] < tsnap]
            not_false = [x for x in after if x[2] is not False]
            result[m]["polls_while_down"] = len(after)
            result[m]["not_false_while_down"] = len(not_false)
            judge(step, not not_false, f"{m}: {len(not_false)} of {len(after)} polls after the first false were not false while the voters were down")
    rec("quorum-flip", result=result, lease_s=LEASE_S, heartbeat_s=HEARTBEAT_S, slack_s=POLL_SLACK_S)
    lead, sb = result[survivors[0]], result[survivors[1]]
    if lead["first_false_send_after_second_stop_end"] is not None:
        judge(step, lead["first_false_send_after_second_stop_end"] <= LEASE_S + POLL_SLACK_S,
              f"leader {survivors[0]}: first false answer {lead['first_false_send_after_second_stop_end']} s after the second voter stopped, "
              f"bound {LEASE_S} s (+{POLL_SLACK_S} s of polling)")
    if lead["first_false_send_after_second_stop_end"] is not None and sb["first_false_send_after_second_stop_end"] is not None:
        diff = sb["first_false_send_after_second_stop_end"] - lead["first_false_send_after_second_stop_end"]
        result["standby_minus_leader_s"] = round(diff, 3)
        rec("quorum-standby-minus-leader", seconds=round(diff, 3))
        say(f"standby {survivors[1]} turned false {diff * 1000:.0f} ms after the leader {survivors[0]}")
        judge(step, diff <= HEARTBEAT_S + POLL_SLACK_S,
              f"standby {survivors[1]}: first false answer {diff:.3f} s after the leader's, bound {HEARTBEAT_S} s (+{POLL_SLACK_S} s of polling)")
    # what the survivors still answer without a quorum (raw, CLI, SDK)
    seen = {}
    for m in survivors:
        st, body = raw(m, "GET", "/v3/cluster/status", timeout=8)
        seen[m] = (st, body)
        judge(step, st == 200 and body["quorum_available"] is False, f"{m}: raw status while the voters are down: HTTP {st} {body}")
        if st == 200:
            judge(step, body["revision"] == STATE["revision"], f"{m} without quorum: revision {body['revision']}, expected {STATE['revision']}")
            judge(step, (body["machine_count"], body["app_count"], body["pod_count"]) == (4, 1, 2), f"{m} without quorum: counts {body}")
    cli_forms = {m: cli_json(m, "cluster", "status") for m in survivors}
    sdk_forms = {}
    for m in survivors:
        try:
            sdk_forms[m] = status_dict(sdk(m).status())
        except Exception as e:  # noqa: BLE001
            sdk_forms[m] = f"{type(e).__name__}: {e}"
    rec("quorum-forms", raw=seen, cli=cli_forms, sdk=sdk_forms)
    for m in survivors:
        judge(step, isinstance(sdk_forms[m], dict) and sdk_forms[m]["quorum_available"] is False, f"{m}: SDK form {sdk_forms[m]}")
        judge(step, cli_forms[m][1] is not None and cli_forms[m][1].get("quorum_available") is False, f"{m}: CLI form {cli_forms[m]}")
    # the voters come back
    tc0 = now()
    for m in stop:
        live.mx(m, "systemctl", "start", "nca")
    tc1 = now()
    back = {}
    deadline = tc1 + 180
    while now() < deadline and not all(flip(list(p.samples), tc0, True)[0] for p in pol.values()):
        time.sleep(0.1)
    time.sleep(10)  # hold: the answers must stay true
    for m, p in pol.items():
        s = list(p.samples)
        ft, _ = flip(s, tc0, True)
        back[m] = {"first_true_send_after_start_end": round(ft[0] - tc1, 3) if ft else None, "polls": len(s)}
        judge(step, ft is not None, f"{m}: quorum_available not true again 180 s after the voters started")
        if ft:
            after = [x for x in s if x[0] >= ft[0]]
            not_true = [x for x in after if x[2] is not True]
            back[m]["polls_after"] = len(after)
            back[m]["not_true_after"] = len(not_true)
            judge(step, not not_true, f"{m}: {len(not_true)} of {len(after)} polls after the first true were not true")
    rec("quorum-back", back=back, started_at=[round(tc0 - T0, 2), round(tc1 - T0, 2)])
    for p in pol.values():
        p.halt.set()
    for p in pol.values():
        p.join(10)
    with gzip.open(os.path.join(OUT, "quorum-polls.json.gz"), "wt") as f:
        json.dump({"t0": T0, "stops": {"first": [ta0 - T0, ta1 - T0], "second": [tb0 - T0, tb1 - T0]},
                   "starts": [tc0 - T0, tc1 - T0], "survivors": survivors, "stopped": stop,
                   "samples": {m: [[round(a - T0, 3), round(b - T0, 3), v] for a, b, v in p.samples] for m, p in pol.items()}}, f)
    for m in survivors:
        say(f"{m}: {result[m]}; back {back.get(m)}")
    STATE["enrolled"] = ["m1", "m2", "m4", "m5"]
    phase("11b after the voters are back")
    observe("11b after the voters are back", 4)


if __name__ == "__main__":
    main()
