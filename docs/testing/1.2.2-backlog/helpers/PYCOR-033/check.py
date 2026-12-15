#!/usr/bin/env python3
"""PYCOR-033: unsupported features raise UnavailableError and are never ignored (Python SDK, 1.2.2).

    python3 check.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Expectations come from the record (PYCOR-033), not from the SDK source. The 13 calls of the record, by their
1.2.2 form (webhooks.deploy, prices.deploy and Autoscale are declarations of cluster.deploy):

   1 App(scale=Autoscale(...))  cluster.deploy(App(..., scale=Autoscale(...)))   POST /v3/deploy
   2 apps.metrics_push          apps.metrics_push(...)                           POST /v3/apps/web/metrics
   3 usage.query                usage.query(...)                                 GET  /v3/usage
   4 usage.costs                usage.costs(...)                                 POST /v3/usage:costs
   5 prices.get                 prices.get()                                     GET  /v3/prices
   6 prices.deploy              cluster.deploy(PriceSheet(...))                  POST /v3/deploy
   7 prices.remove              prices.remove(if_version=3)                      DELETE /v3/prices
   8 webhooks.list              webhooks.list()                                  GET  /v3/webhooks
   9 webhooks.get               webhooks.get("hook")                             GET  /v3/webhooks/hook
  10 webhooks.deploy            cluster.deploy(Webhook(...))                     POST /v3/deploy
  11 webhooks.remove            webhooks.remove("hook", if_version=4)            DELETE /v3/webhooks/hook
  12 webhooks.test              webhooks.test("hook")                            POST /v3/webhooks/hook:test
  13 webhooks.deliveries        webhooks.deliveries("hook", limit=7)             GET  /v3/webhooks/hook/deliveries

Per call, on one Cluster object and one scripted endpoint (shared/endpoint.py):
  A. the endpoint answers 503 `unavailable` with a feature message and a request id on every request:
     UnavailableError with that message and request id, 1 to 5 requests, no value returned, every argument of the
     call present in the first request.
  B. the same endpoint, the same Cluster object, now answering normally: the call returns the answer's value in one request.
For the three deploys, after A: a pause, then the log holds only attempts of that deploy (same body and key, no other
request, no second write); the same call again raises UnavailableError.
Exit 0 when all hold.
"""

import argparse
import hashlib
import sys
import time
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, error, ok, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors

DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": "web", "revision": 3,
              "action": "created", "changes": []}
WEBHOOK = {"id": "hook", "url": "https://hooks.example.com/nca", "events": ["app.*"], "secret": {"secret": "hook-key"},
           "infrastructure": False}
SHEET = {"currency": "EUR", "basis": "used",
         "rules": [{"match": {}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0.10"}]}
USAGE = {"day": "2026-01-01", "group": {"app_id": "web", "kind": "app"}, "pod_ms": 86400000,
         "cpu_reserved_core_ms": 86400000, "cpu_used_core_ms": 43200000, "cpu_burst_core_ms": 0,
         "memory_reserved_mib_ms": 5000, "memory_used_mib_ms": 4000, "memory_burst_mib_ms": 0, "disk_mib_ms": 7,
         "complete": True}
COST = {"day": "2026-01-01", "group": {"app_id": "web", "kind": "app"}, "currency": "EUR", "cpu": "0.96",
        "memory": "0.01", "disk": "0.00", "total": "0.97", "complete": True}
DELIVERY = {"id": "dlv-1", "event_id": 7, "attempts": 2, "state": "delivered", "last_attempt_at": 1765275243000,
            "message": "200 OK"}
TIMESTAMP = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
TIMESTAMP_MS = 1767323045000  # 2026-01-02T03:04:05Z, computed by hand

SHEET_SPEC = nca.PriceSheet(currency="EUR", basis="used",
                            rules=[nca.Price(cpu_core_hour="0.04", memory_gib_hour="0.005", disk_gib_month="0.10")])
WEBHOOK_SPEC = nca.Webhook("hook", url="https://hooks.example.com/nca", events=["app.*"], secret=nca.Secret("hook-key"))
APP_SPEC = nca.App(id="web", image="nginx", port=80, scale=nca.Autoscale(min=1, max=5))


def query_of(request):
    return parse_qsl(urlsplit(request.target).query, keep_blank_values=True)


def first_spec(request):
    return request.json()["resources"][0]["spec"]


def first_kind(request):
    return request.json()["resources"][0]["kind"]


class Case:
    def __init__(self, n, record_name, form, http, path, call, answer, value_ok, args_ok, deploy=False):
        self.n, self.record_name, self.form, self.http, self.path = n, record_name, form, http, path
        self.call, self.answer, self.value_ok, self.args_ok, self.deploy = call, answer, value_ok, args_ok, deploy


CASES = [
    Case(1, "App(scale=Autoscale(...))", "cluster.deploy(App(..., scale=Autoscale(min=1, max=5)))", "POST", "/v3/deploy",
         lambda c: c.deploy(APP_SPEC), ok(DEPLOYMENT),
         lambda v: type(v).__name__ == "Deployment" and (v.id, v.revision, v.action) == ("dep-1", 3, "created"),
         lambda r: first_kind(r) == "app" and first_spec(r)["scale"]["min"] == 1 and first_spec(r)["scale"]["max"] == 5,
         deploy=True),
    Case(2, "apps.metrics_push", "apps.metrics_push('web', 'queue_depth', 2.5, pod_id='pod-1', timestamp=...)", "POST",
         "/v3/apps/web/metrics",
         lambda c: c.apps.metrics_push("web", "queue_depth", 2.5, pod_id="pod-1", timestamp=TIMESTAMP), ok({}),
         lambda v: v is None,
         lambda r: r.json() == {"name": "queue_depth", "value": 2.5, "pod_id": "pod-1", "timestamp": TIMESTAMP_MS}),
    Case(3, "usage.query", "usage.query(2026-01-01, 2026-01-31, group_by=('app_id','kind'), labels, daily=True)", "GET",
         "/v3/usage",
         lambda c: c.usage.query(date(2026, 1, 1), date(2026, 1, 31), group_by=("app_id", "kind"),
                                 labels={"team": "core"}, daily=True),
         ok({"items": [USAGE]}),
         lambda v: isinstance(v, list) and len(v) == 1 and v[0].pod_ms == 86400000 and v[0].group["app_id"] == "web",
         lambda r: dict(query_of(r)) == {"start": "2026-01-01", "end": "2026-01-31", "group_by": "app_id,kind",
                                         "label": "team=core", "daily": "true"}),
    Case(4, "usage.costs", "usage.costs(2026-01-01, 2026-01-31, group_by=('app_id','kind'), labels, daily=True, prices=sheet)",
         "POST", "/v3/usage:costs",
         lambda c: c.usage.costs(date(2026, 1, 1), date(2026, 1, 31), group_by=("app_id", "kind"),
                                 labels={"team": "core"}, daily=True, prices=SHEET_SPEC),
         ok({"items": [COST]}),
         lambda v: isinstance(v, list) and len(v) == 1 and str(v[0].total) == "0.97" and v[0].currency == "EUR",
         lambda r: (lambda b: b["start"] == "2026-01-01" and b["end"] == "2026-01-31" and b["group_by"] == ["app_id", "kind"]
                    and b["labels"] == {"team": "core"} and b["daily"] is True and b["prices"]["currency"] == "EUR"
                    and b["prices"]["rules"][0]["cpu_core_hour"] == "0.04")(r.json())),
    Case(5, "prices.get", "prices.get()", "GET", "/v3/prices", lambda c: c.prices.get(), ok(SHEET),
         lambda v: type(v).__name__ == "PriceSheet" and (v.currency, v.basis, v.rules[0].cpu_core_hour) == ("EUR", "used", "0.04"),
         lambda r: r.path == "/v3/prices"),
    Case(6, "prices.deploy", "cluster.deploy(PriceSheet(currency='EUR', basis='used', rules=[Price(...)]))", "POST",
         "/v3/deploy", lambda c: c.deploy(SHEET_SPEC), ok(DEPLOYMENT),
         lambda v: type(v).__name__ == "Deployment" and (v.id, v.revision) == ("dep-1", 3),
         lambda r: first_kind(r) == "prices" and first_spec(r)["currency"] == "EUR" and first_spec(r)["basis"] == "used"
         and first_spec(r)["rules"][0]["cpu_core_hour"] == "0.04", deploy=True),
    Case(7, "prices.remove", "prices.remove(if_version=3)", "DELETE", "/v3/prices",
         lambda c: c.prices.remove(if_version=3), ok({"revision": 4, "removed": True}), lambda v: v is None,
         lambda r: r.header("If-Match") == "3"),
    Case(8, "webhooks.list", "webhooks.list()", "GET", "/v3/webhooks", lambda c: c.webhooks.list(), ok({"items": [WEBHOOK]}),
         lambda v: isinstance(v, list) and len(v) == 1 and v[0].id == "hook" and v[0].url == WEBHOOK["url"],
         lambda r: r.path == "/v3/webhooks"),
    Case(9, "webhooks.get", "webhooks.get('hook')", "GET", "/v3/webhooks/hook", lambda c: c.webhooks.get("hook"),
         ok(WEBHOOK), lambda v: type(v).__name__ == "Webhook" and v.id == "hook" and v.events == ("app.*",),
         lambda r: r.path == "/v3/webhooks/hook"),
    Case(10, "webhooks.deploy", "cluster.deploy(Webhook('hook', url=..., events=['app.*'], secret=Secret('hook-key')))",
         "POST", "/v3/deploy", lambda c: c.deploy(WEBHOOK_SPEC), ok(DEPLOYMENT),
         lambda v: type(v).__name__ == "Deployment" and (v.id, v.revision) == ("dep-1", 3),
         lambda r: first_kind(r) == "webhook" and first_spec(r)["id"] == "hook" and first_spec(r)["url"] == WEBHOOK["url"]
         and first_spec(r)["events"] == ["app.*"] and first_spec(r)["secret"] == {"secret": "hook-key"}, deploy=True),
    Case(11, "webhooks.remove", "webhooks.remove('hook', if_version=4)", "DELETE", "/v3/webhooks/hook",
         lambda c: c.webhooks.remove("hook", if_version=4), ok({"revision": 5, "removed": True}),
         lambda v: v is None, lambda r: r.path == "/v3/webhooks/hook" and r.header("If-Match") == "4"),
    Case(12, "webhooks.test", "webhooks.test('hook')", "POST", "/v3/webhooks/hook:test", lambda c: c.webhooks.test("hook"),
         ok({"ok": True, "message": "delivered"}),
         lambda v: type(v).__name__ == "CheckResult" and v.ok is True and v.message == "delivered",
         lambda r: r.path == "/v3/webhooks/hook:test"),
    Case(13, "webhooks.deliveries", "webhooks.deliveries('hook', limit=7)", "GET", "/v3/webhooks/hook/deliveries",
         lambda c: c.webhooks.deliveries("hook", limit=7), ok({"items": [DELIVERY]}),
         lambda v: isinstance(v, list) and len(v) == 1 and (v[0].id, v[0].event_id, v[0].attempts, v[0].state)
         == ("dlv-1", 7, 2, "delivered"),
         lambda r: r.path == "/v3/webhooks/hook/deliveries" and dict(query_of(r)).get("limit") == "7"),
]

FAILURES, ROWS, REQUEST_LOG = [], [], []
NOVALUE = object()


def fail(row, why):
    FAILURES.append(f"{row}: {why}")
    print(f"FAIL {row}: {why}")


def run_call(ep, cluster, case):
    start = len(ep.log)
    t0 = time.monotonic()
    value, exc = NOVALUE, None
    try:
        value = case.call(cluster)
    except Exception as e:  # noqa: BLE001
        exc = e
    seen = [r for r in ep.log[start:] if r.path != "/v3/info"]
    return value, exc, seen, time.monotonic() - t0


def note(case, phase, seen):
    base = seen[0].at if seen else 0
    for i, r in enumerate(seen):
        REQUEST_LOG.append((case.n, case.record_name, phase, i + 1, round(r.at - base, 2), r.method, r.target,
                            r.header("Idempotency-Key") or "-", r.header("If-Match") or "-",
                            hashlib.sha256(r.body).hexdigest()[:12] if r.body else "-", len(r.body)))


def args_ok(case, seen):
    try:
        return bool(seen) and bool(case.args_ok(seen[0]))
    except Exception:  # noqa: BLE001
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYCOR-033"))
    out = Path(parser.parse_args().out)
    out.mkdir(parents=True, exist_ok=True)
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    print(f"sdk {nca.__version__} from {src} tree sha256 {h.hexdigest()}")
    assert hasattr(errors, "UnavailableError")

    with Endpoint(names=["cluster.example.com"]) as ep:
        for case in CASES:
            row = f"{case.n:02d} {case.record_name}"
            message = f"{case.record_name} is not available on this cluster"
            request_id = f"req_feature_{case.n:02d}"
            ep.clear()
            ep.on(case.http, case.path, error(503, "unavailable", message=message, request_id=request_id))
            cluster = nca.Cluster(ep.url, api_key=ep.api_key)
            try:
                # A. unavailable on every request
                value, exc, seen, took = run_call(ep, cluster, case)
                note(case, "A unavailable", seen)
                cls = type(exc).__name__ if exc else "-"
                n = len(seen)
                gaps = [round(b.at - a.at, 2) for a, b in zip(seen, seen[1:])]
                if type(exc) is not errors.UnavailableError:
                    fail(f"{row} [A]", f"raised {cls}: {exc}")
                else:
                    if exc.message != message:
                        fail(f"{row} [A message]", f"message {exc.message!r}, expected {message!r}")
                    if exc.request_id != request_id:
                        fail(f"{row} [A request id]", f"request_id {exc.request_id!r}, expected {request_id!r}")
                    if exc.status != 503:
                        fail(f"{row} [A status]", f"status {exc.status}")
                if value is not NOVALUE:
                    fail(f"{row} [A value]", f"the call returned {value!r} instead of raising")
                if not 1 <= n <= 5:
                    fail(f"{row} [A attempts]", f"{n} requests, expected 1 to 5")
                carried = args_ok(case, seen)
                if not carried:
                    fail(f"{row} [A arguments]", "the first request does not carry every argument of the call")
                if len({(r.method, r.target, r.body, r.header("Idempotency-Key")) for r in seen}) > 1:
                    fail(f"{row} [A attempts]", "an attempt differs from the first in method, target, body or key")
                again = ""
                if case.deploy:
                    time.sleep(1.5)
                    after = [r for r in ep.log if r.path != "/v3/info"]
                    others = [r for r in after if (r.method, r.path) != ("POST", "/v3/deploy")]
                    if len(after) != n or others:
                        fail(f"{row} [A no second write]",
                             f"{len(after)} requests after the failed deploy ({n} during it); others: "
                             f"{[(r.method, r.target) for r in others]}")
                    value2, exc2, seen2, _ = run_call(ep, cluster, case)
                    note(case, "A2 same call again", seen2)
                    if type(exc2) is not errors.UnavailableError or value2 is not NOVALUE:
                        fail(f"{row} [A same call again]", f"raised {type(exc2).__name__ if exc2 else '-'}, value {value2!r}")
                    again = (f"after 1.5 s: {len(after)} requests in the log, {len(others)} other than POST /v3/deploy; "
                             f"same call again: {len(seen2)} requests, raised {type(exc2).__name__ if exc2 else '-'}")
                ROWS.append((case.n, case.record_name, case.form, "A unavailable on every request", n, gaps, cls,
                             getattr(exc, "status", None), getattr(exc, "message", None), getattr(exc, "request_id", None),
                             "returned nothing" if value is NOVALUE else f"returned {value!r}", carried,
                             f"{round(took, 1)}s", again))

                # B. the same endpoint and Cluster object, answering normally
                ep.clear()
                ep.on(case.http, case.path, case.answer)
                value, exc, seen, took = run_call(ep, cluster, case)
                note(case, "B normal", seen)
                try:
                    good = exc is None and bool(case.value_ok(value))
                except Exception:  # noqa: BLE001
                    good = False
                if not good:
                    fail(f"{row} [B]", f"raised {type(exc).__name__ if exc else '-'}: {exc}; value {value!r}")
                if len(seen) != 1:
                    fail(f"{row} [B requests]", f"{len(seen)} requests, expected 1")
                carried_b = args_ok(case, seen)
                if not carried_b:
                    fail(f"{row} [B arguments]", "the request does not carry every argument of the call")
                ROWS.append((case.n, case.record_name, case.form, "B normal answer", len(seen), [],
                             type(exc).__name__ if exc else "-", None, None, None,
                             f"returned {value!r}", carried_b, f"{round(took, 1)}s", ""))
            finally:
                cluster.close()
            print(f"{row}: A {n} requests, {cls}; B {'ok' if good else 'FAILED'}")

    with open(out / "cases.tsv", "w", encoding="utf-8") as handle:
        handle.write("n\trecord_name\t1.2.2_form\tscenario\trequests\tgaps_s\traised\tstatus\tmessage\trequest_id\tresult\t"
                     "arguments_in_first_request\telapsed\tnote\n")
        for r in ROWS:
            handle.write("\t".join(str(c) for c in r) + "\n")
    with open(out / "requests.tsv", "w", encoding="utf-8") as handle:
        handle.write("n\trecord_name\tphase\tseq\tat_s\tmethod\ttarget\tidempotency_key\tif_match\tbody_sha256_12\tbody_bytes\n")
        for r in REQUEST_LOG:
            handle.write("\t".join(str(c) for c in r) + "\n")
    a_counts = [r[4] for r in ROWS if r[3].startswith("A")]
    print(f"{len(CASES)} calls; attempts under unavailable: min {min(a_counts)} max {max(a_counts)}")
    print(f"{'PASS' if not FAILURES else 'FAIL'}: {len(FAILURES)} failures")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
