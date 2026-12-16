#!/usr/bin/env python3
"""PYFT-005, scripted part: a closed idle connection is replaced unseen (Python SDK, 1.2.2).

    python3 check.py [--out DIR] [--calls 100] [--pause 6.0] [--sessions a,b,...]

SDK under test: $NCA_SDK_SRC, default sdk/python/src. The endpoint is shared/endpoint.py with a subclass
(below) that closes connections in the ways the record names and that behaves like a daemon that applies a
write once per Idempotency-Key.

DECISION (made before the first run). Seven sessions run in parallel, in threads of this one process, each
with its own endpoint and its own Cluster object, which is kept for all of the session's calls. A session is
100 calls, alternating a read (call 0, 2, 4 ...: ``cluster.status()``, GET) and a write (call 1, 3, 5 ...:
``cluster.apps.set_max_runtime("app-<n>", "<n+1>s")``, POST with a JSON body, a "repeatable" write that
carries an Idempotency-Key), with a pause of 6.0 s after every call but the last (99 pauses, about 10 minutes).
Reading table: apps.deploy of the record's family is any repeatable write; this one has a body of its own.

  A  one      the server closes (TCP FIN, no TLS close_notify) every connection right after the first
              answer on it (the /v3/info of the handshake included): every request is on its own connection
  B  idle     the server closes (FIN) every connection after 5.0 s without a request; the pause is 6.0 s
  C  reset    the server answers, then hangs up with a TCP reset (RST), after the first request
  D1 drop-fin, connection kept alive: the first receipt of a write key is read completely, applied, and the
              connection is closed with FIN without an answer. The write is sent on a reused connection.
  D2 drop-rst, connection kept alive: as D1 but the hang-up is a TCP reset.
  D3 drop-fin on top of A: the write is sent on a new connection (the old one was closed by the server).
  D4 drop-rst on top of A with the hang-up of the dropped write a reset (the other answers close with FIN).
  Every write is applied by the server when its key is first seen; a later receipt of the same key is answered
  with the stored answer and applies nothing (what the daemon does with receipts, API v3 section on keys).

EXPECTATIONS (fixed before the run; "equal" means ==, "within" is as written):
  E1  every session: 100 calls, 0 exceptions (50 reads, 50 writes), each call returns without the caller
      retrying (the harness calls once, never loops);
  E2  every session: the log holds exactly 50 distinct Idempotency-Key values, one per write call (50 distinct
      write targets, 50 applications by the server, one per key), and none on the 50 reads and on the handshake;
  E3  A, B, C: each write key arrives exactly once (50 write requests); D1 to D4: each write key arrives exactly
      twice (the dropped one and the resend), both receipts have the same path and the same body bytes; the
      server applied it once (applications == 50, no key applied twice);
  E4  the connection was really dead when the call started. A, B, C, D3, D4, from call 1 on: the SDK's idle
      pool held 1 connection at the start of the call and it was readable-dead (``_Conn.stale()`` true, which is
      FIN, RST or unread bytes) in 99 of 99 calls; the call's first request arrived on a connection number
      higher than the one of the previous call's last request; the server logged the closing of the previous
      connection before that request (A, C: after the answer; B: an idle-close event, 5.0 to 5.9 s after the
      previous answer). D1, D2: the write is received twice, the first receipt is followed by a drop event, the
      second one is on a new connection;
  E5  no call lasts 5 s or more (loopback). A call whose write was dropped waits 0.5 to 0.6 s for its second
      attempt (a smoke run of 4 calls per session, before the real run, showed that this holds in D1 and D2 as
      well as D3 and D4: the SDK's "resend once at no cost" does not apply, see the note; the bound is unchanged).
Control: the same check on a copy of the SDK that reuses the dead connection and does not reconnect
(see run.sh) raises on the first case of A: call 1 (the first write after a closing).

The raw request log (every header, Authorization replaced) and the server's events are written to --out.
"""

import argparse
import collections
import gzip
import json
import socket
import ssl
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()

STATUS = {"id": None, "name": "t", "revision": 7, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}
IDLE_SECONDS = 5.0
CALL_LIMIT = 5.0
SESSIONS = {
    "A-one": ("one", None),
    "B-idle": ("idle", None),
    "C-reset": ("reset", None),
    "D1-drop-fin-reused": ("keepalive", "fin"),
    "D2-drop-rst-reused": ("keepalive", "reset"),
    "D3-drop-fin-fresh": ("one", "fin"),
    "D4-drop-rst-fresh": ("one", "reset"),
}


class Ep(Endpoint):
    """base: keepalive | one (FIN after the first answer) | idle (FIN after 5 s idle) | reset (RST after the
    first answer). drop: None | fin | reset: the first receipt of a write key is applied, never answered."""

    def __init__(self, base, drop):
        self.base, self.drop = base, drop
        self.events = []  # (time, conn, what, detail)
        self.receipts = collections.Counter()
        self.applied = []  # (key, path, body, conn, time)
        super().__init__(names=["cluster.example.com"])
        STATUS["id"] = self.cluster_id
        self.on("GET", "/v3/cluster/status", ok(STATUS))
        self.on("POST", "/v3/apps/*", ok({}))

    def _read(self, tls, conn, sni):
        if self.base != "idle":
            return super()._read(tls, conn, sni)
        tls.settimeout(IDLE_SECONDS)
        try:
            request = super()._read(tls, conn, sni)
        except (TimeoutError, ssl.SSLError):
            self.events.append((time.time(), conn, "idle-close", f"{IDLE_SECONDS} s without a request"))
            return None
        tls.settimeout(None)
        return request

    def _answer(self, tls, request):
        if request.method == "POST":
            key = request.header("idempotency-key")
            with self._lock:
                self.receipts[key] += 1
                first = self.receipts[key] == 1
                if first:
                    self.applied.append((key, request.path, request.body, request.conn, time.time()))
            if first and self.drop:
                self.events.append((time.time(), request.conn, "drop", self.drop))
                self._tl.how = self.drop
                return True  # read completely, applied, no answer: hang up
        hang_up = super()._answer(tls, request)
        if not hang_up and self.base in ("one", "reset"):
            how = "reset" if self.base == "reset" else "fin"
            self.events.append((time.time(), request.conn, "close-after-answer", how))
            self._tl.how = how
            return True
        return hang_up


def pool_state(cluster):
    """What the SDK holds idle right now: (number of connections, number of them dead). Private attributes,
    used for evidence only; ``None`` when the SDK has no such pool."""
    try:
        idle = list(cluster._transport._idle)
        return len(idle), sum(1 for conn in idle if conn.stale())
    except Exception:  # noqa: BLE001
        return None


def run_session(name, calls, pause, out):
    base, drop = SESSIONS[name]
    rows = []
    with Ep(base, drop) as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        try:
            for i in range(calls):
                kind = "read" if i % 2 == 0 else "write"
                n_before = len(ep.log)
                pool = pool_state(cluster)
                start_wall, start = time.time(), time.monotonic()
                error = None
                try:
                    if kind == "read":
                        assert cluster.status().revision == 7
                    else:
                        n = i // 2
                        assert cluster.apps.set_max_runtime(f"app-{n}", f"{n + 1}s") is None
                except BaseException as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
                took = time.monotonic() - start
                rows.append({"call": i, "kind": kind, "start": start_wall, "took": took, "error": error,
                             "pool": pool, "requests": list(range(n_before, len(ep.log)))})
                if i != calls - 1:
                    time.sleep(pause)
        finally:
            cluster.close()
        time.sleep(0.2)
        log = list(ep.log)
        result = {"rows": rows, "log": log, "events": list(ep.events), "receipts": dict(ep.receipts),
                  "applied": list(ep.applied), "failed": list(ep.failed), "base": base, "drop": drop}
    return result


def judge(name, res, calls, failures):
    base, drop = res["base"], res["drop"]
    rows, log = res["rows"], res["log"]

    def fail(text):
        failures.append(f"FAIL {name}: {text}")

    errors = [r for r in rows if r["error"]]
    for r in errors[:5]:
        fail(f"E1 call {r['call']} ({r['kind']}) raised {r['error'][:200]}")
    if errors:
        fail(f"E1 {len(errors)} of {len(rows)} calls raised; the first one is call {errors[0]['call']}")
    if len(rows) != calls or sum(r["kind"] == "read" for r in rows) != calls // 2:
        fail(f"E1 shape: {len(rows)} calls")
    posts = [q for q in log if q.method == "POST"]
    keys = [q.header("idempotency-key") for q in posts]
    distinct = {k for k in keys if k}
    if len(distinct) != calls // 2:
        fail(f"E2 {len(distinct)} distinct write keys, expected {calls // 2}")
    if None in keys or "" in keys:
        fail("E2 a write request without a key")
    if len({q.path for q in posts}) != calls // 2:
        fail(f"E2 {len({q.path for q in posts})} distinct write targets, expected {calls // 2}")
    if any(q.header("idempotency-key") for q in log if q.method != "POST"):
        fail("E2 a key on a read or on the handshake")
    if len(res["applied"]) != calls // 2 or len({a[0] for a in res["applied"]}) != calls // 2:
        fail(f"E2 the server applied {len(res['applied'])} writes")
    per_key = collections.Counter(keys)
    want = 2 if drop else 1
    wrong = {k[:8]: c for k, c in per_key.items() if c != want}
    if wrong:
        fail(f"E3 keys with a number of receipts other than {want}: {wrong}")
    by_key = collections.defaultdict(list)
    for q in posts:
        by_key[q.header("idempotency-key")].append(q)
    for key, qs in by_key.items():
        if len({(q.path, q.body) for q in qs}) != 1:
            fail(f"E3 copies of key {key[:8]} differ in path or body")
    if drop:
        dropped = [e for e in res["events"] if e[2] == "drop"]
        if len(dropped) != calls // 2:
            fail(f"E3 {len(dropped)} drop events, expected {calls // 2}")
        for key, qs in by_key.items():
            if len(qs) == 2 and qs[0].conn == qs[1].conn:
                fail(f"E4 the resend of key {key[:8]} used the connection of the dropped write")
    if not drop or base == "one":
        closed = {}
        for t, conn, what, detail in res["events"]:
            if what in ("close-after-answer", "idle-close"):
                closed[conn] = (t, what)
        last_conn = None
        last_end = None
        for r in rows:
            reqs = [log[i] for i in r["requests"]]
            if r["call"] >= 1 and r["pool"] is not None:
                if r["pool"] != (1, 1):
                    fail(f"E4 call {r['call']}: SDK pool at the start was {r['pool']} (connections, dead), expected (1, 1)")
            if r["call"] >= 1 and reqs and last_conn is not None:
                first = reqs[0]
                if first.conn <= last_conn:
                    fail(f"E4 call {r['call']}: first request on connection {first.conn}, previous call ended on {last_conn}")
                if last_conn not in closed or closed[last_conn][0] > first.at:
                    fail(f"E4 call {r['call']}: connection {last_conn} was not logged as closed by the server before the request")
                if base == "idle" and last_end is not None:
                    idle = closed.get(last_conn, (None,))[0]
                    if idle is None or not 5.0 <= idle - last_end < 5.9:
                        fail(f"E4 call {r['call']}: idle close of {last_conn} {None if idle is None else idle - last_end} s after the answer")
            if reqs:
                last_conn = reqs[-1].conn
                last_end = reqs[-1].at  # the arrival of the last request; the answer follows at once
    for r in rows:
        if r["took"] >= CALL_LIMIT:
            fail(f"E5 call {r['call']} took {r['took']:.2f} s")


def summarise(name, res):
    rows, log = res["rows"], res["log"]
    posts = [q for q in log if q.method == "POST"]
    keys = [q.header("idempotency-key") for q in posts]
    errs = sum(1 for r in rows if r["error"])
    conns = len({q.conn for q in log})
    pools = collections.Counter(str(r["pool"]) for r in rows[1:])
    took = sorted(r["took"] for r in rows)
    resend = collections.Counter(collections.Counter(keys).values())
    reads = [r["took"] for r in rows if r["kind"] == "read"]
    writes = [r["took"] for r in rows if r["kind"] == "write"]
    events = collections.Counter((e[2], e[3]) for e in res["events"])
    return (f"{name}: calls {len(rows)} (reads {len(reads)}, writes {len(writes)}), exceptions {errs}, "
            f"requests {len(log)} (POST {len(posts)}), distinct write keys {len({k for k in keys if k})}, "
            f"receipts per key {dict(resend)}, applied {len(res['applied'])}, connections {conns}, "
            f"SDK pool at the start of calls 1..{len(rows) - 1} (connections, dead) {dict(pools)}, "
            f"server events {dict(events)}, call time min {took[0]:.3f} median {took[len(took) // 2]:.3f} "
            f"max {took[-1]:.3f} s (reads max {max(reads):.3f}, writes max {max(writes):.3f})")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE))
    parser.add_argument("--calls", type=int, default=100)
    parser.add_argument("--pause", type=float, default=6.0)
    parser.add_argument("--sessions", default=",".join(SESSIONS))
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    names = args.sessions.split(",")
    results = {}
    t0 = time.monotonic()
    print(f"start {time.strftime('%H:%M:%S')}  sessions {names}  calls {args.calls}  pause {args.pause}", flush=True)
    threads = []
    for name in names:
        def go(name=name):
            results[name] = run_session(name, args.calls, args.pause, out)
        thread = threading.Thread(target=go, name=name)
        thread.start()
        threads.append(thread)
    for thread in threads:
        thread.join()
    print(f"end {time.strftime('%H:%M:%S')}  wall {time.monotonic() - t0:.1f} s", flush=True)
    failures = []
    for name in names:
        res = results[name]
        print(summarise(name, res))
        judge(name, res, args.calls, failures)
    first_errors = {n: next((r for r in results[n]["rows"] if r["error"]), None) for n in names}
    for n, r in first_errors.items():
        if r:
            print(f"first exception {n}: call {r['call']} ({r['kind']}) {r['error'][:240]}")
    with gzip.open(out / "requests.jsonl.gz", "wt") as f:
        for name in names:
            for q in results[name]["log"]:
                headers = [(k, "Bearer <redacted>" if k.lower() == "authorization" else v) for k, v in q.headers]
                f.write(json.dumps({"session": name, "t": round(q.at, 3), "conn": q.conn, "method": q.method,
                                    "target": q.target, "headers": headers, "body": q.body.decode("latin-1")}) + "\n")
    with open(out / "events.tsv", "w") as f:
        f.write("session\ttime\tconn\twhat\tdetail\n")
        for name in names:
            for t, conn, what, detail in sorted(results[name]["events"]):
                f.write(f"{name}\t{t:.3f}\t{conn}\t{what}\t{detail}\n")
    with open(out / "calls.tsv", "w") as f:
        f.write("session\tcall\tkind\tstart\ttook_s\tpool_at_start\trequests\tconn_of_requests\terror\n")
        for name in names:
            log = results[name]["log"]
            for r in results[name]["rows"]:
                conns = ",".join(str(log[i].conn) for i in r["requests"])
                f.write(f"{name}\t{r['call']}\t{r['kind']}\t{r['start']:.3f}\t{r['took']:.3f}\t{r['pool']}\t"
                        f"{len(r['requests'])}\t{conns}\t{(r['error'] or '')[:200]}\n")
    for line in failures[:60]:
        print(line)
    if len(failures) > 60:
        print(f"... {len(failures) - 60} more failure lines")
    exceptions = sum(1 for n in names for r in results[n]["rows"] if r["error"])
    print(f"{'PASS' if not failures else 'FAIL'}: {len(failures)} failure lines, {exceptions} exceptions in {len(names)} sessions")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
