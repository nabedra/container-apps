#!/usr/bin/env python3
"""IDM-202: a lost write response produces exactly one effect, on a live cluster of 3 controllers (Docker machines of
``~/nca123/bin/live``).

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3 check.py [--seeds 5 | --seed-list 99] [--kinds a,b] [--out DIR]

The expectations are in ``expectations.md`` and were committed before the first counted run; this file only carries them
out. The admin key is read in memory from the live work directory and is never printed or written. Request bodies of the
secret write are never kept (only their length and a hash). Exit 0 when every expectation of every run holds.

How a response is lost: every SDK call goes through a recording TLS proxy in front of its entry controller (the proxy
forwards with the admin key). The proxy forwards the first request carrying the write's ``Idempotency-Key`` to the daemon
at once and reads the daemon's whole answer (the original response), but sends the client not one byte of it: it holds the
connection until the client, whose per-attempt timeout is drawn from the seed, closes it. The SDK then sends its own
retry, with the same key and body, on a new connection. The proxy holds that retry until the harness has seen the
commit in the state (reads of the entry controller's API), then forwards it.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import http.client
import json
import os
import random
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
ap = argparse.ArgumentParser()
ap.add_argument("--seeds", type=int, default=5)
ap.add_argument("--seed-list", default=None, help="comma separated seeds instead of 1..N (a harness smoke test)")
ap.add_argument("--kinds", default=None, help="comma separated write kinds instead of all 8 (a harness smoke test)")
ap.add_argument("--entries", default=None, help="comma separated entry controllers instead of m1,m2,m4 (a smoke test)")
ap.add_argument("--only", default=None, help="seed:kind:entry, runs only that case of the full plan (a rerun of one case)")
ap.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "IDM-202"))
ARGS = ap.parse_args()

import live  # noqa: E402
import endpoint as E  # noqa: E402

nca = E.use_sdk()
OUT = Path(ARGS.out)
OUT.mkdir(parents=True, exist_ok=True)
LOCK = threading.Lock()
ROWS: list[dict] = []        # one row per expectation per run
RUNS: list[dict] = []        # raw data per run
DOCKER: list[dict] = []      # container events of the machines
KEY = live.api_key()         # never printed
CTX = ssl.create_default_context(cadata=live.ca_pem())
CLUSTER_ID = None
LEADER = None
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
KW = dict(image=IMAGE, reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="2s")
CONTROLLERS = ["m1", "m2", "m4"] if not ARGS.entries else ARGS.entries.split(",")
ALL_KINDS = ["deploy_create", "deploy_update", "cluster_deploy3", "remove", "rollback", "restart", "secret_rotate", "trigger"]
KINDS = ALL_KINDS if not ARGS.kinds else ARGS.kinds.split(",")
SHORT = dict(deploy_create="dcr", deploy_update="dup", cluster_deploy3="dc3", remove="rm", rollback="rb", restart="rs",
             secret_rotate="sec", trigger="trg")
TIMEOUTS = [2.0, 2.5, 3.0, 3.5, 4.0]   # the client's per-attempt timeout, drawn from the seed
ARMED: dict[str, "Run"] = {}           # entry machine -> the run whose write the proxy gates


def say(tag, **fields):
    with LOCK:
        print(tag, json.dumps(fields, default=str, sort_keys=True), flush=True)


def expect(run, name, cond, detail=""):
    cond = bool(cond)
    with LOCK:
        ROWS.append(dict(seed=run.seed, kind=run.kind, entry=run.entry, name=name, ok=cond, detail=detail))
    say("OK" if cond else "FAIL", seed=run.seed, kind=run.kind, entry=run.entry, name=name, detail=detail)
    return cond


def uptime():
    return os.popen("uptime").read().strip()


# ------------------------------------------------------------------------------------------------ direct reads
def rcall(machine, method, path, body=None, tries=4):
    last = None
    for _ in range(tries):
        try:
            c = http.client.HTTPSConnection(live.ip_of(machine), live.ADMIN_PORT, context=CTX, timeout=60)
            headers = {"Authorization": "Bearer " + KEY, "X-NCA-API-Version": "3", "Content-Type": "application/json"}
            c.request(method, path, body=None if body is None else json.dumps(body), headers=headers)
            r = c.getresponse()
            data = r.read()
            c.close()
            return r.status, (json.loads(data) if data else None)
        except (OSError, http.client.HTTPException) as e:
            last = e
            time.sleep(0.5)
    raise last


def list_all(machine, path):
    items, token = [], None
    while True:
        q = path + ("&" if "?" in path else "?") + "limit=1000" + (f"&page_token={urllib.parse.quote(token)}" if token else "")
        st, js = rcall(machine, "GET", q)
        if st != 200:
            raise RuntimeError(f"{path}: {st}")
        items += js["items"]
        token = js.get("next_page_token")
        if not token:
            return items


def last_event(machine):
    items = list_all(machine, "/v3/events?cursor=0")
    return items[-1]["id"] if items else 0


def fingerprint(method, target, body):
    return hashlib.sha256(f"{method}\n{target}\n".encode() + body).hexdigest().upper()


def receipt(machine, key):
    assert all(c in "0123456789abcdef" for c in key)
    out = live.mx(machine, "sqlite3", "-readonly", "/var/lib/nca/state.db",
                  f"select hex(request_hash)||'|'||response from idempotency where key='{key}';").splitlines()
    if not out:
        return None
    h, _, resp = out[0].partition("|")
    return dict(request_hash=h, response_sha=hashlib.sha256(resp.encode()).hexdigest()[:16], rows=len(out))


def strip_ids(x):
    """The JSON value without any ``request_id`` field."""
    if isinstance(x, dict):
        return {k: strip_ids(v) for k, v in x.items() if k != "request_id"}
    if isinstance(x, list):
        return [strip_ids(v) for v in x]
    return x


# ------------------------------------------------------------------------------------------------------ a run
class Run:
    def __init__(self, seed, kind, entry, timeout, delay):
        self.seed, self.kind, self.entry, self.T, self.delay = seed, kind, entry, timeout, delay
        self.role = "leader" if entry == LEADER else "follower"
        tag = f"i2s{seed}{SHORT[kind]}{entry}"
        self.tag = tag
        self.apps = [tag + s for s in "abc"] if kind == "cluster_deploy3" else ([tag] if kind in
                    ("deploy_create", "deploy_update", "remove", "rollback", "restart") else [])
        self.secret = tag if kind == "secret_rotate" else None
        self.job = tag if kind == "trigger" else None
        self.secret_value = None
        self.method, self.path = {
            "deploy_create": ("POST", "/v3/deploy"), "deploy_update": ("POST", "/v3/deploy"),
            "cluster_deploy3": ("POST", "/v3/deploy"), "remove": ("DELETE", f"/v3/apps/{tag}"),
            "rollback": ("POST", f"/v3/apps/{tag}:rollback"), "restart": ("POST", f"/v3/apps/{tag}:restart"),
            "secret_rotate": ("PUT", f"/v3/secrets/{tag}"), "trigger": ("POST", f"/v3/jobs/{tag}/runs")}[kind]
        self.key = None
        self.lock = threading.Lock()
        self.commit_seen = threading.Event()
        self.t_commit_seen = None
        self.commit_view = None
        self.commit_events = None
        self.log: list[dict] = []        # the requests with the key, in order of arrival
        self.base = {}
        self.since = {}
        self.precondition = {}
        self.t_first_in = None

    # -- what the harness reads
    def view(self, m):
        v = {"rev": rcall(m, "GET", "/v3/cluster/status")[1]["revision"], "apps": {}}
        for a in self.apps:
            st, _ = rcall(m, "GET", f"/v3/apps/{a}")
            if st == 404:
                v["apps"][a] = None
                continue
            hist = [h["id"] for h in list_all(m, f"/v3/apps/{a}/history")]
            v["apps"][a] = dict(history=hist, generation=rcall(m, "GET", f"/v3/apps/{a}/status")[1]["generation"])
        if self.secret:
            st, js = rcall(m, "GET", f"/v3/secrets/{self.secret}")
            v["secret_version"] = js["version"] if st == 200 else None
        if self.job:
            v["runs"] = sorted(r["id"] for r in list_all(m, f"/v3/runs?job_id={self.job}"))
        return v

    def events(self, m):
        out = []
        for e in list_all(m, f"/v3/events?cursor={self.since[m]}"):
            data = e.get("data") or {}
            if (e.get("app_id") in self.apps and self.apps) or (self.job and data.get("job_id") == self.job):
                out.append((e["id"], e["type"], e.get("app_id") or data.get("job_id")))
        return out

    def committed(self, v):
        b = self.base[self.entry]
        if self.kind in ("deploy_create", "deploy_update", "cluster_deploy3", "remove", "rollback"):
            return v["rev"] >= b["rev"] + 1
        if self.kind == "restart":
            return v["apps"][self.apps[0]] is not None and v["apps"][self.apps[0]]["generation"] >= b["apps"][self.apps[0]]["generation"] + 1
        if self.kind == "secret_rotate":
            return (v["secret_version"] or 0) >= (b["secret_version"] or 0) + 1
        return len(v["runs"]) >= 1

    def poll_commit(self):
        end = time.monotonic() + 25
        while time.monotonic() < end:
            try:
                v = self.view(self.entry)
            except Exception:  # noqa: BLE001  (a read that fails is read again)
                time.sleep(0.1)
                continue
            if self.committed(v):
                self.commit_view = v
                try:
                    self.commit_events = self.events(self.entry)
                except Exception:  # noqa: BLE001
                    self.commit_events = None
                self.t_commit_seen = time.time()
                self.commit_seen.set()
                return
            time.sleep(0.03)


# ----------------------------------------------------------------------------------------------------- proxy
class GateEndpoint(E.Endpoint):
    """An Endpoint whose answer kind ``gate`` sends nothing and waits for the client to close the connection."""

    def _answer(self, tls, request) -> bool:
        reply = self._pick(request)
        if reply.kind != "gate":
            tls.sendall(self._wire(reply))
            return reply.close
        info = reply.body
        deadline = time.time() + reply.seconds
        closed = False
        extra = 0
        tls.settimeout(0.05)
        while time.time() < deadline and not self._stop.is_set():
            try:
                chunk = tls.recv(4096)
                if chunk == b"":
                    closed = True
                    break
                extra += len(chunk)
            except (TimeoutError, ssl.SSLWantReadError):
                continue
            except (ssl.SSLError, OSError):
                closed = True
                break
        info.update(client_closed=closed, closed_at=time.time(), bytes_sent_to_client=0, bytes_read_from_client_after=extra)
        return True


class Proxy:
    def __init__(self, machine):
        self.machine, self.host = machine, live.ip_of(machine)
        self.ep = GateEndpoint(cluster_id=CLUSTER_ID)
        with self.ep._lock:
            self.ep._routes = []
        self.ep.on("*", "*", self.forward)

    def forward(self, request):
        t_in = time.time()
        run = ARMED.get(self.machine)
        role = "other"
        ikey = request.header("Idempotency-Key")
        if run and ikey and request.method == run.method and request.path == run.path:
            with run.lock:
                if run.key is None:
                    run.key, role = ikey, "first"
                    run.t_first_in = t_in
                elif ikey == run.key:
                    role = "retry"
        if role == "first":
            threading.Thread(target=run.poll_commit, daemon=True).start()
        released = None
        if role == "retry":
            run.commit_seen.wait(40)
            released = time.time()
        keep = ("idempotency-key", "content-type", "accept", "x-nca-api-version", "x-request-id", "if-match", "user-agent")
        headers = {k: v for k, v in request.headers if k.lower() in keep}
        headers["Authorization"] = "Bearer " + KEY
        conn = http.client.HTTPSConnection(self.host, live.ADMIN_PORT, context=CTX, timeout=120)
        t_fwd = time.time()
        try:
            conn.request(request.method, request.target, body=request.body, headers=headers)
            resp = conn.getresponse()
            status, body = resp.status, resp.read()
            back = {k: v for k, v in resp.getheaders()
                    if k.lower() not in ("content-length", "transfer-encoding", "connection", "keep-alive")}
        finally:
            conn.close()
        t_ans = time.time()
        head = self.ep._head(status, back, {"Content-Length": str(len(body))})
        wire = head + body
        if role != "other":
            entry = dict(role=role, proxy=self.machine, method=request.method, target=request.target, key=ikey, t_in=t_in,
                         t_forward=t_fwd, t_daemon_answer=t_ans, t_released=released, status=status, request_bytes=len(request.body),
                         request_sha=hashlib.sha256(request.body).hexdigest()[:16],
                         fingerprint=fingerprint(request.method, request.target, request.body),
                         answer=body.decode("utf-8", "replace"), answer_request_id=back.get("x-request-id") or back.get("X-Request-Id"),
                         headers_equal_key=ikey == run.key)
            with run.lock:
                run.log.append(entry)
        if role == "first":
            info = entry
            return E.Reply("gate", seconds=run.T + 12, body=info)
        return E.raw(wire)


# ----------------------------------------------------------------------------------------------- docker events
class DockerWatch:
    def __init__(self):
        self.procs = []

    def start(self):
        for m in ("m1", "m2", "m3", "m4"):
            p = subprocess.Popen(["docker", "exec", "-i", live.container(m), "docker", "events", "--filter", "type=container",
                                  "--format", "{{json .}}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            self.procs.append(p)
            threading.Thread(target=self._read, args=(m, p), daemon=True).start()

    def _read(self, m, p):
        for line in p.stdout:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            name = ev.get("Actor", {}).get("Attributes", {}).get("name", "")
            if name.startswith("nca-i2s"):
                with LOCK:
                    DOCKER.append(dict(m=m, t=ev.get("timeNano", 0) / 1e9, action=ev.get("Action"), name=name))

    def stop(self):
        for p in self.procs:
            p.terminate()


# -------------------------------------------------------------------------------------------- one run
def app_spec(app_id, **extra):
    return nca.App(app_id, command=["sh", "-c", "sleep 600"], scale=0, **KW, **extra)


def setup(run, admin):
    """The state the write starts from. Returns False when it could not be made."""
    k = run.kind
    if k in ("deploy_update", "remove"):
        admin.deploy(app_spec(run.apps[0]))
    elif k == "rollback":
        admin.deploy(app_spec(run.apps[0], env={"V": "1"}))
        admin.deploy(app_spec(run.apps[0], env={"V": "2"}))
        run.precondition["first_revision"] = admin.apps.history(run.apps[0])[-1].id
    elif k == "restart":
        d = admin.deploy(nca.App(run.apps[0], command=["sh", "-c", "sleep 600"], scale=1, port=None, **KW))
        d.wait_ready(timeout=150)
    elif k == "secret_rotate":
        admin.secrets.set(run.secret, "first-" + run.tag)
    elif k == "trigger":
        admin.deploy(nca.Job(run.job, command=["sh", "-c", "echo hi"], requires={"nca-test": "none"}, **KW))
    return True


def the_call(run, client):
    k = run.kind
    if k == "deploy_create":
        return client.deploy(app_spec(run.apps[0]))
    if k == "deploy_update":
        return client.deploy(app_spec(run.apps[0], env={"V": "changed"}))
    if k == "cluster_deploy3":
        return client.deploy(*[app_spec(a) for a in run.apps])
    if k == "remove":
        return client.apps.remove(run.apps[0])
    if k == "rollback":
        return client.apps.rollback(run.apps[0], run.precondition["first_revision"])
    if k == "restart":
        return client.apps.restart(run.apps[0])
    if k == "secret_rotate":
        return client.secrets.set(run.secret, run.secret_value)
    return client.jobs.run(run.job)


def result_fields(run, res):
    """The fields of the SDK's result that the record names, as a plain structure."""
    k = run.kind
    if k in ("deploy_create", "deploy_update", "cluster_deploy3", "rollback", "restart"):
        return dict(id=res.id, revision=res.revision, action=res.action,
                    changes=[[c.action, c.kind, c.resource_id] for c in res.changes])
    if k == "remove":
        return dict(changes=[[c.action, c.kind, c.resource_id] for c in res])
    if k == "secret_rotate":
        return dict(name=res.id, version=res.version)
    return dict(id=res.id, revision=res.revision)


def wire_fields(run, w):
    k = run.kind
    if k in ("deploy_create", "deploy_update", "cluster_deploy3", "rollback", "restart"):
        return dict(id=w["id"], revision=w["revision"], action=w["action"],
                    changes=[[c["action"], c["kind"], c["resource_id"]] for c in w.get("changes", [])])
    if k == "remove":
        return dict(changes=[[c["action"], c["kind"], c["resource_id"]] for c in w.get("changes", [])])
    if k == "secret_rotate":
        return dict(name=w["name"], version=w["version"])
    return dict(id=w["id"], revision=w.get("revision"))


def effects(run, v):
    """The number of effects the entry controller's view shows against the base (the measure of the record)."""
    b = run.base[run.entry]
    k = run.kind
    if k in ("deploy_create", "deploy_update", "cluster_deploy3", "remove", "rollback"):
        return v["rev"] - b["rev"]
    if k == "restart":
        return v["apps"][run.apps[0]]["generation"] - b["apps"][run.apps[0]]["generation"]
    if k == "secret_rotate":
        return v["secret_version"] - b["secret_version"]
    return len(v["runs"])


def expected_state(run, orig, v, b):
    """Why ``v`` is the state after exactly one effect. Returns a list of problems (empty when it is)."""
    bad = []
    k = run.kind
    if effects(run, v) != 1:
        bad.append(f"effects {effects(run, v)}")
    if k in ("deploy_create", "deploy_update", "cluster_deploy3", "remove", "rollback"):
        if orig.get("revision") != b["rev"] + 1:
            bad.append(f"original answer revision {orig.get('revision')} != {b['rev']}+1")
    if k == "deploy_create":
        h = v["apps"][run.apps[0]]
        if not h or h["history"] != [orig["revision"]]:
            bad.append(f"history {h and h['history']}")
    elif k == "deploy_update":
        h = v["apps"][run.apps[0]]
        if not h or len(h["history"]) != 2 or h["history"][0] != orig["revision"]:
            bad.append(f"history {h and h['history']}")
    elif k == "cluster_deploy3":
        for a in run.apps:
            h = v["apps"][a]
            if not h or h["history"] != [orig["revision"]]:
                bad.append(f"history of {a} {h and h['history']}")
    elif k == "remove":
        if v["apps"][run.apps[0]] is not None or orig.get("removed") is not True:
            bad.append(f"app present {v['apps'][run.apps[0]] is not None}, removed {orig.get('removed')}")
    elif k == "rollback":
        h = v["apps"][run.apps[0]]
        if not h or len(h["history"]) != 3 or h["history"][0] != orig["revision"]:
            bad.append(f"history {h and h['history']}")
        if h and h["generation"] != b["apps"][run.apps[0]]["generation"] + 1:
            bad.append(f"generation {h['generation']} vs base {b['apps'][run.apps[0]]['generation']}")
    elif k == "restart":
        if v["rev"] != b["rev"]:
            bad.append(f"revision {v['rev']} != {b['rev']}")
    elif k == "secret_rotate":
        if orig.get("version") != b["secret_version"] + 1 or v["secret_version"] != orig.get("version"):
            bad.append(f"version {v['secret_version']}, answer {orig.get('version')}, base {b['secret_version']}")
    elif k == "trigger":
        if v["runs"] != [orig["id"]]:
            bad.append(f"runs {v['runs']} vs answer {orig['id']}")
    return bad


def execute(run, proxies, admin, seed_rng):
    ok_setup = False
    try:
        ok_setup = setup(run, admin)
        if run.kind == "secret_rotate":
            run.secret_value = "second-" + hashlib.sha256(f"{run.tag}-{seed_rng.random()}".encode()).hexdigest()[:24]
        time.sleep(0.6)
        for m in CONTROLLERS:
            run.since[m] = last_event(m)
        run.base = {m: run.view(m) for m in CONTROLLERS}
        if len({json.dumps(v, sort_keys=True) for v in run.base.values()}) != 1:
            time.sleep(1.5)
            run.base = {m: run.view(m) for m in CONTROLLERS}
        agree = len({json.dumps(v, sort_keys=True) for v in run.base.values()}) == 1
        expect(run, "pre the state before the write is the same on the 3 controllers", ok_setup and agree,
               f"revision {[run.base[m]['rev'] for m in CONTROLLERS]}")
    except Exception as e:  # noqa: BLE001
        expect(run, "pre the state before the write is the same on the 3 controllers", False, f"{type(e).__name__}: {e}")
        return None
    time.sleep(run.delay)
    # ---- the write, response lost
    proxy = proxies[run.entry]
    ARMED[run.entry] = run
    client = nca.Cluster(proxy.ep.url, api_key=proxy.ep.api_key, timeout=run.T)
    t0 = time.time()
    exc, res = None, None
    try:
        res = the_call(run, client)
    except Exception as e:  # noqa: BLE001
        exc = e
    t1 = time.time()
    client.close()
    ARMED.pop(run.entry, None)
    firsts = [e for e in run.log if e["role"] == "first"]
    retries = [e for e in run.log if e["role"] == "retry"]
    first = firsts[0] if firsts else None
    retry = retries[0] if retries else None
    rec = dict(seed=run.seed, kind=run.kind, entry=run.entry, role=run.role, leader=LEADER, client_timeout=run.T, client_delay=round(run.delay, 3),
               apps=run.apps, job=run.job, secret=run.secret, call_t0=t0, call_t1=t1, exception=repr(exc)[:300] if exc else None,
               t_first_in=run.t_first_in, t_commit_seen=run.t_commit_seen, requests_with_key=[{k: v for k, v in e.items() if k != "answer"} for e in run.log],
               first_answer=first and first["answer"], retry_answer=retry and retry["answer"], base=run.base, commit_view=run.commit_view,
               load_start=uptime())
    expect(run, "R1 the SDK call returned a result", exc is None and res is not None, repr(exc)[:200] if exc else "returned")
    # R2: two requests with the key, first answered by the daemon and never delivered, retry identical
    r2 = bool(len(run.log) == 2 and first and retry and first["status"] in (200, 201) and retry["status"] in (200, 201)
              and first["key"] == retry["key"] and first["method"] == retry["method"] and first["target"] == retry["target"]
              and first["request_sha"] == retry["request_sha"] and first["fingerprint"] == retry["fingerprint"]
              and first.get("bytes_sent_to_client") == 0 and first.get("client_closed") and first.get("bytes_read_from_client_after") == 0
              and first.get("closed_at", 1e18) < retry["t_in"] + 0.001)
    expect(run, "R2 the daemon answered the first request, no byte of it reached the client, the client closed, the SDK retried once with the same key and body", r2,
           f"requests with the key {len(run.log)}, first status {first and first['status']}, bytes delivered {first and first.get('bytes_sent_to_client')}, client closed "
           f"{first and first.get('client_closed')} after {first and round(first.get('closed_at', 0) - first['t_in'], 2)} s (timeout {run.T}), retry status {retry and retry['status']}, "
           f"same key {first and retry and first['key'] == retry['key']}, same body {first and retry and first['request_sha'] == retry['request_sha']}")
    # R3: the commit was seen in the state before the retry was sent to the daemon
    r3 = (run.t_commit_seen is not None and first is not None and retry is not None and run.t_first_in <= run.t_commit_seen
          and run.t_commit_seen <= retry["t_forward"] and first["t_daemon_answer"] >= run.t_first_in)
    expect(run, "R3 the commit was seen in the state (entry controller) before the retry was forwarded", r3,
           f"first request in at +0.000 s, commit seen at +{run.t_commit_seen and round(run.t_commit_seen - run.t_first_in, 3)} s, daemon answered the first at "
           f"+{first and round(first['t_daemon_answer'] - run.t_first_in, 3)} s, retry arrived at +{retry and round(retry['t_in'] - run.t_first_in, 3)} s and was forwarded at "
           f"+{retry and round(retry['t_forward'] - run.t_first_in, 3)} s")
    # R4: the retry's body equals the original response apart from the request ID
    try:
        orig = json.loads(first["answer"]) if first else None
        again = json.loads(retry["answer"]) if retry else None
    except ValueError:
        orig = again = None
    same_json = orig is not None and strip_ids(orig) == strip_ids(again)
    same_bytes = first is not None and retry is not None and first["answer"] == retry["answer"]
    expect(run, "R4 the retry's body equals the original response apart from the request ID", same_json,
           f"JSON equal without request_id {same_json}, byte-identical {same_bytes}, X-Request-Id first {first and first['answer_request_id']} retry {retry and retry['answer_request_id']}")
    rec.update(same_json=same_json, same_bytes=same_bytes)
    # R5: the SDK's result carries the original's identifiers
    try:
        r5 = res is not None and orig is not None and result_fields(run, res) == wire_fields(run, orig)
        detail = f"result {result_fields(run, res) if res is not None else None} wire {wire_fields(run, orig) if orig else None}"
    except Exception as e:  # noqa: BLE001
        r5, detail = False, f"{type(e).__name__}: {e}"
    expect(run, "R5 the SDK's result has the same id, revision, action and changes (or run, secret version) as the original response", r5, detail)
    # R6/R7/R8: state
    try:
        time.sleep(1.5)
        s1 = {m: run.view(m) for m in CONTROLLERS}
        if run.kind == "restart":
            dep = orig["id"] if orig else None
            end = time.monotonic() + 150
            while dep and time.monotonic() < end:
                st, js = rcall(run.entry, "GET", f"/v3/deployments/{dep}")
                if st == 200 and js.get("state") == "ready":
                    break
                time.sleep(1)
            time.sleep(2)
        else:
            time.sleep(2)
        s2 = {m: run.view(m) for m in CONTROLLERS}
        ev2 = {m: run.events(m) for m in CONTROLLERS}
        cv = run.commit_view
        problems = []
        for name, views in (("commit seen", {run.entry: cv}), ("after retry", s1), ("settled", s2)):
            for m, v in views.items():
                if v is None:
                    problems.append(f"{name} {m}: no view")
                    continue
                bad = expected_state(run, orig or {}, v, run.base[m])
                if bad:
                    problems.append(f"{name} {m}: {'; '.join(bad)}")
        same_as_commit = all(json.dumps(v, sort_keys=True) == json.dumps(cv, sort_keys=True) for v in list(s1.values()) + list(s2.values())) if cv else False
        if not same_as_commit:
            problems.append("the view after the retry or settled differs from the view when the commit was seen")
        expect(run, "R6 exactly one effect, on each of the 3 controllers, when the commit was seen, after the retry and settled",
               not problems, f"effects at commit {cv and effects(run, cv)}, after retry {[effects(run, v) for v in s1.values()]}, settled {[effects(run, v) for v in s2.values()]}"
                             f"{'; ' + ' | '.join(problems[:4]) if problems else ''}")
        rec.update(effects_commit=cv and effects(run, cv), effects_retry=[effects(run, v) for v in s1.values()], effects_settled=[effects(run, v) for v in s2.values()],
                   views_after_retry=s1, views_settled=s2, events=ev2)
        # events: the same on the 3 controllers; for a restart one rollout
        evs_equal = len({json.dumps(v) for v in ev2.values()}) == 1
        types = [t for _, t, _ in ev2[run.entry]]
        extra = ""
        ok7 = evs_equal
        if run.kind == "restart":
            app = run.apps[0]
            with LOCK:
                creates = [d for d in DOCKER if d["name"].startswith(f"nca-{app}-") and d["action"] == "create"]
                acts = sorted((d["m"], d["action"]) for d in DOCKER if d["name"].startswith(f"nca-{app}-"))
            rec["docker_actions"] = acts
            ok7 = ok7 and types.count("pod.draining") == 1 and types.count("pod.started") == 1 and len(creates) == 2
            extra = f", pod.draining {types.count('pod.draining')}, pod.started {types.count('pod.started')}, containers created for the app {len(creates)} (the first pod and the restart's)"
        else:
            ok7 = ok7 and run.commit_events is not None and ev2[run.entry] == run.commit_events
            extra = f", entry controller's events when the commit was seen {run.commit_events}"
        expect(run, "R7 the events of the app (or job) are the same on the 3 controllers" + (" and show one rollout" if run.kind == "restart" else ""), ok7,
               f"events {types if run.kind != 'restart' else dict((t, types.count(t)) for t in set(types))} equal on 3 controllers {evs_equal}{extra}")
        # R8: the receipt of the key on the 3 controllers
        recs = {m: receipt(m, run.key) for m in CONTROLLERS} if run.key else {}
        r8 = bool(recs) and all(r and r["rows"] == 1 and first and r["request_hash"] == first["fingerprint"] for r in recs.values()) \
            and len({r["response_sha"] for r in recs.values() if r}) == 1
        expect(run, "R8 one receipt of the key on each controller, with the request's fingerprint", r8,
               f"receipts {[(m, bool(r), r and r['request_hash'] == (first or {}).get('fingerprint')) for m, r in recs.items()]}")
        rec["receipts"] = {m: r for m, r in recs.items()}
    except Exception as e:  # noqa: BLE001
        import traceback
        expect(run, "R6 exactly one effect, on each of the 3 controllers, when the commit was seen, after the retry and settled", False, f"{type(e).__name__}: {e}")
        say("TRACE", seed=run.seed, kind=run.kind, entry=run.entry, trace=traceback.format_exc()[-1200:])
    rec["load_end"] = uptime()
    return rec


def cleanup(run):
    try:
        if run.job:
            for r in list_all("m1", f"/v3/runs?job_id={run.job}"):
                rcall("m1", "POST", f"/v3/runs/{r['id']}:cancel", {})
            rcall("m1", "DELETE", f"/v3/jobs/{run.job}")
        for a in run.apps:
            rcall("m1", "DELETE", f"/v3/apps/{a}")
        if run.secret:
            rcall("m1", "DELETE", f"/v3/secrets/{run.secret}")
    except Exception as e:  # noqa: BLE001
        say("CLEANUP-FAILED", tag=run.tag, error=f"{type(e).__name__}: {e}")


def main():
    global CLUSTER_ID, LEADER
    admin0 = nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=KEY)
    st = admin0.status()
    CLUSTER_ID = rcall("m1", "GET", "/v3/cluster/status")[1]["id"]
    LEADER = "m" + str(int(st.leader_id, 16))
    voters = ["m" + str(int(v, 16)) for v in st.voter_ids]
    admin0.close()
    seeds = [int(s) for s in ARGS.seed_list.split(",")] if ARGS.seed_list else list(range(1, ARGS.seeds + 1))
    binary = live.mx("m1", "sha256sum", "/usr/local/bin/nca").split()[0]
    say("START", seeds=seeds, kinds=KINDS, entries=CONTROLLERS, leader=LEADER, voters=voters, quorum=st.quorum_available, binary_sha256_prefix=binary[:16],
        version=live.mx("m1", "nca", "--version").strip(), sdk=nca.__version__, python=sys.version.split()[0], uptime=uptime())
    with LOCK:
        ROWS.append(dict(seed=0, kind="preflight", entry="-", name="preflight: 3 voters, quorum", ok=sorted(voters) == sorted(["m1", "m2", "m4"]) and st.quorum_available, detail=f"voters {voters}"))
    docker = DockerWatch()
    docker.start()
    time.sleep(2)
    proxies = {m: Proxy(m) for m in CONTROLLERS}
    for p in proxies.values():
        p.ep.start()
    try:
        for seed in seeds:
            rng = random.Random(seed)
            combos = [(k, e) for k in KINDS for e in CONTROLLERS]
            rng.shuffle(combos)
            plan = [(k, e, rng.choice(TIMEOUTS), rng.uniform(0, 0.5)) for k, e in combos]
            if ARGS.only:
                osd, okd, oen = ARGS.only.split(":")
                plan = [p for p in plan if (str(seed), p[0], p[1]) == (osd, okd, oen)]
            say("SEED", seed=seed, order=[(k, e, t, round(d, 3)) for k, e, t, d in plan], leader=LEADER, uptime=uptime())
            admin = nca.Cluster(f"https://{live.ip_of(CONTROLLERS[rng.randrange(len(CONTROLLERS))])}:{live.ADMIN_PORT}", api_key=KEY)
            try:
                for kind, entry, T, delay in plan:
                    run = Run(seed, kind, entry, T, delay)
                    rec = execute(run, proxies, admin, rng)
                    if rec:
                        RUNS.append(rec)
                    cleanup(run)
            finally:
                admin.close()
        time.sleep(2)
        end = nca.Cluster(f"https://{live.ip_of('m1')}:{live.ADMIN_PORT}", api_key=KEY)
        e = end.status()
        end.close()
        with LOCK:
            ROWS.append(dict(seed=0, kind="end", entry="-", name="the leader did not change during the run", ok=e.leader_id == st.leader_id and e.quorum_available,
                             detail=f"leader {st.leader_id} -> {e.leader_id}"))
    finally:
        for p in proxies.values():
            p.ep.stop()
        docker.stop()
    with gzip.open(OUT / "runs.jsonl.gz", "wt") as f:
        for r in RUNS:
            f.write(json.dumps(r, default=str) + "\n")
    with gzip.open(OUT / "docker-events.jsonl.gz", "wt") as f:
        for d in sorted(DOCKER, key=lambda d: d["t"]):
            f.write(json.dumps(d) + "\n")
    with open(OUT / "cases.tsv", "w") as f:
        f.write("seed\tkind\tentry\texpectation\tok\tdetail\n")
        for r in ROWS:
            f.write(f"{r['seed']}\t{r['kind']}\t{r['entry']}\t{r['name']}\t{int(r['ok'])}\t{r['detail']}\n".replace("\r", ""))
    names = sorted({r["name"] for r in ROWS})
    say("SUMMARY-BY-EXPECTATION", **{n: f"{sum(r['ok'] for r in ROWS if r['name'] == n)} of {sum(1 for r in ROWS if r['name'] == n)}" for n in names})
    for kind in KINDS:
        per = {}
        for ent in CONTROLLERS:
            rows = [r for r in ROWS if r["kind"] == kind and r["entry"] == ent]
            per[ent] = f"{sum(r['ok'] for r in rows)} of {len(rows)}"
        eff = sorted({(r["entry"], str(r.get("effects_settled"))) for r in RUNS if r["kind"] == kind})
        say("SUMMARY-KIND", kind=kind, expectations_held=per, settled_effects_seen=sorted({str(r.get("effects_settled")) for r in RUNS if r["kind"] == kind}))
    fails = [r for r in ROWS if not r["ok"]]
    say("END", runs=len(RUNS), uptime=uptime())
    print(f"{'PASS' if not fails else 'FAIL'}: {len(fails)} failures of {len(ROWS)} expectations over {len(RUNS)} runs")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
