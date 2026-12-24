#!/usr/bin/env python3
"""COR-317 on a live cluster (``live prepare`` + ``live enroll``): each matching event starts one run with the event in its environment.

    python3 check.py --n N --out OUT [--label product|control]

N is the number of events of each type (the record: 20; NCA_FULL=1 in run.sh). The expectations are in ``expectations.md`` and were
written before the first run; this file does not change one after seeing a result. Runs on the host with the standard library and the
SDK of this clone. The admin key is read in memory and never printed or stored; invitation tokens are never printed or stored.

Jobs (the 1.2 form of the record's handlers; see expectations.md for the reading):
    c317-a       Job(on=["volume.create"])                      ordinary   (the record's pod_a)
    c317-vol     Job(on=["volume.*"], infrastructure=True)       responder  (pod_b)
    c317-cap     Job(on=["capacity.needed"], infrastructure=True) responder (pod_c)
    c317-second  Job(on=["volume.*"])                           ordinary   (the second app)
    Webhook c317-w on capacity.needed, volume.*, machine.joined (a receiver in the client container, a throwaway CA)
Events: N capacity.needed (MachineScale min raised one by one), N volume.create and N volume.attach (an app of N slots with a persistent
volume, the create requests answered by this script after the run of each), N machine.joined (the worker m3 leaves and joins N times).
"""
from __future__ import annotations

import argparse
import dataclasses
import gzip
import http.client
import json
import os
import ssl
import subprocess
import sys
import threading
import time
import traceback
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
import live  # noqa: E402  (shared/live.py)
import endpoint as E  # noqa: E402  (shared/endpoint.py: use_sdk)

nca = E.use_sdk()
from nabedra_container_apps import App, Cluster, Job, MachineScale, Secret, Volume, Webhook  # noqa: E402

REGISTRY = f"{live.SUBNET}.29:5000"
IMG = f"{REGISTRY}/live/c317-handler:1"
BUSY = f"{REGISTRY}/live/busybox:stable"
CLIENT_IP = f"{live.SUBNET}.30"
CTX = ssl.create_default_context(cadata=live.ca_pem())
END = {"succeeded", "failed", "cancelled", "skipped"}
TYPES = ("capacity.needed", "volume.create", "volume.detach", "volume.attach", "machine.joined")
PATTERNS = {"c317-cap": ["capacity.needed"], "c317-vol": ["volume.*"], "c317-a": ["volume.create"], "c317-second": ["volume.*"]}
INFRA = {"c317-cap", "c317-vol"}
HOOK_EVENTS = ["capacity.needed", "volume.*", "machine.joined"]
T0 = time.time()
RESULTS: list[dict] = []
OUT: Path


def say(*a):
    print(f"[{time.time() - T0:7.1f}s]", *a, flush=True)


def uptime():
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def expect(kind, ident, text, ok, **detail):
    """kind R: the sentence as 1.2 specifies it (required); kind L: the sentence as the record words it (reported, its own verdict)."""
    RESULTS.append({"kind": kind, "id": ident, "text": text, "ok": bool(ok), "detail": detail})
    shown = json.dumps(detail, default=str, sort_keys=True)[:700] if detail else ""
    head = ("PASS" if ok else "FAIL") if kind == "R" else ("LITERAL-TRUE" if ok else "LITERAL-FALSE")
    print(f"{head} {kind} {ident} {text} {shown}", flush=True)


def matches(pattern, event_type):
    return pattern == event_type or (pattern.endswith("*") and event_type.startswith(pattern[:-1]))


def wait_for(desc, fn, timeout, every=1.0):
    end = time.time() + timeout
    while True:
        try:
            value = fn()
        except Exception as error:  # noqa: BLE001  (the cluster may be busy; the deadline decides)
            value = None
            last = f"{type(error).__name__}: {str(error)[:160]}"
        else:
            last = ""
        if value:
            return value
        if time.time() >= end:
            say(f"timeout after {timeout} s: {desc} {last}")
            return None
        time.sleep(every)


def client(machine="m1"):
    return Cluster(f"https://{live.ip_of(machine)}:{live.ADMIN_PORT}", api_key=live.api_key())


def raw_call(method, path, body=None, machine="m1"):
    conn = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=120)
    headers = {"Authorization": "Bearer " + live.api_key(), "Accept": "application/json", "X-NCA-API-Version": "3"}
    data = None
    if method != "GET":
        headers["Idempotency-Key"] = uuid.uuid4().hex
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=data, headers=headers)
        resp = conn.getresponse()
        text = resp.read()
    finally:
        conn.close()
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = text.decode(errors="replace")
    return resp.status, parsed


def fetch_events(cl, after, types=None):
    out, token = [], None
    while True:
        query = [("limit", 1000)]
        if types:
            query.append(("types", ",".join(types)))
        query.append(("page_token", token) if token else ("cursor", after))
        page = cl._transport.request("GET", "/v3/events", query=query)
        out += page["items"]
        token = page.get("next_page_token")
        if not token:
            return sorted(out, key=lambda e: e["id"])


def jsonable(value):
    if isinstance(value, dict):
        return {k: jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return value


def norm(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def machine_roles(cl):
    return {m.id: m.role for m in cl.machines.list()}


# ---------------------------------------------------------------------------------------------------------------- setup
def sh(*cmd, **kw):
    return subprocess.run(list(cmd), capture_output=True, text=True, **kw)


def setup_receiver():
    work = Path(live.WORK) / "c317-pki"
    sh("rm", "-rf", str(work))
    work.mkdir(parents=True)
    os.chdir(work)
    sh("openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-keyout", "ca.key", "-out", "ca.crt",
       "-days", "2", "-subj", "/CN=c317-receiver-ca", "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    sh("openssl", "genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", "srv.key")
    sh("openssl", "req", "-new", "-key", "srv.key", "-out", "srv.csr", "-subj", "/CN=c317-receiver")
    Path("ext").write_text(f"subjectAltName=IP:{CLIENT_IP}\nextendedKeyUsage=serverAuth\nbasicConstraints=CA:FALSE\n")
    sh("openssl", "x509", "-req", "-in", "srv.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-CAcreateserial", "-out", "srv.crt", "-days", "2", "-extfile", "ext")
    for m in ("m1", "m2", "m3", "m4"):
        sh("docker", "cp", "ca.crt", f"{live.container(m)}:/usr/local/share/ca-certificates/c317-receiver-ca.crt")
        sh("docker", "exec", live.container(m), "update-ca-certificates")
    client_ctr = f"{live.PREFIX}-client"
    sh("docker", "exec", client_ctr, "sh", "-c", "rm -rf /tmp/c317; mkdir -p /tmp/c317/out")
    for f in ("srv.crt", "srv.key"):
        sh("docker", "cp", f, f"{client_ctr}:/tmp/c317/{f}")
    sh("docker", "cp", str(HERE / "receiver.py"), f"{client_ctr}:/tmp/c317/receiver.py")
    sh("docker", "exec", "-d", client_ctr, "python3", "/tmp/c317/receiver.py", "/tmp/c317/srv.crt", "/tmp/c317/srv.key", "/tmp/c317/out")
    ok = wait_for("receiver ready", lambda: sh("docker", "exec", client_ctr, "test", "-e", "/tmp/c317/out/ready").returncode == 0, 30, 1)
    os.chdir(HERE)
    sh("rm", "-rf", str(work))  # the throwaway CA key goes with the work folder; the machines keep only the CA certificate
    return bool(ok)


def receiver_bodies():
    r = sh("docker", "exec", f"{live.PREFIX}-client", "sh", "-c", "cat /tmp/c317/out/bodies.jsonl 2>/dev/null || true")
    rows = [json.loads(line) for line in r.stdout.splitlines() if line.strip()]
    for row in rows:  # the signature is a keyed hash of the body: not kept
        if "x-nca-signature" in row.get("headers", {}):
            row["headers"]["x-nca-signature"] = "<not kept>"
    return rows


class Taps:
    """``docker events`` of every machine's inner Docker, from now, one reader thread each (the runtime's start and stop counters)."""

    def __init__(self, machines):
        self.rows = {m: [] for m in machines}
        self.procs = {}
        self.threads = []
        since = int(time.time()) - 1
        for m in machines:
            p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--since", str(since), "--format", "{{json .}}"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs[m] = p
            t = threading.Thread(target=self._read, args=(m, p), daemon=True)
            t.start()
            self.threads.append(t)

    def _read(self, m, p):
        for line in p.stdout:
            try:
                self.rows[m].append(json.loads(line))
            except ValueError:
                pass

    def stop(self):
        for p in self.procs.values():
            p.terminate()
        for t in self.threads:
            t.join(5)


# ---------------------------------------------------------------------------------------------------------------- phases
def phase_a(n, st):
    """N capacity.needed events: the shortage is closed (MachineScale min 0) and opened again (min 12) N times, each time after the
    run of the event before has ended (a responder run is skipped as obsolete when its shortage closed before it was placed).
    A raise of the minimum within an open shortage makes no new event (seen in the shake-out), so each event is a new shortage."""
    cl = client()
    seen: set[int] = set()
    st["a"] = []

    def cap_run_ended(event_id):
        return next((r for r in cl.jobs.runs.list("c317-cap") if r.event_id == event_id and r.state in END), None)
    last = None
    for k in range(n):
        if last is not None:
            wait_for(f"c317-cap run of event {last} ended", lambda: cap_run_ended(last), 240, 1)
        cl.deploy(MachineScale(min=0, max=64))
        time.sleep(8)
        cl.deploy(MachineScale(min=12, max=64))
        new = wait_for("a new capacity.needed after min=12", lambda: [e for e in fetch_events(cl, st["c1"], ["capacity.needed"]) if e["id"] not in seen], 120, 1.5)
        ids = sorted(e["id"] for e in new or [])
        seen.update(ids)
        last = ids[-1] if ids else None
        st["a"].append({"k": k, "events": ids, "t": time.time()})
        say(f"A {k + 1}/{n}: events {ids}")
    if last is not None:
        wait_for(f"c317-cap run of event {last} ended", lambda: cap_run_ended(last), 240, 1)
    cl.deploy(MachineScale(min=0, max=64))
    st["a_done"] = time.time()
    say("A done; the shortage is closed (min 0)")


def phase_b(n, st):
    """N volume.create, N volume.detach and N volume.attach events, from an app of N slots with a retained persistent volume each.
    This script is the provider: it answers each create and each detach request after the run of c317-vol for it has ended (an answered
    request is no longer current, and a responder run for it would be skipped as obsolete). The app is removed (detach), then deployed
    again adopting its retained volumes (attach). The attach requests are left unanswered: they are repeated only after 10 minutes."""
    cl = client()
    st["b_answers"] = []

    def app():
        return App("c317-vols", image=BUSY, command=["sleep", "3600"], port=None, scale=n, reserved_cpu=0.05, reserved_memory="16Mi",
                   volumes={"/data": Volume("vol", type="persistent", size="1Gi", retain=True)})

    def ended(event_id):
        for r in cl.jobs.runs.list("c317-vol"):
            if r.event_id == event_id and r.state in END:
                return r
        return None

    def events_of(kind):
        got = fetch_events(cl, st["c1"], [kind])
        return got if len(got) >= n else None

    def answer_all(kind, events):
        for ev in events:
            run = wait_for(f"c317-vol run of event {ev['id']} ended", lambda ev=ev: ended(ev["id"]), 240, 1)
            extra = {"external_id": "c317-" + ev["data"]["volume_id"]} if kind == "create" else {}
            try:
                cl.volumes.done(ev["data"]["request_id"], **extra)
                res = "ok"
            except Exception as error:  # noqa: BLE001
                res = f"{type(error).__name__}: {str(error)[:200]}"
            st["b_answers"].append({"kind": kind, "event": ev["id"], "run": getattr(run, "id", None), "answer": res})
        say(f"B: answered {sum(1 for a in st['b_answers'] if a['kind'] == kind and a['answer'] == 'ok')} of {len(events)} {kind} requests")

    cl.deploy(app())
    creates = wait_for(f"{n} volume.create", lambda: events_of("volume.create"), 240, 2) or fetch_events(cl, st["c1"], ["volume.create"])
    say(f"B: {len(creates)} volume.create events")
    answer_all("create", creates)
    ids = [v.id for v in cl.volumes.list(app_id="c317-vols")]
    wait_for("all volumes available", lambda: all(v.state == "available" for v in cl.volumes.list(app_id="c317-vols")) and len(cl.volumes.list(app_id="c317-vols")) >= n, 120, 2)
    cl.apps.remove("c317-vols")
    detaches = wait_for(f"{n} volume.detach", lambda: events_of("volume.detach"), 240, 2) or fetch_events(cl, st["c1"], ["volume.detach"])
    say(f"B: {len(detaches)} volume.detach events")
    answer_all("detach", detaches)
    wait_for("all volumes retained", lambda: len([v for v in cl.volumes.list(state="retained", app_id="c317-vols")]) >= n, 120, 2)
    ids = sorted(v.id for v in cl.volumes.list(state="retained", app_id="c317-vols"))
    st["b_adopted"] = ids
    cl.deploy(app(), adopt=ids)
    attaches = wait_for(f"{n} volume.attach", lambda: events_of("volume.attach"), 300, 2) or fetch_events(cl, st["c1"], ["volume.attach"])
    say(f"B: {len(attaches)} volume.attach events")
    for ev in attaches:
        wait_for(f"c317-vol run of attach event {ev['id']} ended", lambda ev=ev: ended(ev["id"]), 300, 1)
    st["b_done"] = time.time()
    say("B done")


def leave_and_join(k, st):
    ctr = live.container("m3")
    rec = {"k": k}
    deadline = time.time() + 150
    while True:
        r = sh("docker", "exec", "-i", ctr, "nca", "machine", "leave", timeout=300)
        if r.returncode == 0 or time.time() > deadline or "no current receiver authorization" not in r.stderr:
            break
        time.sleep(2)
    rec["leave_exit"] = r.returncode
    rec["leave_err"] = r.stderr.strip()[-160:]
    out = live.mx("m1", "nca", "--json", "machine", "invite", "--role", "worker")
    token = json.loads(out)["value"]
    r = subprocess.run(["docker", "exec", "-i", ctr, "nca", "join", "--peer", f"{live.ip_of('m1')}:{live.ADMIN_PORT}", "--token-stdin",
                        "--advertise", f"{live.ip_of('m3')}:{live.ADMIN_PORT}"], input=token + "\n", capture_output=True, text=True, timeout=300)
    del token
    rec["join_exit"] = r.returncode
    rec["join_err"] = r.stderr.strip()[-160:]
    return rec


def phase_c(n, st):
    """N machine.joined events: the worker leaves and joins N times (a new machine ID each time)."""
    cl = client()
    st["c"] = []
    st["roles"].update(machine_roles(cl))
    for k in range(n):
        before = len(fetch_events(cl, st["c1"], ["machine.joined"]))
        rec = leave_and_join(k, st)
        ok = wait_for("4 active machines", lambda: len(cl.machines.list()) == 4 and all(m.state == "active" for m in cl.machines.list()), 150, 2)
        after = wait_for("a new machine.joined", lambda: len(fetch_events(cl, st["c1"], ["machine.joined"])) > before, 60, 1)
        st["roles"].update(machine_roles(cl))
        rec.update(active=bool(ok), joined_before=before, joined_after=len(fetch_events(cl, st["c1"], ["machine.joined"])), t=time.time())
        st["c"].append(rec)
        say(f"C {k + 1}/{n}: leave {rec['leave_exit']} join {rec['join_exit']} active {rec['active']} machine.joined {before} -> {rec['joined_after']}")
    st["c_done"] = time.time()


# ---------------------------------------------------------------------------------------------------------------- main
def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--label", default="product")
    args = ap.parse_args()
    n = args.n
    OUT = Path(args.out)
    (OUT / "raw").mkdir(parents=True, exist_ok=True)
    say(f"COR-317 {args.label}, N={n}; uptime: {uptime()}")
    st: dict = {"n": n, "uptime_start": uptime(), "t_start": time.time(), "roles": {}}
    adm = client()
    machines = adm.machines.list()
    st["roles"].update({m.id: m.role for m in machines})
    st["leader"] = next((m.id for m in machines if m.raft_role == "leader"), None)
    st["machines_start"] = [(m.id, m.role, m.raft_role, m.state, m.daemon_version) for m in machines]
    st["binary_sha256"] = {m: live.mx(m, "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-64").strip() for m in ("m1", "m2", "m3", "m4")}
    say("machines", st["machines_start"], "leader", st["leader"])
    say("binary sha256 (m1)", st["binary_sha256"]["m1"])
    expect("R", "S0", "3 controllers and a worker are active", sorted(m.role for m in machines) == ["controller"] * 3 + ["worker"] and all(m.state == "active" for m in machines))

    # ---- the reading probes (nothing stays deployed) -------------------------------------------------------------------
    base = dict(image=IMG, command=["python", "/handler.py"], reserved_cpu=0.05, reserved_memory="32Mi", stop_timeout="5s")
    probes = {}
    try:
        adm.deploy(Job("c317-p1a", on=["volume.create"], infrastructure=True, env={"C317_ROLE": "probe-a"}, **base),
                   Job("c317-p1b", on=["volume.*"], infrastructure=True, env={"C317_ROLE": "probe-b"}, **base))
        probes["P1"] = {"status": 200}
    except Exception as error:  # noqa: BLE001
        probes["P1"] = {"status": getattr(error, "status", None), "code": getattr(error, "code", None), "message": str(error)[:240]}
    sx = Job("c317-p2", on=["volume.create"], env={"C317_ROLE": "probe-x"}, **base).to_dict()
    sx["on"] = ["volume.create", "volume.*"]
    s, b = raw_call("POST", "/v3/deploy", {"resources": [{"kind": "job", "spec": sx}], "refresh_images": False, "dry_run": True, "adopt": []})
    probes["P2"] = {"status": s, "error": (b.get("error") if isinstance(b, dict) else b)}
    for field, value in (("port", 8080), ("health", {"path": "/h"}), ("metrics_port", 9100)):
        sp = Job("c317-p3", on=["machine.joined"], env={"C317_ROLE": "probe-p"}, **base).to_dict()
        sp[field] = value
        s, b = raw_call("POST", "/v3/deploy", {"resources": [{"kind": "job", "spec": sp}], "refresh_images": False, "dry_run": True, "adopt": []})
        probes["P3-" + field] = {"status": s, "error": (b.get("error") if isinstance(b, dict) else b)}
    clean = Job("c317-p3", on=["machine.joined"], env={"C317_ROLE": "probe-p"}, **base).to_dict()
    s, b = raw_call("POST", "/v3/deploy", {"resources": [{"kind": "job", "spec": clean}], "refresh_images": False, "dry_run": True, "adopt": []})
    probes["P3-none"] = {"status": s}
    st["probes"] = probes
    say("probes", json.dumps(probes, default=str)[:1500])
    expect("R", "P1", "two responders for volume.create (an exact job and a pattern job, both infrastructure) are refused at deploy with 409", probes["P1"].get("status") == 409, **probes["P1"])
    expect("R", "P2", "one job naming volume.create and volume.* is refused with 400 at on[1]", probes["P2"]["status"] == 400 and "on[1]" in str(probes["P2"]["error"]), **probes["P2"])
    expect("R", "P3", "a job with port, health or metrics_port is refused (400); the same job without them is accepted",
           all(probes["P3-" + f]["status"] == 400 for f in ("port", "health", "metrics_port")) and probes["P3-none"]["status"] == 200,
           **{k: v["status"] for k, v in probes.items() if k.startswith("P3")})
    expect("L", "P3", "port, health and metrics_port of a handler's pod spec are accepted and ignored (here: refused)",
           all(probes["P3-" + f]["status"] == 200 for f in ("port", "health", "metrics_port")), **{k: v["status"] for k, v in probes.items() if k.startswith("P3")})
    expect("L", "P1", "an exact handler and a prefix.* handler of one app can both be deployed (here: refused for responders)", probes["P1"].get("status") == 200)

    # ---- deployment ----------------------------------------------------------------------------------------------------
    st["receiver"] = setup_receiver()
    expect("R", "S1", "the webhook receiver (throwaway CA) is up in the client container", st["receiver"])
    adm.secrets.set("c317-hook", "c317-hook-" + os.urandom(12).hex())
    env = lambda role: {"C317_ROLE": role}  # noqa: E731
    dep = adm.deploy(
        Job("c317-cap", on=["capacity.needed"], infrastructure=True, timeout="3m", env=env("pod-c-cap"), **base),
        Job("c317-vol", on=["volume.*"], infrastructure=True, timeout="3m", env=env("pod-b-vol"), **base),
        Job("c317-a", on=["volume.create"], timeout="3m", env=env("pod-a-create"), **base),
        Job("c317-second", on=["volume.*"], timeout="3m", env=env("second-app"), **base),
        Webhook("c317-w", url=f"https://{CLIENT_IP}:9443/hook", events=HOOK_EVENTS, secret=Secret("c317-hook")),
        MachineScale(min=0, max=64))
    say(f"deployed: {dep.action} revision {dep.revision}")
    time.sleep(3)
    st["c1"] = max([e["id"] for e in fetch_events(adm, 0)] or [0])
    st["deploy_revision"] = dep.revision
    say(f"events up to {st['c1']} are not counted (committed before or with the deploy)")

    taps = Taps(["m1", "m2", "m3", "m4"])
    watch_events: dict[int, object] = {}
    watch_cluster = client()
    watch_obj = watch_cluster.watch(events=HOOK_EVENTS, cursor=st["c1"])

    def watcher():
        try:
            for ev in watch_obj:
                watch_events[ev.id] = ev
        except Exception as error:  # noqa: BLE001
            st["watch_error"] = f"{type(error).__name__}: {str(error)[:200]}"
    wt = threading.Thread(target=watcher, daemon=True)
    wt.start()

    # ---- the phases ----------------------------------------------------------------------------------------------------
    errors = {}

    def guard(name, fn):
        try:
            fn(n, st)
        except Exception as error:  # noqa: BLE001
            errors[name] = traceback.format_exc()[-1500:]
            say(f"phase {name} stopped: {type(error).__name__}: {str(error)[:200]}")
    threads = [threading.Thread(target=guard, args=("A", phase_a)), threading.Thread(target=guard, args=("B", phase_b))]
    st["t_ab_start"] = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    st["t_ab_end"] = time.time()
    st["errors"] = errors

    # ---- settle, then read the logs BEFORE phase C: the logs of a run on a worker go with the worker when it leaves ------------
    def snapshot():
        out = {}
        for job in PATTERNS:
            out[job] = adm.jobs.runs.list(job)
        return out

    def settle():
        prev = None
        for _ in range(60):
            runs = snapshot()
            sig = {j: (len(rs), sum(1 for r in rs if r.state in END)) for j, rs in runs.items()}
            if all(a == b for a, b in sig.values()) and sig == prev:
                break
            prev = sig
            time.sleep(3)
        return runs
    logs: dict[str, list[str]] = {}

    def read_logs(runs):
        for job, rs in runs.items():
            for r in rs:
                if r.id in logs and not logs[r.id][0].startswith("<log error"):
                    continue
                try:
                    with adm.jobs.runs.logs(r.id) as stream:
                        logs[r.id] = [line.message for line in stream]
                except Exception as error:  # noqa: BLE001
                    logs[r.id] = [f"<log error {type(error).__name__}: {str(error)[:160]}>"]
    runs_before_c = settle()
    read_logs(runs_before_c)
    st["runs_before_c"] = {j: len(rs) for j, rs in runs_before_c.items()}
    say("runs before phase C", st["runs_before_c"], "; logs read:", len(logs))
    st["t_c_start"] = time.time()
    guard("C", phase_c)
    st["t_c_end"] = time.time()
    st["errors"] = errors
    runs = settle()
    read_logs(runs)
    time.sleep(8)  # the receiver and the taps catch up
    runs = snapshot()
    events = fetch_events(adm, st["c1"])
    st["t_end"] = time.time()
    watch_obj.close()
    wt.join(10)
    taps.stop()

    # ---- raw data ------------------------------------------------------------------------------------------------------
    by_id = {e["id"]: e for e in events}
    bodies = receiver_bodies()
    deliveries = [dataclasses.asdict(d) for d in adm.webhooks.deliveries("c317-w", limit=1000)]
    roles_now = machine_roles(adm)
    st["roles"].update(roles_now)
    docker_rows = {m: taps.rows[m] for m in taps.rows}

    def dump(name, obj):
        with gzip.open(OUT / "raw" / (name + ".gz"), "wt", encoding="utf-8") as f:
            json.dump(obj, f, default=str)
    dump("events", events)
    dump("runs", {j: [jsonable(dataclasses.asdict(r)) for r in rs] for j, rs in runs.items()})
    dump("logs", logs)
    dump("webhook-bodies", bodies)
    dump("deliveries", jsonable(deliveries))
    dump("watch", {str(i): jsonable(dataclasses.asdict(e)) for i, e in watch_events.items()})
    for m, rows in docker_rows.items():
        dump(f"docker-{m}", rows)

    # ---- evaluation ----------------------------------------------------------------------------------------------------
    evaluate(n, st, runs, events, by_id, logs, bodies, deliveries, watch_events, docker_rows)
    st["uptime_end"] = uptime()
    (OUT / "phases.json").write_text(json.dumps(st, default=str, indent=1, sort_keys=True))
    (OUT / "results.json").write_text(json.dumps(RESULTS, default=str, indent=1))
    failed = [r for r in RESULTS if r["kind"] == "R" and not r["ok"]]
    say(f"SUMMARY {args.label}: {sum(1 for r in RESULTS if r['kind'] == 'R' and r['ok'])} required expectations true, {len(failed)} false; "
        f"literal sentences true {sum(1 for r in RESULTS if r['kind'] == 'L' and r['ok'])}, false {sum(1 for r in RESULTS if r['kind'] == 'L' and not r['ok'])}; uptime {st['uptime_end']}")
    return 1 if failed else 0


def parse_log(lines):
    out = {"role": None, "env": None, "event": None, "sdk": None, "machines": None, "listen": None, "error": None, "event_lines": 0}
    for line in lines:
        if line.startswith("C317-ROLE "):
            out["role"] = line[10:].strip()
        elif line.startswith("C317-ENV "):
            out["env"] = line[9:].split()
        elif line.startswith("C317-EVENT "):
            out["event"] = line[11:]
            out["event_lines"] += 1
        elif line.startswith("C317-SDKEVENT "):
            out["sdk"] = line[14:]
        elif line.startswith("C317-MACHINES "):
            out["machines"] = line[14:].split()
        elif line.startswith("C317-MACHINES-REFUSED"):
            out["machines_refused"] = line[22:].strip()
        elif line.startswith("C317-VOLUMES "):
            out["volumes"] = line[13:].strip()
        elif line.startswith("C317-LISTEN"):
            out["listen"] = [x for x in line[11:].strip().split(",") if x]
        elif line.startswith("C317-ERROR"):
            out["error"] = line
    return out


def webhook_events(bodies):
    found = {}
    for b in bodies:
        try:
            doc = json.loads(b["body"])
        except ValueError:
            continue
        items = [doc] if isinstance(doc, dict) and "type" in doc else (doc.get("events") if isinstance(doc, dict) else doc) or []
        for item in items:
            if isinstance(item, dict) and "id" in item:
                found.setdefault(item["id"], []).append(item)
    return found


def evaluate(n, st, runs, events, by_id, logs, bodies, deliveries, watch_events, docker_rows):
    roles = st["roles"]
    controllers = {i for i, r in roles.items() if r == "controller"}
    by_type = {t: [e for e in events if e["type"] == t] for t in TYPES}
    counts = {t: len(v) for t, v in by_type.items()}
    st["event_counts"] = counts
    say("events after the deploy, by type:", counts)
    for t in TYPES:
        expect("R", f"C-{t}", f"at least {n} committed {t} events after the deploy", counts[t] >= n, count=counts[t], ids=[e["id"] for e in by_type[t]][:40])

    # runs per job per event
    per = {j: {} for j in PATTERNS}
    for j, rs in runs.items():
        for r in rs:
            per[j].setdefault(r.event_id, []).append(r)
    st["runs_per_job"] = {j: sum(len(v) for v in per[j].values()) for j in per}
    say("runs per job", st["runs_per_job"])
    mismatches = []
    matrix = {t: {j: [0, 0] for j in PATTERNS} for t in TYPES}  # [events with exactly one run, events]
    for e in events:
        for j, pats in PATTERNS.items():
            want = 1 if any(matches(p, e["type"]) for p in pats) else 0
            got = len(per[j].get(e["id"], []))
            if got != want:
                mismatches.append({"event": e["id"], "type": e["type"], "job": j, "want": want, "got": got})
            if e["type"] in matrix:
                matrix[e["type"]][j][1] += 1
                matrix[e["type"]][j][0] += 1 if got == want else 0
    st["matrix"] = matrix
    st["mismatches"] = mismatches[:60]
    unknown = [(j, r.id, r.event_id) for j, rs in runs.items() for r in rs if r.event_id not in by_id]
    expect("R", "R1", "for every committed event after the deploy (every type), each job whose pattern matches has exactly one run with that event, every other job none",
           not mismatches, events=len(events), mismatches=len(mismatches), first=mismatches[:6])
    expect("R", "R1b", "every run of the four jobs belongs to an event after the deploy", not unknown, unknown=unknown[:5], runs=sum(st["runs_per_job"].values()))
    for t, jobs_want in (("capacity.needed", {"c317-cap"}), ("volume.create", {"c317-vol", "c317-a", "c317-second"}), ("volume.detach", {"c317-vol", "c317-second"}), ("volume.attach", {"c317-vol", "c317-second"}), ("machine.joined", set())):
        runs_for = {j: sum(len(per[j].get(e["id"], [])) for e in by_type[t]) for j in PATTERNS}
        ok = counts[t] >= n and all(runs_for[j] == (counts[t] if j in jobs_want else 0) for j in PATTERNS)
        expect("R", f"R2-{t}", f"{t}: the jobs that run are exactly {sorted(jobs_want)}, one run per event ({counts[t]} events)", ok, runs_for=runs_for, events=counts[t])
    # the record's own sentences
    cr = by_type["volume.create"]
    a_once = all(len(per["c317-a"].get(e["id"], [])) == 1 for e in cr) and len(cr) >= n
    vol_never = all(len(per["c317-vol"].get(e["id"], [])) == 0 for e in cr)
    expect("R", "S-a", "volume.create starts pod_a (the exact job) once per event", a_once, events=len(cr), runs=sum(len(per["c317-a"].get(e["id"], [])) for e in cr))
    expect("L", "S-b", "volume.create runs only pod_a, never pod_b (the exact handler wins over the pattern handler)", a_once and vol_never,
           pod_b_runs=sum(len(per["c317-vol"].get(e["id"], [])) for e in cr), pod_a_runs=sum(len(per["c317-a"].get(e["id"], [])) for e in cr))
    at = by_type["volume.attach"]
    expect("R", "S-c", "volume.attach starts pod_b once per event and pod_a never", len(at) >= n and all(len(per["c317-vol"].get(e["id"], [])) == 1 and len(per["c317-a"].get(e["id"], [])) == 0 for e in at),
           events=len(at))
    cp = by_type["capacity.needed"]
    expect("R", "S-d", "capacity.needed starts pod_c once per event and nothing else", len(cp) >= n and all(len(per["c317-cap"].get(e["id"], [])) == 1 and all(len(per[j].get(e["id"], [])) == 0 for j in PATTERNS if j != "c317-cap") for e in cp), events=len(cp))
    mj = by_type["machine.joined"]
    expect("R", "S-e", "machine.joined (no matching job) starts zero runs", len(mj) >= n and all(len(per[j].get(e["id"], [])) == 0 for e in mj for j in PATTERNS), events=len(mj))
    vol_events = cr + at
    expect("R", "S-f", "the second app's job runs once per volume event", all(len(per["c317-second"].get(e["id"], [])) == 1 for e in vol_events) and len(vol_events) >= 2 * n,
           volume_events=len(vol_events), runs=sum(len(per["c317-second"].get(e["id"], [])) for e in vol_events))

    # the pods: state, attempt, machine
    all_runs = [(j, r) for j, rs in runs.items() for r in rs]
    bad = [(j, r.id, r.state, r.exit_code, len(r.attempts)) for j, r in all_runs if not (r.state == "succeeded" and r.exit_code == 0 and len(r.attempts) == 1)]
    expect("R", "R3", "every run ends succeeded with exit code 0 after one attempt (the record's Delivery.state delivered after exit 0)", not bad, runs=len(all_runs), bad=bad[:5])
    dlv = {}
    for d in deliveries:
        dlv.setdefault(d["event_id"], []).append(d["state"])
    hooked = [e for e in events if any(matches(p, e["type"]) for p in HOOK_EVENTS)]
    d_bad = [e["id"] for e in hooked if "delivered" not in dlv.get(e["id"], [])]
    expect("R", "R3b", "the webhook's Delivery of every event it subscribes to is delivered", not d_bad and hooked, events=len(hooked), deliveries=len(deliveries), missing=d_bad[:10])
    place = {"controller": {j: 0 for j in PATTERNS}, "worker": {j: 0 for j in PATTERNS}, "unknown": {j: 0 for j in PATTERNS}}
    for j, r in all_runs:
        mid = (r.attempts[0].get("machine_id") if r.attempts else None)
        place[roles.get(mid, "unknown")][j] += 1
    st["placement"] = place
    expect("R", "R4a", "every run of a responder job (infrastructure=True) is on a controller", all(place["worker"][j] == 0 and place["unknown"][j] == 0 for j in INFRA), placement=place)
    expect("L", "R4b", "every run's pod is on a controller (ordinary jobs are placed on any machine on 1.2)", all(place["worker"][j] == 0 and place["unknown"][j] == 0 for j in PATTERNS), placement=place)

    # what the pods saw
    parsed = {r.id: parse_log(logs.get(r.id, [])) for _, r in all_runs}
    st["log_parse_errors"] = [i for i, p in parsed.items() if p["error"] or p["event_lines"] != 1 or p["sdk"] is None]
    expect("R", "R5a", "every run's log has one NCA_EVENT line and Event.from_env() read it in Python", not st["log_parse_errors"], runs=len(parsed), bad=st["log_parse_errors"][:5])
    ordinary_bad = [(j, r.id) for j, r in all_runs if j not in INFRA and not (parsed[r.id]["env"] is not None and "NCA_EVENT" in parsed[r.id]["env"] and "NCA_API_KEY" not in parsed[r.id]["env"] and "NCA_ENDPOINT" not in parsed[r.id]["env"])]
    infra_bad = [(j, r.id) for j, r in all_runs if j in INFRA and not (parsed[r.id]["env"] is not None and all(x in parsed[r.id]["env"] for x in ("NCA_EVENT", "NCA_ENDPOINT", "NCA_API_KEY")))]
    expect("R", "R5b", "a responder job's run has NCA_EVENT, NCA_ENDPOINT and NCA_API_KEY set; an ordinary job's run has NCA_EVENT and neither of the other two", not ordinary_bad and not infra_bad,
           ordinary_bad=ordinary_bad[:3], infra_bad=infra_bad[:3])
    expect("L", "R5b", "every run has NCA_EVENT, NCA_ENDPOINT and NCA_API_KEY", not infra_bad and all(
        parsed[r.id]["env"] is not None and all(x in parsed[r.id]["env"] for x in ("NCA_EVENT", "NCA_ENDPOINT", "NCA_API_KEY")) for _, r in all_runs),
        runs_without=sum(1 for _, r in all_runs if not (parsed[r.id]["env"] and "NCA_API_KEY" in parsed[r.id]["env"])))
    cap_runs = [r for r in runs["c317-cap"]]
    m_bad = [(r.id, parsed[r.id]["machines"]) for r in cap_runs if not (parsed[r.id]["machines"] and int(parsed[r.id]["machines"][0]) == len(parsed[r.id]["machines"][1].split(",")) >= 3)]
    expect("R", "R5c", "a capacity.needed responder's Python image reads the event with Event.from_env() and lists the machines with Cluster.from_env()", not m_bad and bool(cap_runs),
           runs=len(cap_runs), bad=m_bad[:3], sample=parsed[cap_runs[0].id]["machines"] if cap_runs else None)
    vol_runs = [r for r in runs["c317-vol"]]
    v_bad = [r.id for r in vol_runs if parsed[r.id].get("volumes") is None]
    refused = sum(1 for r in vol_runs if parsed[r.id].get("machines_refused"))
    st["volume_runs_machines_refused"] = [parsed[r.id].get("machines_refused") for r in vol_runs][:3]
    expect("R", "R5d", "a volume.* responder's Cluster.from_env() lists the volumes (its key allows it)", not v_bad and bool(vol_runs), runs=len(vol_runs), bad=v_bad[:3])
    say(f"volume responder runs whose key was refused GET /v3/machines: {refused} of {len(vol_runs)} ({st['volume_runs_machines_refused']})")

    # NCA_EVENT against the API, the webhook and the watch
    hook = webhook_events(bodies)
    eq_api, eq_hook, eq_watch, eq_peers = [], [], [], []
    for e in events:
        rs = [(j, r) for j, r in all_runs if r.event_id == e["id"]]
        evs = []
        for j, r in rs:
            try:
                evs.append(json.loads(parsed[r.id]["event"]))
            except Exception:  # noqa: BLE001
                evs.append(None)
        for x in evs:
            eq_api.append((e["id"], x is not None and norm(x) == norm(e)))
        if len({norm(x) for x in evs}) > 1:
            eq_peers.append(e["id"])
        if e["id"] in hook:
            for x in evs:
                eq_hook.append((e["id"], x is not None and any(norm(x) == norm(h) for h in hook[e["id"]])))
        if e["id"] in watch_events:
            w = jsonable(dataclasses.asdict(watch_events[e["id"]]))
            for j, r in rs:
                s = parsed[r.id]["sdk"]
                eq_watch.append((e["id"], s is not None and norm(json.loads(s)) == norm(w)))
    expect("R", "R6a", "NCA_EVENT, after JSON normalization, equals the event of GET /v3/events with the same id, in every run", eq_api and all(ok for _, ok in eq_api), runs=len(eq_api), differ=[i for i, ok in eq_api if not ok][:8])
    expect("R", "R6b", "NCA_EVENT equals the body the webhook receiver got for the same id, in every run of an event the webhook subscribes to",
           eq_hook and all(ok for _, ok in eq_hook), compared=len(eq_hook), differ=[i for i, ok in eq_hook if not ok][:8], webhook_ids=len(hook))
    expect("R", "R6c", "Event.from_env() in the pod equals the Event that cluster.watch() delivered for the same id", eq_watch and all(ok for _, ok in eq_watch),
           compared=len(eq_watch), differ=[i for i, ok in eq_watch if not ok][:8], watch_ids=len(watch_events), watch_error=st.get("watch_error"))
    expect("R", "R6d", "every run of one event saw the same NCA_EVENT", not eq_peers, differ=eq_peers[:8])

    # no traffic, no health check
    listeners = {r.id: [x for x in (parsed[r.id]["listen"] or []) if not (x.startswith("127.") or x.startswith("::1"))] for _, r in all_runs}
    bad_l = {i: v for i, v in listeners.items() if v}
    def alloc_of(x):
        return str(x.get("Actor", {}).get("Attributes", {}).get("nca.alloc", ""))
    handler_rows = {m: [x for x in rows if x.get("Type") == "container" and alloc_of(x).startswith("_crons/c317-")] for m, rows in docker_rows.items()}
    health = {m: sum(1 for x in rows if str(x.get("Action", "")).startswith("health_status")) for m, rows in handler_rows.items()}
    expect("R", "R7", "a run listens on no non-loopback address and the runtime reports no health status for any run container",
           not bad_l and not any(health.values()) and all(parsed[r.id]["listen"] is not None for _, r in all_runs), listeners_bad=len(bad_l), health_events=health)

    # the runtime counters
    cnt = {m: {a: sum(1 for x in rows if x.get("Action") == a) for a in ("create", "start", "die", "destroy")} for m, rows in handler_rows.items()}
    st["docker_counts"] = cnt
    total_start = sum(c["start"] for c in cnt.values())
    per_machine_runs = {}
    for _, r in all_runs:
        mid = r.attempts[0].get("machine_id") if r.attempts else None
        per_machine_runs[mid] = per_machine_runs.get(mid, 0) + 1
    say("docker counts of the handler image:", cnt, "runs", len(all_runs), "runs per machine id", per_machine_runs)
    per_run = {}
    for m, rows in handler_rows.items():
        for x in rows:
            if x.get("Action") in ("create", "start"):
                per_run.setdefault(alloc_of(x), {}).setdefault(x["Action"], []).append(m)
    wrong = []
    for j, r in all_runs:
        got = per_run.pop(f"_crons/{j}.{r.id}/1", {})
        mid = r.attempts[0].get("machine_id") if r.attempts else None
        box = f"m{int(mid)}" if mid and int(mid) in (1, 2, 4) else "m3"
        if not (got.get("create") == [box] and got.get("start") == [box]):
            wrong.append((r.id, mid, got))
    extra = {k: v for k, v in per_run.items()}
    expect("R", "R8", "the runtime created and started exactly one container per run, on the machine of the run's attempt (Docker events of the four machines, matched by the allocation label)",
           not wrong and not extra and total_start == len(all_runs) and sum(c["create"] for c in cnt.values()) == len(all_runs),
           starts=total_start, creates=sum(c["create"] for c in cnt.values()), runs=len(all_runs), wrong=wrong[:3], containers_without_a_run=list(extra)[:3],
           per_machine={m: c["start"] for m, c in cnt.items()}, runs_per_machine_id=per_machine_runs)
    c_lo, c_hi = st["t_c_start"], st["t_c_end"]
    during_c = sum(1 for rows in handler_rows.values() for x in rows if x.get("Action") in ("create", "start") and c_lo <= x.get("time", 0) <= c_hi)
    expect("R", "R9", "no handler container is created or started while the machine.joined events are made (no matching job)", during_c == 0, containers=during_c, window_s=round(c_hi - c_lo, 1))
    st["roles_seen"] = roles


if __name__ == "__main__":
    try:
        code = main()
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        traceback.print_exc()
        code = 3
    sys.exit(code)
