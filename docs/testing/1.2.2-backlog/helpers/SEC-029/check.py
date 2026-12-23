#!/usr/bin/env python3
"""SEC-029 live check: token revocation applies within 5 s. See expectations.md.

    check.py enroll N              enrol the N idle machines of the fleet (7: 3 voters, 2 standbys, 2 members;
                                   5: 3 voters, 2 non-voting members; 3: voters)
    check.py seeds OUT SEEDS       the record's seeds on the cluster of SEC029_SIZE machines (7 or 5)
    check.py revive OUT            after the seeds: restart every daemon and try every revoked key
    check.py live OUT [ROUNDS]     once per machine on the 3-machine cluster, with the CLI

Environment: LIVE_PREFIX, LIVE_SUBNET_PREFIX, LIVE_WORK (shared/restore_lib.py), SEC029_SIZE. No key or token is
printed or written to OUT; token ids and sha256 prefixes only.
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

# writes (the record's 50; less only in the supplementary relay run) and reads a second offered to each machine
RATE, READ_RATE = int(os.environ.get("SEC029_RATE", "50")), 10
SIZE = int(os.environ.get("SEC029_SIZE", "7"))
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
    want = (["m1", "m2", "m3"], [f"m{i}" for i in (4, 5) if i <= len(topo)], [f"m{i}" for i in (6, 7) if i <= len(topo)])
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
        self.key, self.error_at = "revoked", None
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
        error_code = None
        try:
            while True:
                line = self.response.readline()
                if not line:
                    return self.end("end of stream" + (f" after error line {error_code}" if error_code else ""))
                text = line.decode(errors="replace").strip()
                if not text:
                    continue
                if text.startswith('{"error"'):
                    error_code, self.error_at = str(json.loads(text)["error"]["code"]), time.time()
                    continue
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


def open_streams(m, ctx, token, context, cli_mode):
    """The record's three kinds of stream on machine `m`, with `token`."""
    if cli_mode:
        rc, _, _ = R.mx(m, "nca", "context", "add", context, "--endpoint", f"https://{R.ip(m)}:7400",
                        "--api-key-stdin", input=(token + "\n").encode())
        if rc:
            raise RuntimeError(f"context add on {m}: exit {rc}")
        return [CliStream(m, "nca app logs --follow", context, ["app", "logs", LOGS_APP, "--follow"]),
                CliStream(m, "nca events --follow", context, ["events", "--follow"]),
                SdkWatch(m, None, token)]
    return [RawStream(m, "events follow", ctx, token, "/v3/events?follow=true"),
            RawStream(m, "app logs follow", ctx, token, f"/v3/apps/{LOGS_APP}/logs?follow=true&tail=1"),
            SdkWatch(m, None, token)]


class Probe:
    """A connection to `m` opened before the revoke, to send one read the instant the revoke has returned."""

    def __init__(self, machine, ctx, token):
        self.machine, self.ctx, self.token = machine, ctx, token
        self.conn = http.client.HTTPSConnection(R.ip(machine), 7400, context=ctx, timeout=30)
        self.warm = self.read()[2]
        self.result, self.reconnected = None, False

    def read(self):
        t0 = time.time()
        try:
            self.conn.request("GET", "/v3/apps", headers={"Authorization": "Bearer " + self.token, "X-NCA-API-Version": "3"})
            response = self.conn.getresponse()
            body = response.read()
            code = json.loads(body)["error"]["code"] if response.status >= 300 else None
            return t0, time.time(), response.status, code
        except (http.client.HTTPException, OSError, ssl.SSLError, ValueError, KeyError) as error:
            self.conn.close()
            return t0, time.time(), 0, "transport:" + type(error).__name__

    def fire(self):
        self.result = self.read()
        if not self.result[2]:  # the idle connection was gone: one more try on a new one, and it is said
            self.conn, self.reconnected = http.client.HTTPSConnection(R.ip(self.machine), 7400, context=self.ctx, timeout=30), True
            self.result = self.read()


LANES: list[subprocess.Popen] = []  # killed when a seed fails half way, so that they do not load the next one


def start_lane(machine, ca, token, start, tag, method, path, rate, specs=None):
    lane = subprocess.Popen([sys.executable, "-B", str(HERE / "lane.py")], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    config = {"host": R.ip(machine), "ca": ca, "token": token, "rate": rate, "start": start, "tag": tag,
              "method": method, "path": path, "specs": specs}
    LANES.append(lane)
    lane.stdin.write((json.dumps(config) + "\n").encode())
    lane.stdin.flush()
    chunks = []
    drain = threading.Thread(target=lambda: chunks.append(lane.stdout.read()), daemon=True)
    drain.start()
    return lane, drain, chunks


def per_second(count, seconds):
    return round(count / max(0.001, seconds), 1)


def lane_summary(rows, rate, start, t_call, t):
    """What one lane offered, sent and got answered. Rows: [i, t_send, t_answer, status, code, revision, t_offered]."""
    ok_rows = [r for r in rows if 200 <= r[3] < 300]
    before = [r for r in rows if r[1] < t_call]
    after = [r for r in rows if r[1] >= t]
    late = [r for r in rows if r[1] > t + 5.0]
    unauth = [r for r in rows if r[3] == 401 and r[4] == "unauthenticated"]
    window = [r for r in rows if start + 1.0 <= r[6] < t_call]
    seconds = t_call - start - 1.0
    tail = [r for r in rows if r[6] >= t]
    delays = sorted(r[6] - (start + r[0] / rate) for r in rows)
    latency = sorted(r[2] - r[1] for r in ok_rows if r[2] < t_call)
    codes_after, codes_before, codes_all = {}, {}, {}
    for counted, chosen in ((codes_after, after), (codes_before, before), (codes_all, rows)):
        for r in chosen:
            counted[f"{r[3]} {r[4]}"] = counted.get(f"{r[3]} {r[4]}", 0) + 1
    return {
        "offered": len(rows),
        "answered": len([r for r in rows if r[3]]),
        "succeeded": len(ok_rows),
        "offered_per_s_before_t": per_second(len(window), seconds),
        "sent_per_s_before_t": per_second(len([r for r in rows if start + 1.0 <= r[1] < t_call]), seconds),
        "answered_per_s_before_t": per_second(len([r for r in rows if r[3] and start + 1.0 <= r[2] < t_call]), seconds),
        "succeeded_per_s_before_t": per_second(len([r for r in ok_rows if start + 1.0 <= r[2] < t_call]), seconds),
        "offered_per_s_after_t": per_second(len([r for r in tail if r[6] < t + 7.5]), 7.5),
        "offer_delay_ms_p99_max": [round(delays[int((len(delays) - 1) * q)] * 1000) for q in (0.99, 1.0)] if delays else None,
        "latency_ms_p50_p95_max": [round(latency[int((len(latency) - 1) * q)] * 1000) for q in (0.5, 0.95, 1.0)] if latency else None,
        "success_before_t": len([r for r in ok_rows if r[2] < t]),
        "codes_before_revoke": codes_before,
        "codes_all": codes_all,
        "sent_after_t": len(after),
        "success_sent_after_t": len([r for r in after if 200 <= r[3] < 300]),
        "success_answered_after_t": len([r for r in ok_rows if r[2] >= t]),
        "codes_sent_after_t": codes_after,
        "first_sent_after_t_ms": round((min(r[1] for r in after) - t) * 1000, 1) if after else None,
        "last_success_sent_ms": round((max(r[1] for r in ok_rows) - t) * 1000, 1) if ok_rows else None,
        "last_success_answered_ms": round((max(r[2] for r in ok_rows) - t) * 1000, 1) if ok_rows else None,
        "first_401_sent_ms": round((min(r[1] for r in unauth) - t) * 1000, 1) if unauth else None,
        "first_401_answered_ms": round((min(r[2] for r in unauth) - t) * 1000, 1) if unauth else None,
        "sent_over_5s": len(late),
        "not_401_over_5s": len([r for r in late if not (r[3] == 401 and r[4] == "unauthenticated")]),
    }


def one_revocation(label, rng_seed, machines, answering, ctx, ca, cli_mode, hold):
    rng = random.Random(rng_seed)
    token_id, token, idem = issue_token("m1", ctx)
    keeper_id, keeper, _ = issue_token("m1", ctx)  # another, valid token: its streams must stay open
    digest = hashlib.sha256(token.encode()).hexdigest()[:12]
    topo = topology(machines)
    ok, detail = check_topology(topo)
    leader = next((m for m, t in topo.items() if t["leader"]), None)
    admin_answering = Cluster(f"https://{R.ip(answering)}:7400", api_key=admin_key())
    admin_answering.tokens.list()  # connected and handshaken before the timed call
    jitter = rng.uniform(0.0, 1.0)
    say(f"=== {label}: revoked token {token_id} sha256 {digest}, other token {keeper_id}, answering endpoint {answering}, "
        f"leader {leader}; {detail}; {uptime()}")

    streams: list[Stream] = []
    name = label.replace(" ", "")
    for m in machines:
        streams += open_streams(m, ctx, token, f"bl29-{name}", cli_mode)
        others = open_streams(m, ctx, keeper, f"bl29keep-{name}", cli_mode)
        for stream in others:
            stream.key = "valid"
        streams += others
    time.sleep(3.0 if cli_mode else 1.0)
    # before any load: a read made under load can take seconds, and nothing may come between the jitter and the revoke
    probes = {m: Probe(m, ctx, token) for m in [answering] + [x for x in machines if x != answering]}
    threads = [threading.Thread(target=p.fire) for p in probes.values()]

    start = time.time() + 2.5
    lanes, readers = {}, {}
    for m in machines:
        lanes[m] = start_lane(m, ca, token, start, f"sec029-{label}-{m}-{digest}", "POST", "/v3/deploy", RATE,
                              [spec(f"sec029-w-{m}", 1), spec(f"sec029-w-{m}", 2)])
        readers[m] = start_lane(m, ca, token, start, "", "GET", "/v3/apps", READ_RATE)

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
    for thread in threads:  # the answering endpoint first
        thread.start()
    for lane, _, _ in [*lanes.values(), *readers.values()]:
        lane.stdin.write(f"{t + 8.0}\n".encode())
        lane.stdin.flush()

    def marker(at, label_):
        time.sleep(max(0.0, at - time.time()))
        sent = time.time()
        answers = [Admin(answering).call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec(MARK_APP, n)}]})[0]
                   for n in (2 - rng_seed % 2, 1 + rng_seed % 2)]
        return {"name": label_, "sent_ms": round((sent - t) * 1000, 1), "status": answers, "sent": sent}

    markers = [marker(t + 6.0, "first"), marker(t + hold - 3.0, "late")]
    time.sleep(max(0.0, t + hold - time.time()))
    observed_until = time.time()
    closed_now = {id(s): s.closed for s in streams}
    results, read_rows = {}, {}
    for m in machines:
        for store, group in ((results, lanes), (read_rows, readers)):
            lane, drain, chunks = group[m]
            lane.wait(timeout=360)
            drain.join(10)
            store[m] = json.loads(chunks[0])
    for thread in threads:
        thread.join(35)
    history = {}
    admin = Admin("m1")
    for m in machines:
        history[m] = admin.get(f"/v3/apps/sec029-w-{m}/history", {"limit": 100})["items"]
    for stream in streams:
        stream.stopping = True  # all first: ending a machine's CLI streams ends both at once
    for stream in streams:
        stream.stop()
    for probe in probes.values():
        probe.conn.close()
    admin_answering.close()

    record = {"label": label, "seed": rng_seed, "token_id": token_id, "token_sha256_12": digest, "other_token_id": keeper_id,
              "answering": answering, "leader": leader, "topology": topo, "start": start, "t_call": t_call, "t": t,
              "revoke_answer": revoke_answer, "revoke_ms": round((t - t_call) * 1000, 1),
              "markers": [{k: v for k, v in x.items() if k != "sent"} for x in markers],
              "observed_until_ms": round((observed_until - t) * 1000, 1), "uptime_end": uptime(), "machines": {},
              "reads": {}, "probes": {}, "streams": []}
    for m in machines:
        record["machines"][m] = lane_summary(results[m], RATE, start, t_call, t)
        newest = max((h["created_at"] for h in history[m]), default=None)
        record["machines"][m]["newest_revision_ms"] = None if newest is None else newest - round(t * 1000)
        record["machines"][m]["revisions_kept"] = len(history[m])
        record["reads"][m] = lane_summary(read_rows[m], READ_RATE, start, t_call, t)
    for m, p in probes.items():
        sent, answered, status, code = p.result or (t, t, 0, "no result")
        record["probes"][m] = {"warm_status_before_revoke": p.warm, "reconnected": p.reconnected, "sent_ms": round((sent - t) * 1000, 1),
                               "answered_ms": round((answered - t) * 1000, 1), "status": status, "code": code}
    late_sent = markers[1]["sent"]
    for s in streams:
        closed = closed_now[id(s)]
        record["streams"].append({
            "machine": s.machine, "kind": s.kind, "key": s.key, "opened": s.opened,
            "lines_before_t": len([x for x in s.lines if x < t]),
            "closed_ms": None if closed is None else round((closed - t) * 1000, 1), "how": s.how,
            "error_line_ms": None if s.error_at is None else round((s.error_at - t) * 1000, 1),
            "lines_after_t": len([x for x in s.lines if x >= t]),
            "lines_after_5s": len([x for x in s.lines if x > t + 5.0]),
            "last_line_ms": round((max(s.lines) - t) * 1000, 1) if s.lines else None,
            "marker_ms": round((s.marks[0] - t) * 1000, 1) if s.marks else None,
            "late_marker": any(x >= late_sent for x in s.marks),
        })
    rel = lambda rows: [[r[0], round((r[1] - t) * 1000, 1), round((r[2] - t) * 1000, 1), r[3], r[4], r[5],
                         round((r[6] - t) * 1000, 1)] for r in rows]
    return record, {"writes": {m: rel(results[m]) for m in machines}, "reads": {m: rel(read_rows[m]) for m in machines}}, \
        (token_id, token, idem)


def save(out: Path, name, record, rows):
    with gzip.open(out / f"{name}.json.gz", "wt") as f:
        json.dump(record, f, indent=1)
    with gzip.open(out / f"{name}-requests.json.gz", "wt") as f:
        json.dump(rows, f, separators=(",", ":"))


def show(record):
    a = record["answering"]
    say(f"revoke call took {record['revoke_ms']} ms; T = {record['t']:.3f}; markers "
        f"{[(x['sent_ms'], x['status']) for x in record['markers']]}; streams observed until +{record['observed_until_ms']} ms")
    for m, d in record["machines"].items():
        say(f"  {m}{'*' if m == a else ' '} writes before T: offered {d['offered_per_s_before_t']}/s, sent {d['sent_per_s_before_t']}/s, "
            f"answered {d['answered_per_s_before_t']}/s, succeeded {d['succeeded_per_s_before_t']}/s (offered after T {d['offered_per_s_after_t']}/s); "
            f"in all offered {d['offered']} answered {d['answered']} ok {d['succeeded']}; offer delay p99/max {d['offer_delay_ms_p99_max']} ms; "
            f"latency {d['latency_ms_p50_p95_max']} ms; last ok sent {d['last_success_sent_ms']} ms answered {d['last_success_answered_ms']} ms; "
            f"ok sent after T {d['success_sent_after_t']}; after T {d['codes_sent_after_t']}; over 5 s {d['sent_over_5s']} "
            f"({d['not_401_over_5s']} not 401); newest revision {d['newest_revision_ms']} ms")
    for m, d in record["reads"].items():
        p = record["probes"][m]
        say(f"  {m}{'*' if m == a else ' '} reads: offered {d['offered']} answered {d['answered']} ok {d['succeeded']}; last ok sent "
            f"{d['last_success_sent_ms']} ms answered {d['last_success_answered_ms']} ms; first sent after T at {d['first_sent_after_t_ms']} ms; "
            f"after T {d['codes_sent_after_t']}; over 5 s {d['sent_over_5s']} ({d['not_401_over_5s']} not 401); probe at T: sent "
            f"{p['sent_ms']} ms -> {p['status']} {p['code']} at {p['answered_ms']} ms (before the revoke {p['warm_status_before_revoke']})")
    for s in record["streams"]:
        state = f"closed at {s['closed_ms']} ms ({s['how']}; error line at {s['error_line_ms']} ms)" if s["closed_ms"] is not None else \
            f"OPEN at +{round(record['observed_until_ms'] / 1000, 1)} s"
        say(f"    {s['machine']} {s['key']} {s['kind']}: {state}; lines before T {s['lines_before_t']}, after T {s['lines_after_t']}, "
            f"after T+5 {s['lines_after_5s']}, last {s['last_line_ms']} ms, marker {s['marker_ms']} ms, late marker {s['late_marker']}")


def judge(records):
    label = f"{len(records)} revocations"
    everything = [(r, m, d) for r in records for m, d in r["machines"].items()]
    reads = [(r, m, d) for r in records for m, d in r["reads"].items()]
    total = lambda rows, key: sum(d[key] for _, _, d in rows)

    def merged(rows, key):
        out = {}
        for _, _, d in rows:
            for k, v in d[key].items():
                out[k] = out.get(k, 0) + v
        return out

    low = [f"{r['label']} {m}" for r, m, d in everything + reads if d["success_before_t"] < 10]
    expect("E0 at least 10 writes and 10 reads succeeded before T on every machine", not low,
           f"{label}; write answers before the revoke call {merged(everything, 'codes_before_revoke')}; reads "
           f"{merged(reads, 'codes_before_revoke')}; below 10: {low[:5]}")
    bad = [f"{r['label']} {m} {d['offered_per_s_before_t']}/{d['offered_per_s_after_t']}/{d['offer_delay_ms_p99_max']}"
           for r, m, d in everything
           if d["offered_per_s_before_t"] < RATE - 1 or d["offered_per_s_after_t"] < RATE - 1]
    expect(f"O {RATE} writes a second offered to every machine, before and after T", not bad,
           f"{total(everything, 'offered')} offered, {total(everything, 'answered')} answered, {total(everything, 'succeeded')} ok; "
           f"offer delay max {max(d['offer_delay_ms_p99_max'][1] for _, _, d in everything)} ms; answers {merged(everything, 'codes_all')}; {bad[:8]}")
    silent = [f"{r['label']} {s['machine']} {s['key']} {s['kind']}" for r in records for s in r["streams"]
              if s["opened"] != 200 or s["lines_before_t"] == 0 or (s["closed_ms"] is not None and s["closed_ms"] < -r["revoke_ms"])]
    expect("E0 every stream open and delivering before T", not silent, str(silent[:8]))
    for what, rows, everywhere in (("write", everything, total(everything, "sent_over_5s")),
                                   ("read", reads, total(reads, "sent_over_5s"))):
        tag = {"write": "E1", "read": "R1"}[what]
        own = [(r, m, d) for r, m, d in rows if m == r["answering"]]
        bad = [f"{r['label']} {m} {d['codes_sent_after_t']}" for r, m, d in own
               if set(d["codes_sent_after_t"]) != {"401 unauthenticated"}]
        probed = [(r["label"], r["probes"][r["answering"]]) for r in records]
        if what == "read":
            bad += [f"{name} probe {p['status']} {p['code']}" for name, p in probed
                    if (p["status"], p["code"]) != (401, "unauthenticated")]
        expect(f"{tag} answering endpoint: every {what} sent after the revoke returned is 401 unauthenticated", not bad,
               f"{total(own, 'sent_after_t')} {what}s, {total(own, 'success_sent_after_t')} successes"
               + (f"; probe at T 401 on {sum(p['status'] == 401 for _, p in probed)} of {len(probed)}, sent at most "
                  f"{max(p['sent_ms'] for _, p in probed)} ms after T" if what == "read" else "") + f"; {bad[:5]}")
        tag = {"write": "E2", "read": "R2"}[what]
        answered = [d["last_success_answered_ms"] for _, _, d in rows if d["last_success_answered_ms"] is not None]
        bad = [f"{r['label']} {m} {d['last_success_answered_ms']}" for r, m, d in rows
               if d["last_success_answered_ms"] is None or d["last_success_answered_ms"] >= 5000]
        expect(f"{tag} every machine: last successful {what} before T+5 s", not bad,
               f"{len(rows)} machine runs, latest answered {max(answered)} ms after T; {bad[:8]}")
        tag = {"write": "E3", "read": "R3"}[what]
        rate = RATE if what == "write" else READ_RATE
        bad = [f"{r['label']} {m} {d['not_401_over_5s']}/{d['sent_over_5s']}" for r, m, d in rows
               if d["not_401_over_5s"] or d["sent_over_5s"] < 2 * rate]
        expect(f"{tag} every machine: every {what} sent after T+5 s is 401 unauthenticated", not bad,
               f"{everywhere} {what}s; {bad[:8]}")
    others = [(r["label"], m, p) for r in records for m, p in r["probes"].items() if m != r["answering"]]
    say(f"reads sent at T to the other machines: {sum(p['status'] == 401 for _, _, p in others)} of {len(others)} were 401; "
        f"others: {[(a, m, p['status'], p['sent_ms']) for a, m, p in others if p['status'] != 401][:8]}")
    bad = [f"{r['label']} {m} {d['newest_revision_ms']}" for r, m, d in everything
           if d["newest_revision_ms"] is None or d["newest_revision_ms"] > 5000]
    expect("E4 history: no revision by the token proposed after T+5 s", not bad,
           f"newest {max(d['newest_revision_ms'] for _, _, d in everything)} ms after T; {bad[:8]}")
    kinds = sorted({s["kind"] for r in records for s in r["streams"]})
    for kind in kinds:
        all_of = [(r, s) for r in records for s in r["streams"] if s["kind"] == kind and s["key"] == "revoked"]
        bad = [(r["label"], s["machine"], s["closed_ms"]) for r, s in all_of if s["closed_ms"] is None or s["closed_ms"] > 5000]
        closed = [s["closed_ms"] for _, s in all_of if s["closed_ms"] is not None]
        expect(f"E5 stream of the revoked token closed by T+5 s: {kind}", not bad,
               f"{len(all_of) - len(bad)} of {len(all_of)} closed in time; {len(closed)} closed at all"
               + (f", between {min(closed)} and {max(closed)} ms" if closed else "")
               + f"; lines after T+5 s: {sum(s['lines_after_5s'] for _, s in all_of)}; {bad[:8]}")
        all_of = [(r, s) for r in records for s in r["streams"] if s["kind"] == kind and s["key"] == "valid"]
        logs = "logs" in kind
        bad = [(r["label"], s["machine"], s["closed_ms"], s["last_line_ms"]) for r, s in all_of
               if s["closed_ms"] is not None or not s["lines_after_5s"]
               or (s["last_line_ms"] < r["observed_until_ms"] - 5000 if logs else not s["late_marker"])]
        expect(f"E8 stream of another, valid token stays open and keeps delivering: {kind}", not bad,
               f"{len(all_of) - len(bad)} of {len(all_of)}; lines after T+5 s: {sum(s['lines_after_5s'] for _, s in all_of)}; "
               + (f"last line at least {min(s['last_line_ms'] for _, s in all_of)} ms after T" if logs else
                  f"the event made {max(r['markers'][1]['sent_ms'] for r, _ in all_of)} ms after T delivered on "
                  f"{sum(s['late_marker'] for _, s in all_of)}") + f"; {bad[:8]}")


def table(records):
    machines = list(records[0]["machines"])
    say("per machine over", len(records), "revocations (ms from T; * counts answering runs)")
    span = lambda rows, key: f"{min(x[key] for x in rows)}..{max(x[key] for x in rows)}"
    for m in machines:
        d = [r["machines"][m] for r in records]
        q = [r["reads"][m] for r in records]
        worst = lambda rows, key: max((x[key] for x in rows if x[key] is not None), default=None)
        say(f"  {m}: writes: last ok answered max {worst(d, 'last_success_answered_ms')} sent max {worst(d, 'last_success_sent_ms')}; "
            f"offered {span(d, 'offered_per_s_before_t')}/s, sent {span(d, 'sent_per_s_before_t')}/s, answered "
            f"{span(d, 'answered_per_s_before_t')}/s, ok {span(d, 'succeeded_per_s_before_t')}/s before T; ok sent after T "
            f"{sum(x['success_sent_after_t'] for x in d)}; newest revision max {max(x['newest_revision_ms'] for x in d)}; "
            f"reads: last ok answered max {worst(q, 'last_success_answered_ms')} sent max {worst(q, 'last_success_sent_ms')}; "
            f"*{sum(r['answering'] == m for r in records)}")


def settle():
    """Between seeds: until a write of the admin is answered within 1 s, so that one seed's load is not the next one's."""
    admin, start, n = Admin("m1"), time.time(), 0
    while time.time() < start + 180:
        sent = time.time()
        status, _ = admin.call("POST", "/v3/deploy", {"resources": [{"kind": "app", "spec": spec(MARK_APP, 1 + n % 2)}]})
        if status == 200 and time.time() - sent < 1.0:
            break
        n += 1
        time.sleep(2)
    say(f"settled in {time.time() - start:.1f} s; {uptime()}")


def seeds(out: Path, chosen):
    machines = [f"m{i}" for i in range(1, SIZE + 1)]
    key = admin_key()
    ca = R.ca_pem(key)
    ctx = ssl.create_default_context(cadata=ca)
    order = machines[:]
    random.Random(2900).shuffle(order)
    say("answering order", order, "; counted part starts:", uptime())
    records, secrets, broken = [], [], []
    for seed in chosen:
        settle()
        try:
            record, rows, secret = one_revocation(f"seed {seed}", seed, machines, order[seed % SIZE], ctx, ca, False, 12.0)
        except Exception as error:  # noqa: BLE001 - the seed failed; its message holds no key
            say(f"seed {seed} did not finish: {type(error).__name__}: {str(error)[:300]}; {uptime()}")
            broken.append(seed)
            for lane in LANES:
                lane.kill()
            continue
        save(out, f"seed-{seed:02d}", record, rows)
        show(record)
        records.append(record)
        secrets.append(secret)
        # kept for `revive`, outside OUT and removed with the work directory
        R.save_key("revoked", json.dumps(secrets))
    say("counted part ends:", uptime(), "; harness retries", RETRIES[0])
    expect("every seed ran to its end", not broken, f"{len(records)} of {len(records) + len(broken)}; failed: {broken}")
    table(records)
    judge(records)


def revive(out: Path):
    machines = [f"m{i}" for i in range(1, SIZE + 1)]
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
        status, code, _ = raw(machines[n % SIZE], ctx, "POST", f"/v3/tokens/{token_id}:confirm", admin_key(), key=str(uuid.uuid4()))
        confirms.append(f"{status} {code}")
        status, code, answer = raw(machines[(n + 3) % SIZE], ctx, "POST", "/v3/tokens", admin_key(),
                                   {"scope": "admin", "expires_in": None}, key=idem)
        value = answer.get("value") if isinstance(answer, dict) else None
        used = raw(machines[n % SIZE], ctx, "GET", "/v3/apps", value)[0] if value else None
        replays.append((status, code, value == token if value else None, used))
        status, code, _ = raw(machines[n % SIZE], ctx, "GET", "/v3/apps", token)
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


def live(out: Path, rounds=3):
    machines = ["m1", "m2", "m3"]
    ca = R.ca_pem(admin_key())
    ctx = ssl.create_default_context(cadata=ca)
    say("live part starts:", uptime())
    records = []
    for n, m in enumerate(machines[:rounds]):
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
            live(out, int(sys.argv[3]) if len(sys.argv) > 3 else 3)
    if FAILURES:
        say(f"FAILED {len(FAILURES)} checks: {FAILURES}")
        sys.stdout.flush()
        os._exit(1)
    os._exit(0)


if __name__ == "__main__":
    main()
