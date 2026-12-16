#!/usr/bin/env python3
"""PYFT-011: the error class follows what is known about the write (Python SDK, 1.2.2, admin API v3).

    python3 check.py [--sdk DIR] [--out DIR] [--workers N] [--only sequences|methods]

SDK under test: ``--sdk DIR`` (a directory that holds ``nabedra_container_apps``) or $NCA_SDK_SRC, default
sdk/python/src of this clone. Exit 0 when every expectation below holds.

EXPECTATIONS (fixed before the first run; they come from the record PYFT-011, docs/api/v2.md section 6.2 and
the reading table of the backlog README, not from the SDK's code)

Part 1, sequences. A scripted HTTPS endpoint (shared/endpoint.py) plays, per attempt, one of 4 outcomes:
  refuse       nothing accepts the connection (a real ECONNREFUSED: see CONNECT below); no request is delivered
  unavailable  the request is read completely, answered 503 ``unavailable``
  closed       the request is read completely, then the connection is dropped (no answer)
  unknown      the request is read completely, answered 504 ``unknown_outcome`` with a message
Every sequence of 1 to 3 outcomes, the last one repeated for the remaining attempts (4 + 16 + 64 = 84), is played
against 3 calls: ``cluster.status()`` (a read), ``cluster.secrets.set()`` (a repeatable write) and
``cluster.jobs.run()`` (1.1: ``crons.runs.trigger``; a non-repeatable write): 84 x 3 = 252 cases. Each case is one
fresh endpoint and one fresh ``Cluster``, played in its own thread (the retries back off in real time).
Expected number of attempts: 5 (the budget of 5 minutes is far away, the back-off is 0.5, 1, 2, 4 s).
The rule, a function of what the log shows (which attempts delivered the request, what was answered):
  RULE(call kind, attempts), attempts = [(delivered, answer)], answer in {None, "unavailable", "unknown_outcome"}
    1. every attempt delivered the request and was answered ``unavailable``      -> UnavailableError
    2. else, a non-repeatable write with an attempt that delivered the request and got no definite answer
       (the connection dropped after the request) or got ``504 unknown_outcome`` -> UnknownOutcomeError
    3. else                                                                      -> TransportError
  (A 503 ``unavailable`` is a definite answer: that attempt took no effect, so it never makes a write unknown.)
  The class raised must be exactly that class (``type(exc) is cls``). When UnknownOutcomeError is raised and an
  attempt was answered 504, the exception carries ``status`` 504 and the daemon's message.

Part 2, methods. Every non-repeatable write the SDK has today (``jobs.run``, ``apps.restart``, ``apps.rollback``;
``secrets.rotate`` of the record was removed in 1.2.2, nothing replaces it) and every repeatable write, with
"closed" on every attempt and with "504 unknown_outcome" on every attempt, plus ``status``:
  closed on every attempt: non-repeatable -> UnknownOutcomeError; repeatable and ``status`` -> TransportError
  504 on every attempt:    non-repeatable -> UnknownOutcomeError with ``status`` 504 and the daemon's message;
                           repeatable and ``status`` -> TransportError
The check also demands that the request seen by the endpoint is the one the call should send (method and path).

CONNECT. "refuse" must be a real refused connection per attempt, and an endpoint cannot refuse one attempt and
accept the next. The harness therefore wraps ``socket.socket.connect_ex`` (the call the SDK's ``_connect`` makes):
the connect of an attempt that must be refused is sent to a loopback port that is bound and does not listen, so the
kernel answers ECONNREFUSED. Nothing in the SDK is patched and no timing is changed. The answers carry
``Connection: close`` so that every attempt makes a new connection (a kept-alive one would hide the connect).
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import errno
import hashlib
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))

parser = argparse.ArgumentParser()
parser.add_argument("--sdk", default=None)
parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-011"))
parser.add_argument("--workers", type=int, default=16)
parser.add_argument("--only", choices=("sequences", "methods", "all"), default="all")
parser.add_argument("--smoke", action="store_true", help="harness development only: 6 sequence cases and every call with 'closed'")
ARGS = parser.parse_args()
if ARGS.sdk:
    os.environ["NCA_SDK_SRC"] = str(Path(ARGS.sdk).resolve())

from endpoint import Endpoint, error, ok, raw, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

# --- the connect wrapper ----------------------------------------------------------------------------------------

_DEAD = socket.socket()
_DEAD.bind(("127.0.0.1", 0))  # bound, never listening: a connect to it is refused by the kernel
DEAD_PORT = _DEAD.getsockname()[1]
_PLANS: dict[int, "Plan"] = {}
_REAL_CONNECT_EX = socket.socket.connect_ex


class Plan:
    """What each connection attempt of one case does. Attempt k uses outcomes[min(k, len - 1)]."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.active = False
        self.connects: list[tuple[float, str, int]] = []  # (monotonic, outcome, return code of connect_ex)
        self.lock = threading.Lock()


def _connect_ex(self, address):
    plan = None
    if isinstance(address, tuple) and len(address) >= 2 and address[0] == "127.0.0.1":
        plan = _PLANS.get(address[1])
    if plan is None or not plan.active:
        return _REAL_CONNECT_EX(self, address)
    with plan.lock:
        k = len(plan.connects)
        outcome = plan.outcomes[min(k, len(plan.outcomes) - 1)]
        slot = len(plan.connects)
        plan.connects.append((time.monotonic(), outcome, -1))
    target = ("127.0.0.1", DEAD_PORT) if outcome == "refuse" else address
    code = _REAL_CONNECT_EX(self, target)
    with plan.lock:
        plan.connects[slot] = (plan.connects[slot][0], outcome, code)
    return code


socket.socket.connect_ex = _connect_ex

# --- scripted answers -------------------------------------------------------------------------------------------

DAEMON_503 = "no quorum: the request was not proposed (scripted)"
DAEMON_504 = "the outcome of the request is unknown: it may have been applied (scripted)"
CLOSE = {"Connection": "close"}
INFO = {"cluster_id": None, "daemon_version": "1.2.2", "api_version": 3}
STATUS = {"id": "x", "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}


def closing(body, ep):
    data = json.dumps(body).encode()
    head = (f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
            f"Connection: close\r\nX-NCA-Cluster-Id: {ep.cluster_id}\r\nX-Request-Id: req_warm\r\n\r\n").encode()
    return raw(head + data, close=True)


def answer_of(kind):
    if kind == "unavailable":
        return error(503, "unavailable", DAEMON_503, headers=CLOSE)
    if kind == "unknown":
        return error(504, "unknown_outcome", DAEMON_504, headers=CLOSE)
    if kind == "closed":
        return raw(b"", close=True)  # the request is read completely, then the connection is dropped
    raise ValueError(kind)


# --- the calls --------------------------------------------------------------------------------------------------

class Call:
    def __init__(self, name, kind, http, path, run, listed=False):
        self.name, self.kind, self.http, self.path, self.run, self.listed = name, kind, http, path, run, listed


def calls_sequences():
    return [
        Call("status", "read", "GET", "/v3/cluster/status", lambda c: c.status()),
        Call("secrets.set", "repeatable", "PUT", "/v3/secrets/db-password",
             lambda c: c.secrets.set("db-password", "placeholder-value")),
        Call("jobs.run", "non_repeatable", "POST", "/v3/jobs/report/runs", lambda c: c.jobs.run("report")),
    ]


NON_REPEATABLE = [
    Call("jobs.run", "non_repeatable", "POST", "/v3/jobs/report/runs", lambda c: c.jobs.run("report"), True),
    Call("apps.restart", "non_repeatable", "POST", "/v3/apps/web:restart", lambda c: c.apps.restart("web"), True),
    Call("apps.rollback", "non_repeatable", "POST", "/v3/apps/web:rollback", lambda c: c.apps.rollback("web", 1), True),
]


def _app():
    return nca.App("web", image="nginx", port=80)


REPEATABLE = [  # listed=True: named by the record (1.2 names); the others exist in 1.2.2 and are not in the record
    Call("cluster.deploy(App)", "repeatable", "POST", "/v3/deploy", lambda c: c.deploy(_app()), True),
    Call("cluster.deploy(Job)", "repeatable", "POST", "/v3/deploy",
         lambda c: c.deploy(nca.Job("report", image="busybox", command=["true"])), True),
    Call("apps.remove", "repeatable", "DELETE", "/v3/apps/web", lambda c: c.apps.remove("web"), True),
    Call("apps.set_max_runtime", "repeatable", "POST", "/v3/apps/web:set-max-runtime",
         lambda c: c.apps.set_max_runtime("web", "1h")),
    Call("apps.start", "repeatable", "POST", "/v3/apps/web:start", lambda c: c.apps.start("web"), True),
    Call("apps.stop", "repeatable", "POST", "/v3/apps/web:stop", lambda c: c.apps.stop("web"), True),
    Call("apps.metrics_push", "repeatable", "POST", "/v3/apps/web/metrics",
         lambda c: c.apps.metrics_push("web", "queue_depth", 5.0), True),
    Call("certificates.add", "repeatable", "POST", "/v3/certificates", lambda c: c.certificates.add(b"placeholder")),
    Call("certificates.remove", "repeatable", "DELETE", "/v3/certificates/3fa91c02d4e7",
         lambda c: c.certificates.remove("3fa91c02d4e7")),
    Call("jobs.runs.cancel", "repeatable", "POST", "/v3/runs/run-1:cancel", lambda c: c.jobs.runs.cancel("run-1"), True),
    Call("jobs.remove", "repeatable", "DELETE", "/v3/jobs/report", lambda c: c.jobs.remove("report")),
    Call("jobs.pause", "repeatable", "POST", "/v3/jobs/report:pause", lambda c: c.jobs.pause("report"), True),
    Call("jobs.resume", "repeatable", "POST", "/v3/jobs/report:resume", lambda c: c.jobs.resume("report"), True),
    Call("machine_scale.remove", "repeatable", "DELETE", "/v3/machine-scale", lambda c: c.machine_scale.remove()),
    Call("machines.invite", "repeatable", "POST", "/v3/machines:invite", lambda c: c.machines.invite(role="worker"), True),
    Call("machines.label", "repeatable", "POST", "/v3/machines/m1:label",
         lambda c: c.machines.label("m1", {"zone": "a"}), True),
    Call("machines.drain", "repeatable", "POST", "/v3/machines/m1:drain", lambda c: c.machines.drain("m1"), True),
    Call("machines.remove", "repeatable", "DELETE", "/v3/machines/m1", lambda c: c.machines.remove("m1"), True),
    Call("prices.remove", "repeatable", "DELETE", "/v3/prices", lambda c: c.prices.remove()),
    Call("secrets.set", "repeatable", "PUT", "/v3/secrets/db-password",
         lambda c: c.secrets.set("db-password", "placeholder-value"), True),
    Call("secrets.remove", "repeatable", "DELETE", "/v3/secrets/db-password", lambda c: c.secrets.remove("db-password")),
    Call("tokens.create", "repeatable", "POST", "/v3/tokens", lambda c: c.tokens.create(scope="read"), True),
    Call("tokens.revoke", "repeatable", "DELETE", "/v3/tokens/tok-1", lambda c: c.tokens.revoke("tok-1"), True),
    Call("volumes.remove", "repeatable", "DELETE", "/v3/volumes/vol-1", lambda c: c.volumes.remove("vol-1")),
    Call("volumes.done", "repeatable", "POST", "/v3/volumes/req-1:done", lambda c: c.volumes.done("req-1"), True),
    Call("volumes.failed", "repeatable", "POST", "/v3/volumes/req-1:failed",
         lambda c: c.volumes.failed("req-1", "scripted failure"), True),
    Call("webhooks.remove", "repeatable", "DELETE", "/v3/webhooks/hook", lambda c: c.webhooks.remove("hook")),
]
STATUS_CALL = Call("status", "read", "GET", "/v3/cluster/status", lambda c: c.status())

# --- the rule, from the log -------------------------------------------------------------------------------------

def rule(call_kind, attempts):
    """The class that PYFT-011 demands, from ``attempts`` = [(delivered, answer)]."""
    if attempts and all(delivered and answer == "unavailable" for delivered, answer in attempts):
        return errors.UnavailableError
    if call_kind == "non_repeatable" and any(delivered and answer != "unavailable" for delivered, answer in attempts):
        return errors.UnknownOutcomeError
    return errors.TransportError


def sequences():
    kinds = ("refuse", "unavailable", "closed", "unknown")
    out = [(a,) for a in kinds]
    out += [(a, b) for a in kinds for b in kinds]
    out += [(a, b, c) for a in kinds for b in kinds for c in kinds]
    assert len(out) == 84
    return out


SHORT = {"refuse": "R", "unavailable": "U", "closed": "C", "unknown": "K"}


class Row:
    pass


FAILURES: list[str] = []
LOCK = threading.Lock()


def fail(case, why):
    with LOCK:
        FAILURES.append(f"{case}: {why}")
        print(f"FAIL {case}: {why}", flush=True)


def play(case_id, call, outcomes, explicit=None, seq_label=None):
    """One case: fresh endpoint, fresh Cluster, 5 attempts played by ``outcomes``."""
    plan5 = (list(outcomes) + [outcomes[-1]] * 5)[:5]
    row = Row()
    row.case, row.call, row.kind = case_id, call.name, call.kind
    row.seq = seq_label or ",".join(outcomes)
    with Endpoint() as ep:
        cluster = nca.Cluster(ep.url, api_key=ep.api_key)
        try:
            ep.on("GET", "/v3/info", closing(dict(INFO, cluster_id=ep.cluster_id), ep))
            ep.on("GET", "/v3/cluster/status", closing(STATUS, ep))
            cluster.status()  # the handshake, outside the case: its connection is closed by the answer
            start = len(ep.log)
            served: list[tuple[str, str, str]] = []  # (method, path, kind) in the order the endpoint answered

            def scripted(kind):
                def f(request):
                    with LOCK:
                        served.append((request.method, request.path, kind))
                    return answer_of(kind)
                return f

            ep.on(call.http, call.path, *[scripted(k) for k in plan5 if k != "refuse"] or [scripted("closed")])
            plan = Plan(plan5)
            _PLANS[ep.port] = plan
            plan.active = True
            t0 = time.monotonic()
            exc = None
            try:
                call.run(cluster)
            except Exception as e:  # noqa: BLE001
                exc = e
            row.elapsed = time.monotonic() - t0
            plan.active = False
            log = [r for r in ep.log[start:] if r.path != "/v3/info"]
        finally:
            _PLANS.pop(ep.port, None)
            cluster.close()
    # attempts, from the connects that happened and the requests the endpoint logged
    attempts, it = [], iter(zip(log, served))
    for _, outcome, _code in plan.connects:
        if outcome == "refuse":
            attempts.append((False, None))
        else:
            nxt = next(it, None)
            if nxt is None:
                attempts.append((False, None))  # a connect with no request logged: not delivered
            else:
                attempts.append((True, {"unavailable": "unavailable", "unknown": "unknown_outcome"}.get(nxt[1][2])))
    row.attempts = "".join(("R" if not d else {None: "C", "unavailable": "U", "unknown_outcome": "K"}[a]) for d, a in attempts)
    row.requests = len(log)
    row.connects = len(plan.connects)
    row.refused_codes = sorted({code for _, o, code in plan.connects if o == "refuse"})
    row.exc = exc
    row.cls = type(exc).__name__ if exc else "-"
    row.status = getattr(exc, "status", None)
    row.message = getattr(exc, "message", None)
    row.expected = rule(call.kind, attempts)
    row.expected_name = row.expected.__name__
    row.script = "".join(SHORT[k] for k in plan5)
    # --- checks
    problems = []
    if exc is None or type(exc) is not row.expected:
        problems.append(f"raised {row.cls}, the rule gives {row.expected_name} (attempts {row.attempts})")
    if explicit is not None and row.expected is not explicit:
        problems.append(f"the rule gives {row.expected_name}, the record says {explicit.__name__}")
    if explicit is not None and exc is not None and type(exc) is not explicit:
        problems.append(f"raised {row.cls}, the record says {explicit.__name__}")
    if len(plan.connects) != 5:
        problems.append(f"{len(plan.connects)} connection attempts, expected 5")
    if row.script != row.attempts:
        problems.append(f"the attempts seen ({row.attempts}) differ from the script ({row.script})")
    if len(log) != len([k for k in plan5 if k != "refuse"]) or len(log) != len(served):
        problems.append(f"{len(log)} requests logged, {len(served)} answered, script delivers "
                        f"{len([k for k in plan5 if k != 'refuse'])}")
    for request in log:
        if (request.method, request.path) != (call.http, call.path):
            problems.append(f"request {request.method} {request.path}, expected {call.http} {call.path}")
            break
    if any(code not in (errno.ECONNREFUSED, errno.EINPROGRESS) for code in row.refused_codes):
        problems.append(f"a refused attempt returned connect_ex codes {row.refused_codes}")
    answered_504 = any(a == "unknown_outcome" for d, a in attempts if d)
    row.carried = ""
    if exc is not None and type(exc) is errors.UnknownOutcomeError:
        if answered_504:
            if row.status != 504 or row.message != DAEMON_504:
                problems.append(f"UnknownOutcomeError after a 504 carries status {row.status} and message "
                                f"{str(row.message)[:60]!r}, expected 504 and the daemon's message")
            row.carried = "504+message" if row.status == 504 and row.message == DAEMON_504 else "NOT carried"
        else:
            row.carried = f"no 504 answered; status {row.status}"
    if exc is not None and type(exc) is errors.UnavailableError:
        row.carried = f"status {row.status}, daemon message {'yes' if row.message == DAEMON_503 else 'no'}"
    for p in problems:
        fail(case_id, p)
    row.ok = not problems
    with LOCK:
        print(f"{'ok  ' if row.ok else 'FAIL'} {case_id:44} {row.script} -> attempts {row.attempts} raised {row.cls:20} "
              f"{row.elapsed:5.1f}s", flush=True)
    return row


def tree_sha():
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    return src, h.hexdigest()


def main():
    out = Path(ARGS.out)
    out.mkdir(parents=True, exist_ok=True)
    src, digest = tree_sha()
    print(f"sdk {nca.__version__} from {src} tree sha256 {digest}", flush=True)
    print(f"python {sys.version.split()[0]}; workers {ARGS.workers}; uptime {os.popen('uptime').read().strip()}", flush=True)
    for name in ("TransportError", "UnknownOutcomeError", "UnavailableError"):
        assert hasattr(errors, name), name
    # the harness itself: a connect to the dead port is refused by the kernel
    probe = socket.socket()
    probe.settimeout(2)
    code = probe.connect_ex(("127.0.0.1", DEAD_PORT))
    probe.close()
    assert code == errno.ECONNREFUSED, f"the dead port answered {code}"
    print(f"harness: connect to the bound, non-listening port {DEAD_PORT} -> ECONNREFUSED", flush=True)

    jobs: list = []
    if ARGS.only in ("sequences", "all"):
        n = 0
        for seq in sequences():
            for call in calls_sequences():
                n += 1
                if ARGS.smoke and seq not in (("closed",), ("closed", "unavailable"), ("refuse",), ("refuse", "closed"),
                                              ("unavailable", "refuse"), ("unknown", "closed"), ("unavailable",)):
                    continue
                jobs.append((f"seq/{call.name}/{','.join(SHORT[o] for o in seq)}", call, seq, None))
        assert n == 252
    if ARGS.only in ("methods", "all"):
        for call in [STATUS_CALL] + NON_REPEATABLE + REPEATABLE:
            explicit = errors.UnknownOutcomeError if call.kind == "non_repeatable" else errors.TransportError
            jobs.append((f"closed/{call.name}", call, ("closed",), explicit))
            if not ARGS.smoke:
                jobs.append((f"unknown/{call.name}", call, ("unknown",), explicit))
    print(f"{len(jobs)} cases", flush=True)

    rows: list[Row] = []
    with cf.ThreadPoolExecutor(max_workers=ARGS.workers) as pool:
        futures = {pool.submit(play, cid, call, seq, explicit, None): cid for cid, call, seq, explicit in jobs}
        done, pending = cf.wait(futures, timeout=1500)
        for fut in pending:
            fail(futures[fut], "HANG: still running after the watchdog (1500 s)")
        for fut in done:
            try:
                rows.append(fut.result())
            except Exception as e:  # noqa: BLE001 - a harness fault, reported as a failure
                fail(futures[fut], f"harness error {type(e).__name__}: {e}")
        if pending:
            os._exit(2)
    # --- extra checks of part 2: the record's explicit sentences, with the carried status and message
    for row in rows:
        if row.case.startswith("unknown/") and row.kind == "non_repeatable":
            if row.status != 504 or row.message != DAEMON_504:
                fail(row.case, f"status {row.status} / message {str(row.message)[:60]!r}: expected 504 and the daemon's message")
    rows.sort(key=lambda r: r.case)
    with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
        handle.write("case\tcall\tkind\tscript\tattempts_seen\trequests_logged\tconnects\trefused_connect_codes\texpected\traised\t"
                     "status\tcarried\telapsed_s\tok\n")
        for r in rows:
            handle.write("\t".join(str(x) for x in (r.case, r.call, r.kind, r.script, r.attempts, r.requests, r.connects,
                                                    ",".join(map(str, r.refused_codes)), r.expected_name, r.cls, r.status,
                                                    r.carried, f"{r.elapsed:.1f}", int(r.ok))) + "\n")
    seq_rows = [r for r in rows if r.case.startswith("seq/")]
    print(f"sequence cases: {len(seq_rows)}; matching the rule: {sum(r.ok for r in seq_rows)}", flush=True)
    for label in ("closed/", "unknown/"):
        part = [r for r in rows if r.case.startswith(label)]
        by = {}
        for r in part:
            by.setdefault((r.kind, r.cls), []).append(r.call)
        print(f"{label} cases {len(part)}: " + "; ".join(f"{k[0]} -> {k[1]}: {len(v)}" for k, v in sorted(by.items())), flush=True)
    print(f"uptime at the end: {os.popen('uptime').read().strip()}", flush=True)
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures of {len(rows)} cases", flush=True)
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
