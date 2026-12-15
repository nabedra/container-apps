#!/usr/bin/env python3
"""PYFT-004: writes are resent only when safe (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record (PYFT-004, and PYFT-011 for the exception classes), not from the
SDK source. Six write methods that differ in kind, against the scripted endpoint of shared/endpoint.py:

  cluster.deploy(App)         repeatable      POST   /v3/deploy                      (batch body)
  apps.stop(id)               repeatable      POST   /v3/apps/{id}:stop              (action, empty body)
  secrets.set(name, value)    repeatable      PUT    /v3/secrets/{name}              (value in the body)
  apps.remove(id)             repeatable      DELETE /v3/apps/{id}                   (no body)
  jobs.run(id)                non-repeatable  POST   /v3/jobs/{id}/runs              (1.1 name: crons.runs.trigger)
  apps.restart(id)            non-repeatable  POST   /v3/apps/{id}:restart

Per method: 6 definitive refusals (answered once, then a success is scripted: a resend would show as 2 requests),
a closed connection / 504 unknown_outcome / 503 unavailable on every attempt, a success, a local
ValidationError, and a failure followed by a success (the resend, with the same key and body, and a new key
for the next call). Also one read (cluster.status) and a refused connection for two writes.
Requests are counted from the endpoint log without the GET /v3/info handshake. Exit 0 when all hold.
"""

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, error, ok, raw, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

CONNECTS: list[int] = []  # destination ports of every socket.connect, for the refused-connection rows


def _hook(name, args):
    if name == "socket.connect":
        try:
            CONNECTS.append(args[1][1])
        except (IndexError, TypeError):
            pass


sys.addaudithook(_hook)

DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": "web", "revision": 3,
              "action": "created", "changes": []}
RESTARTED = dict(DEPLOYMENT, kind="app", action="restarted")
SECRET = {"name": "db-password", "version": 1, "updated_at": 1765275243000}
RUN = {"id": "report:1", "job_id": "report", "trigger": "manual", "revision": 2, "attempt": 1, "state": "pending",
       "created_at": 1765275243000, "attempts": []}
STATUS = {"id": "x", "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}


class Method:
    def __init__(self, name, repeatable, http, path, call, body, invalid):
        self.name, self.repeatable, self.http, self.path = name, repeatable, http, path
        self.call, self.body, self.invalid = call, body, invalid


METHODS = [
    Method("cluster.deploy", True, "POST", "/v3/deploy", lambda c: c.deploy(nca.App(id="web", image="nginx", port=80)),
           DEPLOYMENT, lambda c: c.deploy()),
    Method("apps.stop", True, "POST", "/v3/apps/web:stop", lambda c: c.apps.stop("web"), {},
           lambda c: c.apps.stop("Bad Id")),
    Method("secrets.set", True, "PUT", "/v3/secrets/db-password", lambda c: c.secrets.set("db-password", "s3cret-value"),
           SECRET, lambda c: c.secrets.set("db-password", 5)),
    Method("apps.remove", True, "DELETE", "/v3/apps/web", lambda c: c.apps.remove("web"), {"changes": []},
           lambda c: c.apps.remove("web", disconnect="yes")),
    Method("jobs.run", False, "POST", "/v3/jobs/report/runs", lambda c: c.jobs.run("report"), RUN,
           lambda c: c.jobs.run("")),
    Method("apps.restart", False, "POST", "/v3/apps/web:restart", lambda c: c.apps.restart("web"), RESTARTED,
           lambda c: c.apps.restart("")),
]
READ = Method("cluster.status", True, "GET", "/v3/cluster/status", lambda c: c.status(), STATUS, None)

# (HTTP status, code, class named by the record or the error table of the SDK)
REFUSALS = [
    (400, "invalid", "ValidationError"),
    (401, "unauthenticated", "AuthenticationError"),
    (403, "forbidden", "ForbiddenError"),
    (404, "not_found", "NotFoundError"),
    (409, "conflict", "ConflictError"),
    (410, "incompatible_api", None),  # PYFT-011 names no class for it: the observed one is only recorded
]
CLOSED = raw(b"", close=True)  # the request is read completely, then the connection is dropped
FAILURES_EVERY = (("closed", "connection closed after the request", CLOSED),
                  ("unknown", "504 unknown_outcome", error(504, "unknown_outcome")),
                  ("unavail", "503 unavailable", error(503, "unavailable")))


class Result:
    def __init__(self, requests, exc, elapsed):
        self.requests, self.exc, self.elapsed = requests, exc, elapsed

    @property
    def n(self):
        return len(self.requests)

    @property
    def gaps(self):
        return [round(b.at - a.at, 2) for a, b in zip(self.requests, self.requests[1:])]

    @property
    def cls(self):
        return type(self.exc).__name__ if self.exc else "-"


FAILURES, ROWS = [], []


def fail(row, why):
    FAILURES.append(f"{row}: {why}")
    print(f"FAIL {row}: {why}")


def play(ep, m, *answers, calls=1):
    ep.clear()
    ep.on(m.http, m.path, *answers)
    cluster = nca.Cluster(ep.url, api_key=ep.api_key)
    outs = []
    try:
        for _ in range(calls):
            start = len(ep.log)
            t0 = time.monotonic()
            exc = None
            try:
                m.call(cluster)
            except Exception as e:  # noqa: BLE001
                exc = e
            seen = [r for r in ep.log[start:] if r.path != "/v3/info"]
            outs.append(Result(seen, exc, time.monotonic() - t0))
    finally:
        cluster.close()
    return outs if calls > 1 else outs[0]


def record(case, m, scenario, res, expect, want_class="-", extra=""):
    status = getattr(res.exc, "status", None) if res.exc else None
    ROWS.append((case, m.name, "repeatable" if m.repeatable else "non-repeatable", scenario, res.n, res.gaps,
                 res.cls, status, expect, want_class, extra))


def same_request(case, res):
    first = res.requests[0]
    key = first.header("Idempotency-Key")
    for r in res.requests:
        if (r.method, r.target, r.body, r.header("Idempotency-Key")) != (first.method, first.target, first.body, key):
            fail(case, "a resend differs from the first request in method, target, body or Idempotency-Key")
            return key
    return key


def check_gaps(case, res):
    gaps = res.gaps
    if any(g < 0.4 for g in gaps):
        fail(case, f"a gap shorter than 0.4 s between attempts: {gaps}")
    if any(b < a for a, b in zip(gaps, gaps[1:])):
        fail(case, f"the backoff shrinks: {gaps}")


def closing(body, ep):
    data = json.dumps(body).encode()
    head = (f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(data)}\r\n"
            f"Connection: close\r\nX-NCA-Cluster-Id: {ep.cluster_id}\r\nX-Request-Id: req_warm\r\n\r\n").encode()
    return raw(head + data, close=True)


def exhausted_class(m, kind):
    if kind == "unavail":
        return "UnavailableError"
    return "TransportError" if m.repeatable else "UnknownOutcomeError"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-004"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    print(f"sdk {nca.__version__} from {src} tree sha256 {h.hexdigest()}")
    for name in ("TransportError", "UnknownOutcomeError", "UnavailableError", "ValidationError", "ConflictError",
                 "AuthenticationError", "ForbiddenError", "NotFoundError"):
        assert hasattr(errors, name), name

    with Endpoint(names=["cluster.example.com"]) as ep:
        for m in METHODS:
            print(f"== {m.name} ({'repeatable' if m.repeatable else 'non-repeatable'}) ==")
            # 1. the 6 non-retryable outcomes: answered once, then a success is scripted
            for status, code, cls in REFUSALS:
                case = f"{m.name}/{code}"
                res = play(ep, m, error(status, code), ok(m.body))
                record(case, m, f"{status} {code}, then 200", res, "1 request", cls or "(any)")
                if res.n != 1:
                    fail(case, f"{res.n} requests logged, expected exactly 1 (exception {res.cls})")
                if res.exc is None:
                    fail(case, "no exception: the scripted success after the refusal was reached")
                elif cls and res.cls != cls:
                    fail(f"{case} [class, PYFT-011 sentence]", f"raised {res.cls}, expected {cls}")
            # 2. a complete success: exactly one request
            res = play(ep, m, ok(m.body))
            record(f"{m.name}/success", m, "200", res, "1 request")
            if res.n != 1 or res.exc is not None:
                fail(f"{m.name}/success", f"{res.n} requests, exception {res.cls}: {res.exc}")
            # 3. a local ValidationError: nothing is sent
            ep.clear()
            ep.on(m.http, m.path, ok(m.body))
            cluster = nca.Cluster(ep.url, api_key=ep.api_key)
            exc = None
            try:
                m.invalid(cluster)
            except Exception as e:  # noqa: BLE001
                exc = e
            cluster.close()
            local = Result([r for r in ep.log if r.path != "/v3/info"], exc, 0)
            record(f"{m.name}/local-validation", m, "invalid argument", local, "0 write requests", "ValidationError")
            if local.n != 0 or type(exc) is not errors.ValidationError:
                fail(f"{m.name}/local-validation", f"{local.n} write requests, exception {local.cls}: {exc}")
            # 4. a failure on every attempt: 2 to 5 requests, and the class PYFT-011 assigns
            for kind, label, answer in FAILURES_EVERY:
                case = f"{m.name}/{kind}-every-attempt"
                res = play(ep, m, answer)
                want = exhausted_class(m, kind)
                record(case, m, label + " on every attempt", res, "2 to 5 requests", want)
                if not 2 <= res.n <= 5:
                    fail(case, f"{res.n} requests, expected between 2 and 5")
                if res.n >= 2:
                    same_request(case, res)
                    check_gaps(case, res)
                if res.cls != want:
                    fail(f"{case} [class, PYFT-011 sentence]", f"raised {res.cls}, expected {want}")
                if kind == "unknown" and not m.repeatable and getattr(res.exc, "status", None) != 504:
                    fail(f"{case} [class, PYFT-011 sentence]", f"status {getattr(res.exc, 'status', None)}, expected 504")
            # 5. a failure, then a success: the resend carries the same key and body; the next call has a new key
            for kind, label, answer in FAILURES_EVERY:
                case = f"{m.name}/{kind}-then-success"
                first, second = play(ep, m, answer, ok(m.body), ok(m.body), calls=2)
                new_key = bool(first.requests) and bool(second.requests) and (
                    second.requests[0].header("Idempotency-Key") != first.requests[0].header("Idempotency-Key"))
                record(case, m, label + ", then 200 (call 1); 200 (call 2)", first, "2 requests", "-",
                       f"call 2: {second.n} request(s), new key: {new_key}")
                if first.n != 2 or first.exc is not None:
                    fail(case, f"call 1: {first.n} requests, exception {first.cls}: {first.exc}")
                    continue
                if not same_request(case, first):
                    fail(case, "the write carries no Idempotency-Key")
                if second.n != 1 or second.exc is not None:
                    fail(case, f"call 2: {second.n} requests, exception {second.cls}")
                elif not new_key:
                    fail(case, "the next call reused the Idempotency-Key of the previous call")

        # a read: resent after the same failures within the same 5 attempts; not after a definitive answer
        print("== cluster.status (read) ==")
        for kind, label, answer in FAILURES_EVERY:
            case = f"{READ.name}/{kind}-every-attempt"
            res = play(ep, READ, answer)
            want = "UnavailableError" if kind == "unavail" else "TransportError"
            record(case, READ, label + " on every attempt", res, "2 to 5 requests", want)
            if not 2 <= res.n <= 5:
                fail(case, f"{res.n} requests, expected between 2 and 5")
            if res.n >= 2:
                same_request(case, res)
                check_gaps(case, res)
            if res.cls != want:
                fail(f"{case} [class, PYFT-011 sentence]", f"raised {res.cls}, expected {want}")
        res = play(ep, READ, error(409, "conflict"), ok(READ.body))
        record(f"{READ.name}/conflict", READ, "409 conflict, then 200", res, "1 request", "ConflictError")
        if res.n != 1 or res.cls != "ConflictError":
            fail(f"{READ.name}/conflict", f"{res.n} requests, exception {res.cls}")

    # a refused connection (nothing listening) for one repeatable and one non-repeatable write: the connection
    # attempts are counted with an audit hook; the handshake is done first, then the endpoint is stopped
    for m in (METHODS[2], METHODS[4]):
        ep2 = Endpoint().start()
        # the warm-up answers say "Connection: close", so the client keeps no idle connection to the endpoint
        ep2.on("GET", "/v3/info", closing({"cluster_id": ep2.cluster_id, "daemon_version": "1.2.2", "api_version": 3}, ep2))
        ep2.on(READ.http, READ.path, closing(STATUS, ep2))
        ep2.on(m.http, m.path, ok(m.body))
        cluster = nca.Cluster(ep2.url, api_key=ep2.api_key)
        cluster.status()
        port = ep2.port
        ep2.stop()
        time.sleep(0.3)
        before = len(CONNECTS)
        exc = None
        try:
            m.call(cluster)
        except Exception as e:  # noqa: BLE001
            exc = e
        cluster.close()
        connects = sum(1 for p in CONNECTS[before:] if p == port)
        case = f"{m.name}/refused-every-attempt"
        res = Result([], exc, 0)
        ROWS.append((case, m.name, "repeatable" if m.repeatable else "non-repeatable",
                     "connection refused on every attempt (column requests = connection attempts)", connects, [],
                     res.cls, None, "2 to 5 connection attempts", "TransportError", ""))
        if not 2 <= connects <= 5:
            fail(case, f"{connects} connection attempts, expected between 2 and 5")
        if res.cls != "TransportError":
            fail(f"{case} [class, PYFT-011 sentence]", f"raised {res.cls}, expected TransportError")

    with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
        handle.write("case\tmethod\tclass\tscenario\trequests\tgaps_s\traised\tstatus\texpected_requests\t"
                     "expected_class\tnote\n")
        for r in ROWS:
            handle.write("\t".join(str(c) for c in r) + "\n")
    by = {}
    for r in ROWS:
        by.setdefault(r[0].split("/", 1)[1], []).append(r[4])
    print(f"{len(ROWS)} rows; request counts by scenario (min-max): "
          + "; ".join(f"{k} {min(v)}-{max(v)}" for k, v in by.items()))
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
