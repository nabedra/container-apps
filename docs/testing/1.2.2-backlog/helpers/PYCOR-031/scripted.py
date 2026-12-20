#!/usr/bin/env python3
"""PYCOR-031, scripted part: usage.costs(prices=) against the scripted HTTPS endpoint. Expectations: EXPECTATIONS.txt.

    python3 scripted.py            the SDK of this clone (or $NCA_SDK_SRC)
Exit 0 only when every case passes. Prints one line per case.
"""
import itertools
import json
import sys
from datetime import date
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


START, END = date(2026, 12, 1), date(2026, 12, 9)
ROW = {"day": None, "group": {"kind": "app"}, "currency": "USD", "cpu": "1.00", "memory": "2.00", "disk": "0.00", "total": "3.00", "complete": True}
DEPLOY_RECEIPT = {"id": "d-9", "kind": "prices", "resource_id": "prices", "app_id": None, "revision": 99, "action": "created", "changes": []}

# Three rules with price strings that occur once each in a body, then the default rule. The literal wire form is written out here
# (strings as given: "0.040" stays "0.040"), not computed from the SDK.
RULES = {
    "R1": ({"capacity_type": "spot"}, "0.011", "0.0016", "0.10"),
    "R2": ({"tier": "gold", "zone": "a"}, "0.022", "0.0027", "0.20"),
    "R3": ({"zone": "b"}, "0.033", "0.0038", "0.30"),
}
DEFAULT = ({}, "0.040", "0.0050", "0.40")


def wire_rule(spec):
    match, cpu, memory, disk = spec
    return {"match": dict(match), "cpu_core_hour": cpu, "memory_gib_hour": memory, "disk_gib_month": disk}


def make_rule(spec):
    match, cpu, memory, disk = spec
    return Price(match=match, cpu_core_hour=cpu, memory_gib_hour=memory, disk_gib_month=disk)


def wire_sheet(order):
    return {"currency": "USD", "basis": "reserved", "rules": [wire_rule(RULES[name]) for name in order] + [wire_rule(DEFAULT)]}


def make_sheet(order):
    return PriceSheet(currency="USD", basis="reserved", rules=[make_rule(RULES[name]) for name in order] + [make_rule(DEFAULT)])


ORDERS = list(itertools.permutations(["R1", "R2", "R3"]))
CALLS: list = []


def costs_requests(ep):
    return [r for r in ep.log if r.method == "POST" and r.path == "/v3/usage:costs"]


def new_cluster(ep):
    ep.clear()
    ep.on("POST", "/v3/usage:costs", ok({"items": [ROW], "next_page_token": None}))
    ep.on("POST", "/v3/deploy", ok(DEPLOY_RECEIPT))
    return Cluster(ep.url, api_key=ep.api_key)


def case_wire_order(ep):
    """SC1: the body holds the rules in the order given, for the 6 orders."""
    for order in ORDERS:
        cluster = new_cluster(ep)
        sheet = make_sheet(order)
        rows = cluster.usage.costs(START, END, group_by=("kind", "machine_id"), labels={"team": "w"}, daily=True, prices=sheet)
        reqs = costs_requests(ep)
        label = "-".join(order)
        check(f"SC1 {label}: one request POST /v3/usage:costs, rows returned ({len(rows)})", len(reqs) == 1 and len(rows) == 1)
        if len(reqs) != 1:
            continue
        body = reqs[0].json()
        check(f"SC1 {label}: body prices equals the literal wire sheet, rules in the given order", body.get("prices") == wire_sheet(order), body.get("prices"))
        check(f"SC1 {label}: body rules list the 3 rules and the default in the given order",
              [r["cpu_core_hour"] for r in body["prices"]["rules"]] == [RULES[n][1] for n in order] + [DEFAULT[1]])
        text = reqs[0].body.decode()
        positions = [text.index(f'"{RULES[n][1]}"') for n in order] + [text.index(f'"{DEFAULT[1]}"')]
        check(f"SC1 {label}: in the raw body bytes the price strings occur in the given order", positions == sorted(positions), positions)
        rest = {k: v for k, v in body.items() if k != "prices"}
        check(f"SC1 {label}: the other fields of the body are as given",
              rest == {"start": "2026-12-01", "end": "2026-12-09", "group_by": ["kind", "machine_id"], "labels": {"team": "w"}, "daily": True}, rest)


def case_dict_roundtrip(ep):
    """SC2: to_dict and from_dict keep the order; equality and hash see the order."""
    sheets = {order: make_sheet(order) for order in ORDERS}
    for order, sheet in sheets.items():
        label = "-".join(order)
        want = [wire_rule(RULES[n]) for n in order] + [wire_rule(DEFAULT)]
        check(f"SC2 {label}: to_dict()['rules'] is in the given order", sheet.to_dict()["rules"] == want)
        again = PriceSheet.from_dict(sheet.to_dict())
        check(f"SC2 {label}: from_dict(to_dict()) has the same order and equals the sheet", again.to_dict()["rules"] == want and again == sheet)
        text = json.dumps(sheet.to_dict(), sort_keys=True)
        third = PriceSheet.from_dict(json.loads(text))
        check(f"SC2 {label}: from_dict(json text, sort_keys) has the same order", third.to_dict()["rules"] == want and third == sheet)
        cluster = new_cluster(ep)
        cluster.usage.costs(START, END, prices=third)
        body = costs_requests(ep)[0].json()
        check(f"SC2 {label}: costs(prices=from_dict(...)) sends the same order", body["prices"]["rules"] == want)
    values = list(sheets.values())
    check("SC2 six orders: no two sheets are equal", all(a != b for a, b in itertools.combinations(values, 2)))
    check("SC2 six orders: six different hashes", len({hash(s) for s in values}) == 6)


def case_get_order(ep):
    """SC3: prices.get() returns the rules in the order of the answer."""
    for order in ORDERS:
        ep.clear()
        answer = dict(wire_sheet(order), version=7)
        ep.on("GET", "/v3/prices", ok(answer))
        cluster = Cluster(ep.url, api_key=ep.api_key)
        sheet = cluster.prices.get()
        want = [wire_rule(RULES[n]) for n in order] + [wire_rule(DEFAULT)]
        check(f"SC3 {'-'.join(order)}: prices.get() rules are in the answer's order (version {sheet.version})", sheet.to_dict()["rules"] == want and sheet.version == 7)


def case_no_other_request(ep):
    """SC4: 10 calls, nothing else on the wire; costs() sends null."""
    cluster = new_cluster(ep)
    rules = [make_rule(RULES[n]) for n in ("R2", "R1", "R3")] + [make_rule(DEFAULT)]
    given = list(rules)
    sheet = PriceSheet(currency="USD", basis="reserved", rules=rules)
    before = sheet.to_dict()
    for _ in range(10):
        cluster.usage.costs(START, END, prices=sheet)
    seen = [(r.method, r.path) for r in ep.log]
    check("SC4 10 calls: 10 POST /v3/usage:costs", seen.count(("POST", "/v3/usage:costs")) == 10, seen)
    check("SC4 10 calls: no request other than GET /v3/info and the 10 POSTs", sorted(set(seen)) == [("GET", "/v3/info"), ("POST", "/v3/usage:costs")] and len(seen) == 11, seen)
    check("SC4 10 calls: every body's prices equals sheet.to_dict()", all(r.json()["prices"] == before for r in costs_requests(ep)))
    check("SC4 the sheet and the list passed in are unchanged (same order, equal to the copy made before)",
          sheet.to_dict() == before and rules == given and all(a is b for a, b in zip(sheet.rules, given)))
    ep.log.clear()
    cluster.usage.costs(START, END)
    body = costs_requests(ep)[0].json()
    check("SC4 costs() without prices sends prices null and starts no other request",
          body["prices"] is None and [(r.method, r.path) for r in ep.log] == [("POST", "/v3/usage:costs")], [(r.method, r.path) for r in ep.log])


def invalid_cases():
    """(name, thunk producing the call, expected path fragments). The thunk builds its sheet inside the call expression."""
    good = lambda: make_sheet(("R1", "R2", "R3"))  # noqa: E731
    r = lambda **kw: Price(**kw)  # noqa: E731
    default = lambda: Price(cpu_core_hour="1")  # noqa: E731
    yield "dict as prices", lambda c: c.usage.costs(START, END, prices=good().to_dict()), ["prices"]
    yield "str as prices", lambda c: c.usage.costs(START, END, prices="USD"), ["prices"]
    yield "Price as prices", lambda c: c.usage.costs(START, END, prices=default()), ["prices"]
    yield "list of Price as prices", lambda c: c.usage.costs(START, END, prices=[default()]), ["prices"]
    yield "last rule has a match", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[default(), r(match={"a": "b"})])), ["rules[1]", "match"]
    yield "empty rules", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[])), ["rules"]
    yield "currency usd", lambda c: c.usage.costs(START, END, prices=PriceSheet(currency="usd", rules=[default()])), ["currency"]
    yield "basis peak", lambda c: c.usage.costs(START, END, prices=PriceSheet(basis="peak", rules=[default()])), ["basis"]
    yield "price abc", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[Price(cpu_core_hour="abc")])), ["cpu_core_hour"]
    yield "19 fraction digits", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[Price(memory_gib_hour="0.1234567890123456789")])), ["memory_gib_hour"]
    yield "negative price", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[Price(disk_gib_month="-1")])), ["disk_gib_month"]
    yield "rule is a dict", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[{"cpu_core_hour": "1"}])), ["rules[0]"]
    yield "bad match key", lambda c: c.usage.costs(START, END, prices=PriceSheet(rules=[Price(match={"Bad Key": "x"}), default()])), ["match"]
    yield "from_dict unknown field", lambda c: c.usage.costs(START, END, prices=PriceSheet.from_dict(dict(wire_sheet(("R1", "R2", "R3")), extra=1))), ["extra"]
    yield "from_dict without rules", lambda c: c.usage.costs(START, END, prices=PriceSheet.from_dict({"currency": "USD", "basis": "used"})), ["rules"]
    bad = wire_sheet(("R1", "R2", "R3"))
    bad["rules"][1]["cpu_core_hour"] = "x1"
    yield "from_dict bad price in rule 1", lambda c: c.usage.costs(START, END, prices=PriceSheet.from_dict(bad)), ["rules[1]", "cpu_core_hour"]
    yield "valid sheet, start after end", lambda c: c.usage.costs(END, START, prices=good()), ["start", "end"]


def case_invalid(ep):
    """SC5: ValidationError with a path, 0 requests."""
    cluster = new_cluster(ep)
    for name, call, fragments in invalid_cases():
        ep.log.clear()
        got = None
        try:
            call(cluster)
        except Exception as exc:  # noqa: BLE001
            got = exc
        path = getattr(got, "path", None)
        exact = type(got) is E.ValidationError
        if "start" in fragments and "end" in fragments:
            named = isinstance(path, str) and any(f in path for f in fragments)
        else:
            named = isinstance(path, str) and all(f in path for f in fragments)
        check(f"SC5 {name}: exactly ValidationError, path {path!r} names {fragments}, 0 requests ({len(ep.log)})",
              exact and named and len(ep.log) == 0, (type(got).__name__, path, len(ep.log)))
    check("SC5 after all of them the endpoint saw 0 connections that failed", ep.failed_connections == 0)


def case_not_found(ep):
    """SC6: a missing sheet is a NotFoundError for costs() and prices.get(), not for prices=."""
    ep.clear()
    ep.on("POST", "/v3/usage:costs", lambda req: error(404, "not_found", "no price sheet is deployed") if req.json()["prices"] is None
          else ok({"items": [ROW], "next_page_token": None}))
    ep.on("GET", "/v3/prices", error(404, "not_found", "no price sheet is deployed"))
    ep.on("POST", "/v3/deploy", ok(DEPLOY_RECEIPT))
    cluster = Cluster(ep.url, api_key=ep.api_key)
    for label, call in (("costs() without prices", lambda: cluster.usage.costs(START, END)), ("prices.get()", cluster.prices.get)):
        try:
            call()
            got = None
        except Exception as exc:  # noqa: BLE001
            got = exc
        check(f"SC6 {label}: 404 not_found is NotFoundError (status {getattr(got, 'status', None)}, code {getattr(got, 'code', None)})",
              type(got) is E.NotFoundError and getattr(got, "status", None) == 404)
    rows = cluster.usage.costs(START, END, prices=make_sheet(("R1", "R2", "R3")))
    check("SC6 costs(prices=sheet) after those answers returns the rows", len(rows) == 1)


with Endpoint(names=["cluster.example.com"]) as ENDPOINT:
    print(f"sdk {nca.__file__}")
    for case in (case_wire_order, case_dict_roundtrip, case_get_order, case_no_other_request, case_invalid, case_not_found):
        try:
            case(ENDPOINT)
        except Exception as exc:  # noqa: BLE001
            check(f"{case.__name__} ran to its end", False, f"{type(exc).__name__}: {exc}")
print(f"{SEEN['ok']} ok, {len(FAILED)} failed")
for name in FAILED:
    print("  failed: " + name)
sys.exit(1 if FAILED else 0)
