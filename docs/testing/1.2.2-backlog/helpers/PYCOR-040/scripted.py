#!/usr/bin/env python3
"""PYCOR-040, scripted part: ``usage.query`` returns exact integer rows (Python SDK 1.2.2).

    python3 scripted.py [--out DIR]        SDK under test: $NCA_SDK_SRC, default sdk/python/src

Everything is fixed here before the run. The expectations come from the record and from admin API v3
(docs/api/v3.md, with v2.md section 11.12 where v3 keeps the route), not from the SDK source. Reading table: the
record's group key ``cron`` is the job id of 1.2 and goes on the wire as ``job_id`` (v3.md: "Group usage by
``job_id``"); the other seven keys are unchanged.

A  12 answers, each from a scripted HTTPS endpoint (shared/endpoint.py) that logs every request. The counters are sent
   as JSON integers, in the digits of the Python ints below (checked in the text of the body). For every answer:
   - the requests: one ``GET /v3/usage`` per page (A01 has 2 pages, so 2 requests, the second one carrying the
     ``page_token`` of the first answer and nothing else new), no body, and the query holds exactly ``start`` and
     ``end`` as ``YYYY-MM-DD`` (end inclusive, as given), ``group_by`` as ONE comma list in the order given (the
     default ``app_id`` when none is given), one ``label=<key>=<value>`` pair per label, ``daily=true`` when
     daily=True, and for daily=False either no ``daily`` pair or ``daily=false``; nothing else.
   - the rows: a list of ``UsageRow`` as long as the answers' items together, in the answer's order; ``day`` is exactly
     a ``datetime.date`` equal to the answer's day when daily=True and ``None`` otherwise; ``group`` equals the answer's
     group (same keys, same order, ``str`` or ``None`` values, a key whose value is null stays in the dict); each of
     the 8 ``*_ms`` counters has ``type(x) is int`` and equals the integer written in the answer; ``complete`` is
     exactly the bool of the answer; the dataclass has exactly the 11 fields day, group, pod_ms, cpu_reserved_core_ms,
     cpu_used_core_ms, cpu_burst_core_ms, memory_reserved_mib_ms, memory_used_mib_ms, memory_burst_mib_ms,
     disk_mib_ms, complete.
B  8 invalid arguments raise ``ValidationError`` and the endpoint sees 0 requests (not even the handshake):
   start after end; start a ``str``; end an ``int``; end ``None``; ``group_by=()``; a repeated key; an unknown key;
   ``machine_label:`` (an empty label key). Extra, not among the 8 and only reported: ``group_by`` a plain string,
   ``cron`` (a name 1.2 removed), a ``datetime`` start. For the plain string and ``cron`` the expectation is the same
   (``ValidationError``, 0 requests); the ``datetime`` is only observed.
C  every group_by key the record lists reaches the wire as given: one call per key (kind, app_id, job_id, volume,
   machine_id, instance_type, label:team, machine_label:zone, and the forms label:a.b_c-d and machine_label:rack-1),
   the decoded query holds ``group_by`` equal to that key; then one call with the 8 keys together, in this order.
Exit 0 when all hold.
"""
from __future__ import annotations

import argparse
import dataclasses
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import Endpoint, ok, use_sdk  # noqa: E402

nca = use_sdk()
ValidationError = nca.errors.ValidationError

ap = argparse.ArgumentParser()
ap.add_argument("--out", default=None)
ARGS = ap.parse_args()
OUT = Path(ARGS.out) if ARGS.out else None
LOG = open(OUT / "scripted.log", "w") if OUT else None
ROWS: list[str] = []
CHECKS: list[tuple[str, bool, str]] = []

COUNTERS = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
            "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
FIELDS = ("day", "group") + COUNTERS + ("complete",)


def say(text: str) -> None:
    print(text, flush=True)
    if LOG:
        LOG.write(text + "\n")
        LOG.flush()


def check(name: str, passed: bool, detail: object = "") -> bool:
    CHECKS.append((name, bool(passed), str(detail)))
    say(f"{'ok  ' if passed else 'FAIL'} {name}" + (f"  [{detail}]" if detail != "" else ""))
    return bool(passed)


def load() -> str:
    with open("/proc/loadavg") as f:
        return " ".join(f.read().split()[:3])


def usage_requests(ep: Endpoint) -> list:
    return [r for r in ep.log if r.path != "/v3/info"]


def wire(day, group, values, complete) -> dict:
    """One row of an answer. ``values`` are the 8 counters (a list of ints, or one int for all 8)."""
    if isinstance(values, int):
        values = [values] * 8
    assert len(values) == 8
    return {"day": day, "group": group, **dict(zip(COUNTERS, values)), "complete": complete}


TODAY = datetime.now(timezone.utc).date()
D = lambda s: date.fromisoformat(s)  # noqa: E731

SMALL = [1, 2, 3, 4, 5, 6, 7, 8]
MID = [86_400_000, 172_800_000, 43_200_000, 21_600_000, 5_529_600_000, 11_059_200_000, 2_764_800_000, 1_382_400_000]
# above 2**53 and not representable by a float, all different: a float would round every one of them
BIG = [2**62 + 1, 2**62 + 2**20 + 3, 2**55 + 1, 2**60 + 7, 2**58 - 1, 2**54 + 3, 2**56 + 5, 2**53 + 2**40 + 1]

CASES = [
    # A01: the default group_by, a past range, two pages
    dict(id="A01", what="default group_by, past range, 2 pages",
         args=(D("2026-11-01"), D("2026-11-30")), kw={},
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "app_id")],
         pages=[[wire(None, {"app_id": "api"}, SMALL, True), wire(None, {"app_id": "worker"}, [0, 0, 0, 0, 0, 0, 0, 0], True)],
                [wire(None, {"app_id": None}, MID, True)]]),
    # A02: kind
    dict(id="A02", what="group_by kind",
         args=(D("2026-11-01"), D("2026-11-30")), kw=dict(group_by=("kind",)),
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "kind")],
         pages=[[wire(None, {"kind": "app"}, MID, True), wire(None, {"kind": "job"}, SMALL, True),
                 wire(None, {"kind": "machine"}, [0, 7_776_000_000, 0, 0, 3_456_000_000, 0, 0, 0], True),
                 wire(None, {"kind": "volume"}, [0, 0, 0, 0, 0, 0, 0, 25_920_000_000], True)]]),
    # A03: kind and app_id; the idle capacity row has app_id null
    dict(id="A03", what="group_by kind,app_id, idle row with app_id None",
         args=(D("2026-11-01"), D("2026-11-30")), kw=dict(group_by=("kind", "app_id")),
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "kind,app_id")],
         pages=[[wire(None, {"kind": "app", "app_id": "api"}, MID, True),
                 wire(None, {"kind": "machine", "app_id": None}, [0, 604_800_000, 0, 0, 1_209_600_000, 0, 0, 0], True)]]),
    # A04: job_id (the record's cron)
    dict(id="A04", what="group_by job_id (record: cron), None group",
         args=(D("2026-11-01"), D("2026-11-30")), kw=dict(group_by=("job_id",)),
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "job_id")],
         pages=[[wire(None, {"job_id": "nightly"}, SMALL, True), wire(None, {"job_id": None}, MID, True)]]),
    # A05: volume
    dict(id="A05", what="group_by volume, None group",
         args=(D("2026-11-01"), D("2026-11-30")), kw=dict(group_by=("volume",)),
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "volume")],
         pages=[[wire(None, {"volume": "data"}, [0, 0, 0, 0, 0, 0, 0, 6_912_000_000], True),
                 wire(None, {"volume": None}, MID, True)]]),
    # A06: machine_id and instance_type
    dict(id="A06", what="group_by machine_id,instance_type, None group",
         args=(D("2026-11-01"), D("2026-11-30")), kw=dict(group_by=("machine_id", "instance_type")),
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "machine_id,instance_type")],
         pages=[[wire(None, {"machine_id": "m-1", "instance_type": "t3.small"}, MID, True),
                 wire(None, {"machine_id": "m-2", "instance_type": None}, SMALL, True)]]),
    # A07: workload and machine labels as keys, and a filter with two labels
    dict(id="A07", what="group_by label:team,machine_label:zone with labels filter (2 labels)",
         args=(D("2026-11-01"), D("2026-11-30")),
         kw=dict(group_by=("label:team", "machine_label:zone"), labels={"team": "weather", "tier": "gold"}),
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "label:team,machine_label:zone"),
                ("label", "team=weather"), ("label", "tier=gold")],
         pages=[[wire(None, {"label:team": "weather", "machine_label:zone": "eu-1"}, MID, True),
                 wire(None, {"label:team": "weather", "machine_label:zone": None}, SMALL, True)]]),
    # A08: daily, 3 days, a None group
    dict(id="A08", what="daily=True, 3 days x 2 groups, None group",
         args=(D("2026-11-28"), D("2026-11-30")), kw=dict(daily=True),
         query=[("start", "2026-11-28"), ("end", "2026-11-30"), ("group_by", "app_id"), ("daily", "true")],
         pages=[[wire("2026-11-28", {"app_id": "api"}, MID, True), wire("2026-11-28", {"app_id": None}, SMALL, True),
                 wire("2026-11-29", {"app_id": "api"}, [x + 1 for x in MID], True),
                 wire("2026-11-29", {"app_id": None}, SMALL, True),
                 wire("2026-11-30", {"app_id": "api"}, [x + 2 for x in MID], True),
                 wire("2026-11-30", {"app_id": None}, [0] * 8, True)]]),
    # A09: 2**62 in every counter, and a row of different values above 2**53 a float cannot hold
    dict(id="A09", what="counters 2**62 (all 8) and 8 different values above 2**53",
         args=(D("2026-11-01"), D("2026-11-30")), kw={},
         query=[("start", "2026-11-01"), ("end", "2026-11-30"), ("group_by", "app_id")],
         pages=[[wire(None, {"app_id": "huge"}, 2**62, True), wire(None, {"app_id": "odd"}, BIG, True)]]),
    # A10: 2**53 + 1 in every counter, daily, None groups
    dict(id="A10", what="counters 2**53+1 (all 8), daily=True, None groups",
         args=(D("2026-11-29"), D("2026-11-30")), kw=dict(daily=True, group_by=("kind", "app_id")),
         query=[("start", "2026-11-29"), ("end", "2026-11-30"), ("group_by", "kind,app_id"), ("daily", "true")],
         pages=[[wire("2026-11-29", {"kind": "app", "app_id": "api"}, 2**53 + 1, True),
                 wire("2026-11-30", {"kind": "machine", "app_id": None}, 2**53 + 1, True)]]),
    # A11: a range ending today (UTC): complete false
    dict(id="A11", what="range ending today, complete false",
         args=(TODAY - timedelta(days=2), TODAY), kw=dict(group_by=("app_id",)),
         query=[("start", (TODAY - timedelta(days=2)).isoformat()), ("end", TODAY.isoformat()), ("group_by", "app_id")],
         pages=[[wire(None, {"app_id": "api"}, MID, False), wire(None, {"app_id": None}, SMALL, False)]]),
    # A12: a one-day range in the past with no usage: an empty list
    dict(id="A12", what="past one-day range (start == end), no rows",
         args=(D("2026-01-01"), D("2026-01-01")), kw={},
         query=[("start", "2026-01-01"), ("end", "2026-01-01"), ("group_by", "app_id")],
         pages=[[]]),
]


def pairs_of(request) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(request.target).query, keep_blank_values=True, strict_parsing=False)


def case_check(case: dict) -> None:
    cid = case["id"]
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    try:
        pages = case["pages"]
        answers = []
        for i, rows in enumerate(pages):
            token = f"tok-{cid}-{i + 1}" if i + 1 < len(pages) else None
            text = json.dumps({"items": rows, "next_page_token": token})
            answers.append(ok(text.encode()))
            for row in rows:
                for name in COUNTERS:
                    # the counter is written as a JSON integer: its decimal digits, no point, no exponent
                    assert f'"{name}": {row[name]}' in text, (cid, name)
        ep.on("GET", "/v3/usage", *answers)
        daily = bool(case["kw"].get("daily"))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            rows = cluster.usage.query(*case["args"], **case["kw"])
        reqs = usage_requests(ep)
        check(f"{cid} {case['what']}: {len(pages)} request(s), all GET /v3/usage without a body",
              len(reqs) == len(pages) and all(r.method == "GET" and r.path == "/v3/usage" and not r.body for r in reqs),
              [f"{r.method} {r.target}" for r in reqs])
        for i, r in enumerate(reqs):
            got = pairs_of(r)
            expected = list(case["query"])
            if i > 0:
                expected.append(("page_token", f"tok-{cid}-{i}"))
            daily_pairs = [p for p in got if p[0] == "daily"]
            rest = sorted(p for p in got if p[0] != "daily")
            wanted = sorted(p for p in expected if p[0] != "daily")
            daily_ok = (daily_pairs == [("daily", "true")]) if daily else (daily_pairs in ([], [("daily", "false")]))
            check(f"{cid} request {i + 1}: query holds exactly {sorted(expected)} (daily {'true' if daily else 'absent or false'})",
                  rest == wanted and daily_ok, got)
            ROWS.append("\t".join([cid, str(i + 1), r.target, "-".join(str(p) for p in daily_pairs) or "-"]))
        flat = [row for rows_ in pages for row in rows_]
        check(f"{cid} a list of {len(flat)} UsageRow, in the answer's order",
              type(rows) is list and len(rows) == len(flat) and all(type(r) is nca.UsageRow for r in rows),
              (type(rows).__name__, len(rows)))
        check(f"{cid} UsageRow has exactly the 11 fields",
              tuple(f.name for f in dataclasses.fields(nca.UsageRow)) == FIELDS, [f.name for f in dataclasses.fields(nca.UsageRow)])
        bad: list[str] = []
        types_seen: dict[str, str] = {}
        for n, (row, w) in enumerate(zip(rows, flat)):
            if daily:
                if type(row.day) is not date or row.day != date.fromisoformat(w["day"]):
                    bad.append(f"row {n} day {row.day!r} want {w['day']}")
            elif row.day is not None:
                bad.append(f"row {n} day {row.day!r} want None")
            if row.group != w["group"] or list(row.group) != list(w["group"]):
                bad.append(f"row {n} group {row.group!r} want {w['group']!r}")
            if not all(v is None or type(v) is str for v in row.group.values()):
                bad.append(f"row {n} group value types")
            for name in COUNTERS:
                got = getattr(row, name)
                if type(got) is not int or got != w[name]:
                    bad.append(f"row {n} {name} {got!r} ({type(got).__name__}) want {w[name]}")
                types_seen[name] = type(got).__name__
            if row.complete is not w["complete"]:
                bad.append(f"row {n} complete {row.complete!r} want {w['complete']}")
        check(f"{cid} every field of every row equals the answer's, with its type (day date only when daily, 8 counters int, complete bool)",
              not bad, bad[:3] or f"{len(flat)} row(s); counters {sorted(set(types_seen.values()))}")
    finally:
        ep.stop()


def part_a() -> None:
    say(f"== A: 12 scripted answers (today UTC {TODAY}; load {load()})")
    for case in CASES:
        case_check(case)


def part_b() -> None:
    say("== B: 8 invalid arguments, 0 requests")
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    d1, d2 = date(2026, 11, 1), date(2026, 11, 30)
    invalid = [
        ("B1 start after end", dict(start=d2, end=d1)),
        ("B2 start a str", dict(start="2026-11-01", end=d2)),
        ("B3 end an int", dict(start=d1, end=20261130)),
        ("B4 end None", dict(start=d1, end=None)),
        ("B5 group_by empty", dict(start=d1, end=d2, group_by=())),
        ("B6 group_by repeated", dict(start=d1, end=d2, group_by=("app_id", "kind", "app_id"))),
        ("B7 group_by unknown key", dict(start=d1, end=d2, group_by=("nonsense",))),
        ("B8 group_by machine_label: (empty key)", dict(start=d1, end=d2, group_by=("kind", "machine_label:"))),
    ]
    extra = [
        ("X1 group_by a plain string", dict(start=d1, end=d2, group_by="app_id"), True),
        ("X2 group_by cron (a 1.2 removed name)", dict(start=d1, end=d2, group_by=("cron",)), True),
        ("X3 start a datetime", dict(start=datetime(2026, 11, 1, tzinfo=timezone.utc), end=d2), False),
    ]
    try:
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            for name, kw in invalid:
                try:
                    cluster.usage.query(**kw)
                    raised = None
                except Exception as exc:  # noqa: BLE001
                    raised = exc
                check(f"{name}: ValidationError, 0 requests so far",
                      isinstance(raised, ValidationError) and len(ep.log) == 0,
                      f"{type(raised).__name__} path={getattr(raised, 'path', None)!r} requests={len(ep.log)}")
            check("B the endpoint saw 0 requests in all 8 cases (not even the handshake)", len(ep.log) == 0, len(ep.log))
            for name, kw, judged in extra:
                try:
                    cluster.usage.query(**kw)
                    raised = None
                except Exception as exc:  # noqa: BLE001
                    raised = exc
                text = f"{type(raised).__name__} path={getattr(raised, 'path', None)!r} requests={len(ep.log)}"
                if judged:
                    check(f"extra {name}: ValidationError, 0 requests", isinstance(raised, ValidationError) and len(ep.log) == 0, text)
                else:
                    say(f"info extra {name}: {text} (observed, not judged)")
                ep.clear()
    finally:
        ep.stop()


def part_c() -> None:
    say("== C: every group_by key reaches the wire as given")
    keys = ["kind", "app_id", "job_id", "volume", "machine_id", "instance_type", "label:team", "machine_label:zone",
            "label:a.b_c-d", "machine_label:rack-1"]
    calls = [((k,), k) for k in keys] + [(tuple(keys[:8]), ",".join(keys[:8]))]
    ep = Endpoint(names=["cluster.example.com"])
    ep.start()
    try:
        ep.on("GET", "/v3/usage", ok(json.dumps({"items": [], "next_page_token": None}).encode()))
        with nca.Cluster(ep.url, api_key=ep.api_key) as cluster:
            for group_by, wanted in calls:
                before = len(usage_requests(ep))
                rows = cluster.usage.query(date(2026, 11, 1), date(2026, 11, 30), group_by=group_by)
                reqs = usage_requests(ep)[before:]
                got = [v for k, v in pairs_of(reqs[0]) if k == "group_by"] if reqs else None
                check(f"C group_by={list(group_by) if len(group_by) < 3 else '8 keys'} reaches the wire as {wanted!r}",
                      len(reqs) == 1 and got == [wanted] and rows == [], (got, reqs[0].target if reqs else None))
                ROWS.append("\t".join(["C", "1", reqs[0].target if reqs else "-", "-"]))
    finally:
        ep.stop()


def main() -> int:
    say(f"python {sys.version.split()[0]}  sdk {Path(nca.__file__).resolve().parent}  load {load()}")
    part_a()
    part_b()
    part_c()
    failed = [c for c in CHECKS if not c[1]]
    if OUT:
        (OUT / "requests.tsv").write_text("case\tpage\ttarget\tdaily pair\n" + "\n".join(ROWS) + "\n")
        (OUT / "checks.tsv").write_text("\n".join(f"{'ok' if ok_ else 'FAIL'}\t{n}\t{d}" for n, ok_, d in CHECKS) + "\n")
    say(f"{'PASS' if not failed else 'FAIL'}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks hold" +
        ("" if not failed else f"; {len(failed)} failed: " + "; ".join(c[0].split(':')[0] for c in failed)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
