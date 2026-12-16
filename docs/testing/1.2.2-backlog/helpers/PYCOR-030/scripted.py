#!/usr/bin/env python3
"""PYCOR-030, scripted part: usage.costs against the scripted HTTPS endpoint. Expectations: EXPECTATIONS.txt.

    python3 scripted.py            the SDK of this clone (or $NCA_SDK_SRC)
Exit 0 only when every case passes. Prints one line per case.
"""
import decimal
import json
import os
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from endpoint import Endpoint, error, ok, use_sdk  # noqa: E402

nca = use_sdk()
from nabedra_container_apps import Cluster, Price, PriceSheet  # noqa: E402
from nabedra_container_apps import errors as E  # noqa: E402

FAILED: list[str] = []
SEEN = {"ok": 0}


def check(name, cond, detail=""):
    if cond:
        SEEN["ok"] += 1
        print(f"ok    {name}")
    else:
        FAILED.append(name)
        print(f"FAIL  {name} {detail}")


VALUES = ["0.1", "0.2", "0.000000000000000001", "123456789012345678.123456789", "1234567890123456789012345678901234567890"]
WIDE = decimal.Context(prec=200)


def exact_sum(*parts):
    total = Decimal(0)
    for part in parts:
        total = WIDE.add(total, Decimal(part))
    return format(total, "f")


def row(cpu, memory, disk, total, **extra):
    return {"day": extra.get("day"), "group": extra.get("group", {"app_id": "a"}), "currency": extra.get("currency", "USD"),
            "cpu": cpu, "memory": memory, "disk": disk, "total": total, "complete": extra.get("complete", True)}


def answers():
    rows = []
    for index, value in enumerate(VALUES):
        for field in ("cpu", "memory", "disk"):
            cells = {"cpu": "0.00", "memory": "0.00", "disk": "0.00"}
            cells[field] = value
            rows.append(row(cells["cpu"], cells["memory"], cells["disk"], value, group={"app_id": f"v{index}-{field}"},
                            currency=("USD", "JPY", "EUR")[index % 3], complete=bool(index % 2)))
    sums = [("0.1", "0.2", "0"), ("0.000000000000000001",) * 3, (VALUES[3], "0.1", "0.2"), (VALUES[4], "0.000000000000000001", "0.1"),
            ("12.40", "3.10", "0.00")]
    for index, (a, b, c) in enumerate(sums):
        rows.append(row(a, b, c, exact_sum(a, b, c), group={"app_id": f"sum{index}"}, day="2026-12-09" if index == 2 else None))
    return rows


def case_exact():
    rows = answers()
    ep = ENDPOINT
    for label, prec in (("default context", None), ("caller context prec=3", 3)):
        ep.clear()
        ep.on("POST", "/v3/usage:costs", ok({"items": rows[:10], "next_page_token": "p2"}), ok({"items": rows[10:], "next_page_token": None}))
        cluster = Cluster(ep.url, api_key=ep.api_key)
        saved = decimal.getcontext().prec
        try:
            if prec:
                decimal.getcontext().prec = prec
            got = cluster.usage.costs(date(2026, 12, 1), date(2026, 12, 9))
            # compare without context rounding: Decimal equality is exact, the sums use a context of precision 200
            bad = []
            for wire, item in zip(rows, got):
                for field in ("cpu", "memory", "disk", "total"):
                    value = getattr(item, field)
                    if not isinstance(value, Decimal) or value != Decimal(wire[field]) or format(value, "f") != wire[field] \
                            or value.as_tuple() != Decimal(wire[field]).as_tuple():
                        bad.append((wire["group"], field, wire[field], str(value)))
                if item.total != WIDE.add(WIDE.add(item.cpu, item.memory), item.disk):
                    bad.append((wire["group"], "total!=cpu+memory+disk", wire["total"]))
                if item.currency != wire["currency"] or item.complete is not wire["complete"] or item.group != wire["group"] \
                        or (item.day.isoformat() if item.day else None) != wire["day"]:
                    bad.append((wire["group"], "currency/complete/group/day", item))
        finally:
            decimal.getcontext().prec = saved
        if bad and os.environ.get("PYCOR030_DETAIL"):
            for item in bad:
                print("      differs:", item)
        check(f"S1 {len(rows)} rows, exact values, {label}", len(got) == len(rows) and not bad,
              f"rows read {len(got)} of {len(rows)}; {len(bad)} differences, first: {bad[:3]}")
        posts = [r for r in ep.log if r.method == "POST"]
        check(f"S1 two pages followed ({label})", len(posts) == 2 and posts[0].query == "" and posts[1].query == "page_token=p2"
              and posts[0].body == posts[1].body, [(r.query) for r in posts])


def case_wire():
    sheet = PriceSheet(currency="EUR", basis="used", rules=[Price(match={"zone": "a"}, cpu_core_hour="0.04", memory_gib_hour="0.005",
                                                                  disk_gib_month="0.1"),
                                                            Price(cpu_core_hour="0.05", memory_gib_hour="0.006")])
    base = {"group_by": ["app_id"], "labels": {}, "daily": False, "prices": None}
    labels = {"team": "weather", "env": "prod"}
    sheet_wire = {"currency": "EUR", "basis": "used", "rules": [
        {"match": {"zone": "a"}, "cpu_core_hour": "0.04", "memory_gib_hour": "0.005", "disk_gib_month": "0.1"},
        {"match": {}, "cpu_core_hour": "0.05", "memory_gib_hour": "0.006", "disk_gib_month": "0"}]}
    combos = [
        ("1 defaults", (date(2026, 1, 5), date(2026, 12, 9)), {}, {**base, "start": "2026-01-05", "end": "2026-12-09"}),
        ("2 same day", (date(2028, 2, 29), date(2028, 2, 29)), {}, {**base, "start": "2028-02-29", "end": "2028-02-29"}),
        ("3 six group keys", (date(2026, 12, 1), date(2026, 12, 9)),
         {"group_by": ("kind", "app_id", "job_id", "volume", "machine_id", "instance_type")},
         {**base, "start": "2026-12-01", "end": "2026-12-09",
          "group_by": ["kind", "app_id", "job_id", "volume", "machine_id", "instance_type"]}),
        ("4 label groups", (date(2026, 12, 1), date(2026, 12, 9)), {"group_by": ["label:team", "machine_label:tier"]},
         {**base, "start": "2026-12-01", "end": "2026-12-09", "group_by": ["label:team", "machine_label:tier"]}),
        ("5 labels", (date(2026, 12, 1), date(2026, 12, 9)), {"labels": labels},
         {**base, "start": "2026-12-01", "end": "2026-12-09", "labels": labels}),
        ("6 daily", (date(2026, 12, 1), date(2026, 12, 9)), {"daily": True},
         {**base, "start": "2026-12-01", "end": "2026-12-09", "daily": True}),
        ("7 prices", (date(2026, 12, 1), date(2026, 12, 9)), {"prices": sheet},
         {**base, "start": "2026-12-01", "end": "2026-12-09", "prices": sheet_wire}),
        ("8 all together", (date(2026, 12, 1), date(2026, 12, 9)),
         {"group_by": ["app_id", "label:team"], "labels": labels, "daily": True, "prices": sheet},
         {"start": "2026-12-01", "end": "2026-12-09", "group_by": ["app_id", "label:team"], "labels": labels, "daily": True,
          "prices": sheet_wire}),
    ]
    check("S2 PriceSheet.to_dict is the literal wire form", sheet.to_dict() == sheet_wire, sheet.to_dict())
    for name, (start, end), kwargs, want in combos:
        ENDPOINT.clear()
        ENDPOINT.on("POST", "/v3/usage:costs", ok({"items": [], "next_page_token": None}))
        cluster = Cluster(ENDPOINT.url, api_key=ENDPOINT.api_key)
        cluster.usage.costs(start, end, **kwargs)
        posts = [r for r in ENDPOINT.log if r.method == "POST"]
        others = [(r.method, r.path) for r in ENDPOINT.log if r.method != "POST"]
        body = json.loads(posts[0].body) if posts else None
        check(f"S2 combination {name}: one POST /v3/usage:costs, body as given",
              len(posts) == 1 and posts[0].path == "/v3/usage:costs" and posts[0].query == "" and body == want
              and set(others) <= {("GET", "/v3/info")}, f"got {body}; want {want}; others {others}")


def case_invalid():
    cases = [
        ("start after end", lambda c: c.usage.costs(date(2026, 12, 9), date(2026, 12, 1))),
        ("non-date start", lambda c: c.usage.costs("2026-12-01", date(2026, 12, 9))),
        ("empty group_by", lambda c: c.usage.costs(date(2026, 12, 1), date(2026, 12, 9), group_by=())),
        ("unknown group_by key", lambda c: c.usage.costs(date(2026, 12, 1), date(2026, 12, 9), group_by=("nonsense",))),
        ("prices is a dict", lambda c: c.usage.costs(date(2026, 12, 1), date(2026, 12, 9), prices={"currency": "USD"})),
    ]
    for name, call in cases:
        ENDPOINT.clear()
        cluster = Cluster(ENDPOINT.url, api_key=ENDPOINT.api_key)
        try:
            call(cluster)
        except E.ValidationError as exc:
            raised = type(exc).__name__
        except Exception as exc:  # noqa: BLE001
            raised = type(exc).__name__
        else:
            raised = None
        check(f"S3 {name}: ValidationError, 0 requests", raised == "ValidationError" and len(ENDPOINT.log) == 0,
              f"raised {raised}, {len(ENDPOINT.log)} requests")
    # a datetime is not a date either (beside the 5 of the record)
    ENDPOINT.clear()
    cluster = Cluster(ENDPOINT.url, api_key=ENDPOINT.api_key)
    try:
        cluster.usage.costs(datetime(2026, 12, 1), date(2026, 12, 9))
        raised = None
    except E.ValidationError:
        raised = "ValidationError"
    check("S3b (beside the 5) a datetime start: ValidationError, 0 requests", raised == "ValidationError" and not ENDPOINT.log)


def case_not_found():
    ENDPOINT.clear()
    ENDPOINT.on("POST", "/v3/usage:costs", error(404, "not_found", "no price sheet is deployed"))
    cluster = Cluster(ENDPOINT.url, api_key=ENDPOINT.api_key)
    try:
        cluster.usage.costs(date(2026, 12, 1), date(2026, 12, 9))
    except E.NotFoundError as exc:
        check("S4 not_found answer raises NotFoundError", getattr(exc, "status", 404) == 404 and exc.code == "not_found",
              (getattr(exc, "status", None), exc.code))
    except Exception as exc:  # noqa: BLE001
        check("S4 not_found answer raises NotFoundError", False, type(exc).__name__)
    else:
        check("S4 not_found answer raises NotFoundError", False, "no error")


if __name__ == "__main__":
    print(f"sdk: {nca.__file__}")
    with Endpoint(names=["cluster.example.com"]) as ENDPOINT:
        case_exact()
        case_wire()
        case_invalid()
        case_not_found()
    print(f"{SEEN['ok']} ok, {len(FAILED)} failed")
    for name in FAILED:
        print("  failed:", name)
    sys.exit(1 if FAILED else 0)
