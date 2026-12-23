#!/usr/bin/env python3
"""SEC-029 live check: token revocation applies within 5 s. See expectations.md.

    check.py enroll N              enrol the N idle machines of the fleet (7: 3 voters, 2 standbys, 2 members; 3: voters)
    check.py seeds OUT SEEDS       the record's seeds on the 7-machine cluster
    check.py revive OUT            after the seeds: restart every daemon and try every revoked key
    check.py live OUT              once per machine on the 3-machine cluster, with the CLI

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK (shared/restore_lib.py). No key or token is printed or written
to OUT; token ids and sha256 prefixes only.
"""

from __future__ import annotations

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
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
sys.path.insert(0, str(HERE.parents[4] / "sdk" / "python" / "src"))
sys.dont_write_bytecode = True
import restore_lib as R  # noqa: E402
from nabedra_container_apps import App, Cluster  # noqa: E402

RATE, THREADS = 50, 64
# The two standbys are machines beside the record's five: they are probed at a tenth of the rate, so that the five get
# the record's load (see expectations.md, changes after the shake-out).
STANDBYS, STANDBY_RATE = ("m4", "m5"), 5


def rate_of(machine, machines):
    return STANDBY_RATE if len(machines) == 7 and machine in STANDBYS else RATE
IMAGE = f"{R.REGISTRY}/live/busybox:stable"
LOGS_APP, MARK_APP = "sec029-logs", "sec029-mark"
FAILURES: list[str] = []
RETRIES = [0]


def say(*parts):
    print(*parts, flush=True)


def uptime() -> str:
    return subprocess.run(["uptime"], capture_output=True, text=True).stdout.strip()


def expect(name, ok, detail=""):
    say(f"{'ok  ' if ok else 'FAIL'} {name}{': ' + detail if detail else ''}")
    if not ok:
        FAILURES.append(name)
    return ok


def admin_key() -> str:
    return R.read_key("admin")


class Admin:
    """Admin calls of the harness: a 503 while the cluster elects is sent again for up to 30 s and counted."""

    def __init__(self, machine):
        self.api = R.Api(R.ip(machine), admin_key())

    def call(self, method, path, body=None, params=None, headers_key=None):
        end = time.time() + 30
        while True:
            try:
                status, answer = self.api.call(method, path, params, body)
            except (OSError, http.client.HTTPException) as error:
                status, answer = 0, type(error).__name__
            if status not in (0, 503) or time.time() > end:
                return status, answer
            RETRIES[0] += 1
            time.sleep(1)

    def get(self, path, params=None):
        status, answer = self.call("GET", path, params=params)
        if status != 200:
            raise RuntimeError(f"GET {path} -> {status} {str(answer)[:200]}")
        return answer


def raw(machine, ctx, method, path, bearer, body=None, key=None):
    """One request: (status, error code, parsed body)."""
    conn = http.client.HTTPSConnection(R.ip(machine), 7400, context=ctx, timeout=30)
    headers = {"Authorization": "Bearer " + bearer, "X-NCA-API-Version": "3"}
    data = None
    if body is not None or method == "POST":
        data = json.dumps(body if body is not None else {}).encode()
        headers["Content-Type"] = "application/json"
    if key:
        headers["Idempotency-Key"] = key
    try:
        conn.request(method, path, body=data, headers=headers)
        response = conn.getresponse()
        answer = json.loads(response.read() or b"null")
        code = answer["error"]["code"] if isinstance(answer, dict) and "error" in answer else None
        return response.status, code, answer
    finally:
        conn.close()


# ---- fixtures -------------------------------------------------------------------------------------------------------

def spec(app_id, scale):
    """A portless app no machine can place (no machine has the label), so a scale flip starts no container."""
    return App(app_id, image=IMAGE, port=None, command=["sleep", "3600"], reserved_cpu=0.01, reserved_memory="16Mi",
               stop_timeout="1s", requires={"sec029": "nowhere"}, scale=scale).to_dict()


def logs_spec():
    return App(LOGS_APP, image=IMAGE, port=None, command=["sh", "-c", "while true; do echo tick; sleep 0.2; done"],
               reserved_cpu=0.05, reserved_memory="16Mi", stop_timeout="1s", scale=1).to_dict()


def fixtures(machines):
    admin = Admin("m1")
    resources = [{"kind": "app", "spec": logs_spec()}, {"kind": "app", "spec": spec(MARK_APP, 1)}]
    resources += [{"kind": "app", "spec": spec(f"sec029-w-{m}", 1)} for m in machines]
    status, answer = admin.call("POST", "/v3/deploy", {"resources": resources})
    if status != 200:
        raise RuntimeError(f"fixtures: {status} {str(answer)[:300]}")

    def pod_logs():
        return any(p["state"] == "ready" for p in admin.get(f"/v3/apps/{LOGS_APP}/pods")["items"])

    if not R.wait_until("log pod running", pod_logs, 240):
        raise RuntimeError("fixtures: the log pod did not run")


def topology(machines):
    admin = Admin("m1")
    status = admin.get("/v3/cluster/status")
    listed = {m["address"].split(":")[0]: m for m in admin.get("/v3/machines", {"limit": 1000})["items"]}
    topo = {}
    for m in machines:
        record = listed[R.ip(m)]
        topo[m] = {"id": record["id"], "role": record["role"], "voter": record["id"] in status["voter_ids"],
                   "raft_role": record.get("raft_role"), "state": record["state"],
                   "leader": record["id"] == status.get("leader_id")}
    return topo


def check_topology(topo):
    voters = [m for m, t in topo.items() if t["voter"]]
    standbys = [m for m, t in topo.items() if t["raft_role"] == "learner"]
    members = [m for m, t in topo.items() if not t["voter"] and t["raft_role"] is None]
    active = all(t["state"] == "active" for t in topo.values())
    want = (["m1", "m2", "m3"], ["m4", "m5"], ["m6", "m7"]) if len(topo) == 7 else (["m1", "m2", "m3"], [], [])
    return (voters, standbys, members) == want and active, f"voters {voters}, standbys {standbys}, members {members}"


# ---- enrolment ------------------------------------------------------------------------------------------------------

def enroll(n):
    key = R.init_cluster("m1", R.P, tag="admin")
    api = R.Api(R.ip("m1"), key)
    for i in range(2, n + 1):
        machine = f"m{i}"
        rc, token = R.nca("m1", "machine", "invite", "--role", "controller", "--expires-in", "15m")
        if rc or not isinstance(token, dict):
            raise RuntimeError(f"invite failed (exit {rc})")
        rc, body = R.nca(machine, "join", "--peer", f"{R.ip('m1')}:7400", "--token-stdin", "--advertise",
                         f"{R.ip(machine)}:7400", input=(token["value"] + "\n").encode(), timeout=300)
        if rc:
            raise RuntimeError(f"join of {machine} failed: {str(body)[:200]}")
        R.wait_until(f"{machine} active", lambda: R.machines_active(api, i), 240, log=say)
        if i == 3:
            R.wait_until("3 voters", lambda: len(api.get("/v3/cluster/status")["voter_ids"]) == 3, 300, log=say)
        if i == 5:
            R.wait_until("2 standbys", lambda: sum(m.get("raft_role") == "learner" for m in api.items("/v3/machines")) == 2,
                         300, log=say)
    time.sleep(10)
    machines = [f"m{i}" for i in range(1, n + 1)]
    ok, detail = check_topology(topology(machines))
    say(("enrolled: " if ok else "WRONG TOPOLOGY: ") + detail)
    if not ok:
        raise SystemExit(2)
    fixtures(machines)
    say("fixtures ready;", uptime())


# ---- streams --------------------------------------------------------------------------------------------------------

class Stream:
    """Common record of one held stream: data arrival times and when (and how) it ended."""

    def __init__(self, machine, kind):
        self.machine, self.kind = machine, kind
        self.lines: list[float] = []
        self.marks: list[float] = []
        self.opened = None
        self.closed = None
        self.how = None
        self.stopping = False

    def data(self, text):
        now = time.time()
        self.lines.append(now)
        if MARK_APP in text:
            self.marks.append(now)

    def end(self, how):
        if not self.stopping and self.closed is None:
            self.closed, self.how = time.time(), how


class RawStream(Stream):
    def __init__(self, machine, kind, ctx, token, path):
        super().__init__(machine, kind)
        self.conn = http.client.HTTPSConnection(R.ip(machine), 7400, context=ctx, timeout=120)
        self.conn.request("GET", path, headers={"Authorization": "Bearer " + token, "X-NCA-API-Version": "3"})
        self.sock = self.conn.sock
        self.response = self.conn.getresponse()
        self.opened = self.response.status
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        try:
            while True:
                line = self.response.readline()
                if not line:
                    return self.end("end of stream")
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                if text.startswith('{"error"'):
                    return self.end("error line " + str(json.loads(text)["error"]["code"]))
                self.data(text)
        except Exception as error:  # noqa: BLE001 - a reset or a truncated chunk closes the stream
            self.end(type(error).__name__)

    def stop(self):
        self.stopping = True
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.thread.join(5)


class SdkWatch(Stream):
    def __init__(self, machine, ca_key_cluster, token):
        super().__init__(machine, "cluster.watch()")
        self.cluster = Cluster(f"https://{R.ip(machine)}:7400", api_key=token)
        self.watch = self.cluster.watch()
        self.opened = 200
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        try:
            for event in self.watch:
                self.data(str(event))
            self.end("iteration ended")
        except Exception as error:  # noqa: BLE001 - the class of the error is the observation
            self.end(type(error).__name__)

    def stop(self):
        self.stopping = True
        self.watch.close()
        self.thread.join(5)
        self.cluster.close()


class CliStream(Stream):
    def __init__(self, machine, kind, context, args):
        super().__init__(machine, kind)
        self.context = context
        self.process = subprocess.Popen(["docker", "exec", "-i", R.ctr(machine), "nca", "--json", "--context", context, *args],
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
        self.opened = 200
        self.stderr = ""
        self.thread = threading.Thread(target=self.read, daemon=True)
        self.thread.start()

    def read(self):
        for line in self.process.stdout:
            text = line.decode(errors="replace").strip()
            if text:
                self.data(text)
        self.stderr = self.process.stderr.read().decode(errors="replace").strip()[:200]
        rc = self.process.wait()
        self.end(f"exit {rc}: {self.stderr}")

    def stop(self):
        self.stopping = True
        # killing `docker exec` leaves the CLI running in the machine: end it there
        R.mx(self.machine, "sh", "-c",
             "for p in /proc/[0-9]*; do tr '\\0' ' ' <$p/cmdline 2>/dev/null | grep -q -- \"^nca --json --context " +
             self.context + " \" && kill ${p#/proc/}; done; true")
        self.process.kill()
        self.thread.join(5)


# ---- one revocation ---------------------------------------------------------------------------------------------------

def issue_token(machine, ctx):
    """An admin key, created and confirmed with raw requests so that the creation request can be replayed later."""
    idem = str(uuid.uuid4())
    body = {"scope": "admin", "expires_in": None}
    status, code, answer = raw(machine, ctx, "POST", "/v3/tokens", admin_key(), body, key=idem)
    if status >= 300:
        raise RuntimeError(f"token create: {status} {code}")
    status, code, _ = raw(machine, ctx, "POST", f"/v3/tokens/{answer['id']}:confirm", admin_key(), key=str(uuid.uuid4()))
    if status >= 300:
        raise RuntimeError(f"token confirm: {status} {code}")
    return answer["id"], answer["value"], idem


def one_revocation(label, rng_seed, machines, answering, ctx, ca, cli_mode, hold):
    rng = random.Random(rng_seed)
    token_id, token, idem = issue_token("m1", ctx)
    digest = hashlib.sha256(token.encode()).hexdigest()[:12]
    topo = topology(machines)
    ok, detail = check_topology(topo)
    leader = next((m for m, t in topo.items() if t["leader"]), None)
    admin_answering = Cluster(f"https://{R.ip(answering)}:7400", api_key=admin_key())
    admin_answering.tokens.list()  # connected and handshaken before the timed call
    jitter = rng.uniform(0.0, 1.0)
    say(f"=== {label}: token {token_id} sha256 {digest}, answering endpoint {answering}, leader {leader}; {detail}; {uptime()}")

    streams: list[Stream] = []
    context = f"bl29-{label.replace(' ', '')}"
    for m in machines:
        if cli_mode:
            rc, out, err = R.mx(m, "nca", "context", "add", context, "--endpoint", f"https://{R.ip(m)}:7400",
                                "--api-key-stdin", input=(token + "\n").encode())
            if rc:
                raise RuntimeError(f"context add on {m}: exit {rc}")
            streams.append(CliStream(m, "nca app logs --follow", context, ["app", "logs", LOGS_APP, "--follow"]))
            streams.append(CliStream(m, "nca events --follow", context, ["events", "--follow"]))
        else:
            streams.append(RawStream(m, "events follow", ctx, token, "/v3/events?follow=true"))
            streams.append(RawStream(m, "app logs follow", ctx, token, f"/v3/apps/{LOGS_APP}/logs?follow=true&tail=1"))
        streams.append(SdkWatch(m, None, token))
    time.sleep(3.0 if cli_mode else 1.0)

    start = time.time() + 1.0
    lanes = {}
    for m in machines:
        lane = subprocess.Popen([sys.executable, "-B", str(HERE / "lane.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        config = {"host": R.ip(m), "ca": ca, "token": token, "rate": rate_of(m, machines), "threads": THREADS, "start": start,
                  "specs": [spec(f"sec029-w-{m}", 1), spec(f"sec029-w-{m}", 2)], "tag": f"sec029-{label}-{m}-{digest}"}
        lane.stdin.write((json.dumps(config) + "\n").encode())
        lane.stdin.flush()
        lanes[m] = lane
    out_chunks = {m: [] for m in machines}
    drains = [threading.Thread(target=lambda m=m: out_chunks[m].append(lanes[m].stdout.read()), daemon=True) for m in machines]
    for drain in drains:
        drain.start()

    time.sleep(max(0.0, start + 4.0 + jitter - time.time()))
    t_call = time.time()
    if cli_mode:
        rc, out, err = R.mx(answering, "nca", "--json", "--context", "local", "token", "revoke", token_id)
        t = time.time()
        if rc:
            raise RuntimeError(f"revoke: exit {rc}: {err.decode(errors='replace')[:200]}")
        revoke_answer = out.decode(errors="replace").strip()[:100]
    else:
        admin_answering.tokens.revoke(token_id)
        t = time.time()
        revoke_answer = "returned"
    for lane in lanes.values():
        lane.stdin.write(f"{t + 8.0}\n".encode())
        lane.stdin.flush()

    time.sleep(max(0.0, t + 6.0 - time.time()))
    mark_t = time.time()
    status, _ = Admin(answering).call("POST", "/v3/deploy",
                                      {"resources": [{"kind": "app", "spec": spec(MARK_APP, 2 - rng_seed % 2)}]})
    status2, _ = Admin(answering).call("POST", "/v3/deploy",
                                       {"resources": [{"kind": "app", "spec": spec(MARK_APP, 1 + rng_seed % 2)}]})
    time.sleep(max(0.0, t + 10.0 - time.time()))
    results = {}
    for m in machines:
        lanes[m].wait(timeout=60)
    for drain in drains:
        drain.join(10)
    for m in machines:
        results[m] = json.loads(out_chunks[m][0])
    history = {}
    admin = Admin("m1")
    for m in machines:
        history[m] = admin.get(f"/v3/apps/sec029-w-{m}/history", {"limit": 100})["items"]
    if hold > 10.0:
        time.sleep(max(0.0, t + hold - time.time()))
    observed_until = time.time()
    for stream in streams:
        stream.stopping = True  # all first: ending a machine's CLI streams ends both at once
    for stream in streams:
        stream.stop()
    admin_answering.close()

    record = {"label": label, "seed": rng_seed, "token_id": token_id, "token_sha256_12": digest, "answering": answering,
              "leader": leader, "topology": topo, "start": start, "t_call": t_call, "t": t, "revoke_answer": revoke_answer,
              "revoke_ms": round((t - t_call) * 1000, 1), "marker_sent": mark_t, "marker_status": [status, status2], "observed_until": observed_until,
              "uptime_end": uptime(), "machines": {}, "streams": []}
    for m in machines:
        rows = results[m]
        ok_rows = [r for r in rows if 200 <= r[3] < 300]
        before = [r for r in rows if r[1] < t_call]
        after = [r for r in rows if r[1] >= t]
        late = [r for r in rows if r[1] > t + 5.0]
        unauth = [r for r in rows if r[3] == 401 and r[4] == "unauthenticated"]
        span = [r for r in rows if start + 1.0 <= r[1] < t_call]
        committed = [r for r in ok_rows if start + 1.0 <= r[2] < t_call]
        latency = sorted(r[2] - r[1] for r in ok_rows if r[2] < t_call)
        codes_after = {}
        for r in after:
            codes_after[f"{r[3]} {r[4]}"] = codes_after.get(f"{r[3]} {r[4]}", 0) + 1
        codes_before = {}
        for r in before:
            codes_before[f"{r[3]} {r[4]}"] = codes_before.get(f"{r[3]} {r[4]}", 0) + 1
        newest = max((h["created_at"] for h in history[m]), default=None)
        record["machines"][m] = {
            "sent": len(rows),
            "rate_offered": rate_of(m, machines),
            "rate_before_t": round(len(span) / max(0.001, t_call - start - 1.0), 1),
            "rate_succeeded_before_t": round(len(committed) / max(0.001, t_call - start - 1.0), 1),
            "latency_ms_p50_p95_max": [round(latency[int((len(latency) - 1) * q)] * 1000) for q in (0.5, 0.95, 1.0)] if latency else None,
            "rate_after_t": round(len([r for r in rows if t <= r[1] < t + 7.5]) / 7.5, 1),
            "success_before_t": len([r for r in ok_rows if r[2] < t]),
            "codes_before_revoke": codes_before,
            "sent_after_t": len(after),
            "success_sent_after_t": len([r for r in after if 200 <= r[3] < 300]),
            "success_answered_after_t": len([r for r in ok_rows if r[2] >= t]),
            "codes_sent_after_t": codes_after,
            "last_success_sent_ms": round((max(r[1] for r in ok_rows) - t) * 1000, 1) if ok_rows else None,
            "last_success_answered_ms": round((max(r[2] for r in ok_rows) - t) * 1000, 1) if ok_rows else None,
            "first_401_sent_ms": round((min(r[1] for r in unauth) - t) * 1000, 1) if unauth else None,
            "first_401_answered_ms": round((min(r[2] for r in unauth) - t) * 1000, 1) if unauth else None,
            "sent_over_5s": len(late),
            "not_401_over_5s": len([r for r in late if not (r[3] == 401 and r[4] == "unauthenticated")]),
            "newest_revision_ms": None if newest is None else newest - round(t * 1000),
            "revisions_kept": len(history[m]),
        }
    for s in streams:
        record["streams"].append({
            "machine": s.machine, "kind": s.kind, "opened": s.opened,
            "lines_before_t": len([x for x in s.lines if x < t]),
            "closed_ms": None if s.closed is None else round((s.closed - t) * 1000, 1), "how": s.how,
            "lines_after_t": len([x for x in s.lines if x >= t]),
            "lines_after_5s": len([x for x in s.lines if x > t + 5.0]),
            "last_line_ms": round((max(s.lines) - t) * 1000, 1) if s.lines else None,
            "marker_ms": round((s.marks[0] - t) * 1000, 1) if s.marks else None,
        })
    rel = {m: [[r[0], round((r[1] - t) * 1000, 1), round((r[2] - t) * 1000, 1), r[3], r[4], r[5]] for r in results[m]]
           for m in machines}
    return record, rel, (token_id, token, idem)


def save(out: Path, name, record, rows):
    with gzip.open(out / f"{name}.json.gz", "wt") as f:
        json.dump(record, f, indent=1)
    with gzip.open(out / f"{name}-writes.json.gz", "wt") as f:
        json.dump(rows, f, separators=(",", ":"))


def show(record):
    a = record["answering"]
    say(f"revoke call took {round((record['t'] - record['t_call']) * 1000)} ms; T = {record['t']:.3f}; marker {record['marker_status']}")
    for m, d in record["machines"].items():
        say(f"  {m}{'*' if m == a else ' '} offered {d['rate_offered']}/s, sent {d['rate_before_t']}/s and succeeded {d['rate_succeeded_before_t']}/s before, sent {d['rate_after_t']}/s after; "
            f"latency p50/p95/max {d['latency_ms_p50_p95_max']} ms; ok before {d['success_before_t']}; "
            f"last ok sent {d['last_success_sent_ms']} ms answered {d['last_success_answered_ms']} ms; first 401 sent {d['first_401_sent_ms']} ms; "
            f"ok sent after T {d['success_sent_after_t']}; after T {d['codes_sent_after_t']}; over 5 s {d['sent_over_5s']} "
            f"({d['not_401_over_5s']} not 401); newest revision {d['newest_revision_ms']} ms")
    for s in record["streams"]:
        state = f"closed at {s['closed_ms']} ms ({s['how']})" if s["closed_ms"] is not None else \
            f"OPEN at +{round(record['observed_until'] - record['t'], 1)} s"
        say(f"    {s['machine']} {s['kind']}: {state}; lines before T {s['lines_before_t']}, after T {s['lines_after_t']}, "
            f"after T+5 {s['lines_after_5s']}, marker {s['marker_ms']} ms")


def judge(records):
    label = f"{len(records)} revocations"
    everything = [(r, m, d) for r in records for m, d in r["machines"].items()]
    bad = [f"{r['label']} {m}" for r, m, d in everything
           if d["success_before_t"] < 100 or any(k != "200 None" for k in d["codes_before_revoke"])]
    codes = {}
    for r, m, d in everything:
        for k, v in d["codes_before_revoke"].items():
            codes[k] = codes.get(k, 0) + v
    low = [f"{r['label']} {m}" for r, m, d in everything if d["success_before_t"] < 10]
    expect("E0 at least 10 writes succeeded before T on every machine", not low, f"{label}; answers before the revoke call {codes}; below 10: {low[:5]}")
    silent = [f"{r['label']} {s['machine']} {s['kind']}" for r in records for s in r["streams"]
              if s["opened"] != 200 or s["lines_before_t"] == 0 or (s["closed_ms"] is not None and s["closed_ms"] < 0)]
    expect("E0 every stream open and delivering before T", not silent, str(silent[:8]))
    own = [(r, m, r["machines"][m]) for r in records for m in [r["answering"]]]
    bad = [f"{r['label']} {m} {d['codes_sent_after_t']}" for r, m, d in own
           if set(d["codes_sent_after_t"]) != {"401 unauthenticated"}]
    expect("E1 answering endpoint: every write sent after the revoke returned is 401 unauthenticated", not bad,
           f"{sum(d['sent_after_t'] for _, _, d in own)} writes, {sum(d['success_sent_after_t'] for _, _, d in own)} successes; {bad[:5]}")
    bad = [f"{r['label']} {m} {d['last_success_answered_ms']}" for r, m, d in everything
           if d["last_success_answered_ms"] is not None and d["last_success_answered_ms"] >= 5000]
    expect("E2 every machine: last success before T+5 s", not bad, f"{len(everything)} machine runs; {bad[:8]}")
    bad = [f"{r['label']} {m} {d['not_401_over_5s']}/{d['sent_over_5s']}" for r, m, d in everything
           if d["not_401_over_5s"] or d["sent_over_5s"] < 2 * d["rate_offered"]]
    expect("E3 every machine: every write sent after T+5 s is 401 unauthenticated", not bad,
           f"{sum(d['sent_over_5s'] for _, _, d in everything)} writes; {bad[:8]}")
    bad = [f"{r['label']} {m} {d['newest_revision_ms']}" for r, m, d in everything
           if d["newest_revision_ms"] is None or d["newest_revision_ms"] > 5000]
    expect("E4 history: no revision by the token proposed after T+5 s", not bad, str(bad[:8]))
    kinds = sorted({s["kind"] for r in records for s in r["streams"]})
    for kind in kinds:
        all_of = [(r, s) for r in records for s in r["streams"] if s["kind"] == kind]
        bad = [(r["label"], s["machine"]) for r, s in all_of if s["closed_ms"] is None or s["closed_ms"] > 5000]
        closed = [s["closed_ms"] for _, s in all_of if s["closed_ms"] is not None]
        expect(f"E5 stream closed by T+5 s: {kind}", not bad,
               f"{len(all_of) - len(bad)} of {len(all_of)} closed in time; {len(closed)} closed at all"
               + (f", between {min(closed)} and {max(closed)} ms" if closed else "")
               + f"; lines after T+5 s: {sum(s['lines_after_5s'] for _, s in all_of)}; "
               f"marker event delivered on {sum(s['marker_ms'] is not None for _, s in all_of)}")


def table(records):
    machines = list(records[0]["machines"])
    say("per machine over", len(records), "revocations (ms from T; * counts answering runs)")
    for m in machines:
        d = [r["machines"][m] for r in records]
        answered = [x["last_success_answered_ms"] for x in d if x["last_success_answered_ms"] is not None]
        sent = [x["last_success_sent_ms"] for x in d if x["last_success_sent_ms"] is not None]
        say(f"  {m}: last success answered max {max(answered)} median {sorted(answered)[len(answered) // 2]}; sent max {max(sent)}; "
            f"offered {d[0]['rate_offered']}/s, succeeded before T {min(x['rate_succeeded_before_t'] for x in d)}..{max(x['rate_succeeded_before_t'] for x in d)}/s, "
            f"sent before T {min(x['rate_before_t'] for x in d)}..{max(x['rate_before_t'] for x in d)}/s, after T "
            f"{min(x['rate_after_t'] for x in d)}..{max(x['rate_after_t'] for x in d)}/s; successes sent after T "
            f"{sum(x['success_sent_after_t'] for x in d)}; newest revision max {max(x['newest_revision_ms'] for x in d)}; "
            f"*{sum(r['answering'] == m for r in records)}")


def seeds(out: Path, chosen):
    machines = [f"m{i}" for i in range(1, 8)]
    key = admin_key()
    ca = R.ca_pem(key)
    ctx = ssl.create_default_context(cadata=ca)
    order = machines[:]
    random.Random(2900).shuffle(order)
    say("answering order", order, "; counted part starts:", uptime())
    records, secrets = [], []
    for seed in chosen:
        record, rows, secret = one_revocation(f"seed {seed}", seed, machines, order[seed % 7], ctx, ca, False, 10.0)
        save(out, f"seed-{seed:02d}", record, rows)
        show(record)
        records.append(record)
        secrets.append(secret)
    say("counted part ends:", uptime(), "; harness retries", RETRIES[0])
    table(records)
    judge(records)
    # kept for `revive`, outside OUT and removed with the work directory
    R.save_key("revoked", json.dumps(secrets))


def revive(out: Path):
    machines = [f"m{i}" for i in range(1, 8)]
    ctx = ssl.create_default_context(cadata=R.ca_pem(admin_key()))
    secrets = json.loads(R.read_key("revoked"))
    for m in machines:
        rc, _, err = R.mx(m, "systemctl", "restart", "nca")
        if rc:
            raise RuntimeError(f"restart on {m}: {rc}")
        other = Admin("m2" if m == "m1" else "m1")
        ok = R.wait_until(f"{m} back", lambda: R.mx(m, "test", "-S", "/run/nca/nca.sock")[0] == 0
                          and check_topology(topology(machines))[0]
                          and Admin(m).call("GET", "/v3/apps")[0] == 200
                          and len(other.get("/v3/cluster/status")["voter_ids"]) == 3, 240, log=say)
        say(f"daemon restarted on {m}: {'back' if ok else 'NOT BACK'}; {uptime()}")
        if not ok:
            raise RuntimeError(f"{m} did not come back")
    reads, writes, confirms, replays = [], [], [], []
    body = {"resources": [{"kind": "app", "spec": spec(MARK_APP, 1)}]}
    for n, (token_id, token, idem) in enumerate(secrets):
        for m in machines:
            status, code, _ = raw(m, ctx, "GET", "/v3/apps", token)
            reads.append((status, code))
            status, code, _ = raw(m, ctx, "POST", "/v3/deploy", token, body, key=str(uuid.uuid4()))
            writes.append((status, code))
        status, code, _ = raw(machines[n % 7], ctx, "POST", f"/v3/tokens/{token_id}:confirm", admin_key(), key=str(uuid.uuid4()))
        confirms.append(f"{status} {code}")
        status, code, answer = raw(machines[(n + 3) % 7], ctx, "POST", "/v3/tokens", admin_key(),
                                   {"scope": "admin", "expires_in": None}, key=idem)
        value = answer.get("value") if isinstance(answer, dict) else None
        used = raw(machines[n % 7], ctx, "GET", "/v3/apps", value)[0] if value else None
        replays.append((status, code, value == token if value else None, used))
        status, code, _ = raw(machines[n % 7], ctx, "GET", "/v3/apps", token)
        reads.append((status, code))
    listed = {t["id"] for t in Admin("m1").get("/v3/tokens", {"limit": 1000})["items"]}
    summary = {
        "revoked_keys": len(secrets), "reads": sorted({f"{s} {c}" for s, c in reads}), "reads_count": len(reads),
        "writes": sorted({f"{s} {c}" for s, c in writes}), "writes_count": len(writes),
        "confirms": sorted(set(confirms)), "replays": sorted({str(r) for r in replays}),
        "revoked_ids_listed": len(listed & {s[0] for s in secrets}), "uptime": uptime(),
    }
    (out / "revive.json").write_text(json.dumps(summary, indent=1) + "\n")
    say("revive:", json.dumps(summary))
    expect("E6 revoked keys refused after a restart of every daemon",
           set(reads) == {(401, "unauthenticated")} and set(writes) == {(401, "unauthenticated")},
           f"{len(reads)} reads, {len(writes)} writes")
    expect("E6 confirm of a revoked id answers no 2xx", not any(c.startswith("2") for c in confirms), str(summary["confirms"]))
    expect("E6 the creation request replayed gives no working key", all(r[3] in (None, 401) for r in replays),
           str(summary["replays"]))


def live(out: Path):
    machines = ["m1", "m2", "m3"]
    ca = R.ca_pem(admin_key())
    ctx = ssl.create_default_context(cadata=ca)
    say("live part starts:", uptime())
    records = []
    for n, m in enumerate(machines):
        record, rows, _ = one_revocation(f"live {m}", 100 + n, machines, m, ctx, ca, True, 60.0)
        save(out, f"live-{m}", record, rows)
        show(record)
        records.append(record)
    say("live part ends:", uptime(), "; harness retries", RETRIES[0])
    table(records)
    judge(records)
    delays = {f"revoke on {r['answering']}": {m: max(0.0, d["last_success_answered_ms"] or 0.0) for m, d in r["machines"].items()}
              for r in records}
    worst = max(v for row in delays.values() for v in row.values())
    say("live delays (ms):", json.dumps(delays))
    expect("E7 live: maximum delay at most 5 s", worst <= 5000
           and not any(r["machines"][r["answering"]]["success_sent_after_t"] for r in records), f"maximum {worst} ms")


def main():
    command = sys.argv[1]
    if command == "enroll":
        enroll(int(sys.argv[2]))
    else:
        out = Path(sys.argv[2])
        out.mkdir(parents=True, exist_ok=True)
        if command == "seeds":
            first, _, last = sys.argv[3].partition("-")
            seeds(out, range(int(first), int(last or first) + 1))
        elif command == "revive":
            revive(out)
        elif command == "live":
            live(out)
    if FAILURES:
        say(f"FAILED {len(FAILURES)} checks: {FAILURES}")
        sys.stdout.flush()
        os._exit(1)
    os._exit(0)


if __name__ == "__main__":
    main()
