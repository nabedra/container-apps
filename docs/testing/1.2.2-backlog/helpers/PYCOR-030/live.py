#!/usr/bin/env python3
"""PYCOR-030, live part: usage.costs of a real cluster against an independent computation. Expectations: EXPECTATIONS.txt.

Needs NCA_ENDPOINT (a controller), NCA_API_KEY and NCA_FIXTURE_IMAGE in the environment (set by run.sh; never printed).
Usage: python3 live.py OUT_DIR
Prints the comparison table; writes OUT_DIR/live-*.json (rows as strings; no key). Exit 0 only when every expectation holds.
"""
import json
import os
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared"))
from endpoint import use_sdk  # noqa: E402

nca = use_sdk()
from nabedra_container_apps import App, Cluster, Price, PriceSheet, Volume  # noqa: E402
from nabedra_container_apps import errors as E  # noqa: E402

OUT = Path(sys.argv[1])
OUT.mkdir(parents=True, exist_ok=True)
c = Cluster(os.environ["NCA_ENDPOINT"], api_key=os.environ["NCA_API_KEY"])
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
AGAIN = len(sys.argv) > 2 and sys.argv[2] == "--again"  # the second pass over the apps of a first pass (same tag, same data)
TAG = sys.argv[3] if AGAIN else os.urandom(3).hex()
A, B = f"c30{TAG}-a", f"c30{TAG}-b"
LABELS = {"pycor030": TAG}
TODAY = datetime.now(timezone.utc).date()
HOUR_MS = 3_600_000
DIGITS = {"USD": 2, "EUR": 2, "JPY": 0}
GROUPS = [("app_id",), ("app_id", "machine_id"), ("kind", "app_id", "machine_id")]
FINEST = ("kind", "app_id", "machine_id", "machine_label:tier")
FAILED: list[str] = []
LOG: dict = {"tag": TAG, "today": TODAY.isoformat(), "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}


def say(text=""):
    print(text, flush=True)


def check(name, cond, detail=""):
    say(("ok    " if cond else "FAIL  ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAILED.append(name)
    return cond


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


# ---- the sheets (fixed before the run, see EXPECTATIONS.txt) ----
def sheet(currency, basis, *rules):
    return PriceSheet(currency=currency, basis=basis, rules=[Price(**r) for r in rules])


S1 = sheet("USD", "reserved+burst", dict(cpu_core_hour="1234.567891", memory_gib_hour="2345.678912345", disk_gib_month="345678.912345678"))
S2 = sheet("USD", "used", dict(cpu_core_hour="987.654321", memory_gib_hour="1357.246801357", disk_gib_month="24680.135792468"))
S3 = sheet("USD", "reserved+burst",
           dict(match={"tier": "gold"}, cpu_core_hour="4321.987654", memory_gib_hour="1111.222233", disk_gib_month="765432.123456"),
           dict(cpu_core_hour="100.000001", memory_gib_hour="200.000002", disk_gib_month="300.000003"))
S4 = sheet("JPY", "reserved", dict(cpu_core_hour="150000.123456", memory_gib_hour="90000.654321", disk_gib_month="50000.111111"))


# ---- the independent computation: exact fractions, rounded once ----
def quantities(row, basis):
    if basis == "reserved":
        return row.cpu_reserved_core_ms, row.memory_reserved_mib_ms
    if basis == "used":
        return row.cpu_used_core_ms, row.memory_used_mib_ms
    return row.cpu_reserved_core_ms + row.cpu_burst_core_ms, row.memory_reserved_mib_ms + row.memory_burst_mib_ms


def rule_for(sh, machine_labels):
    for rule in sh.rules:
        if all(machine_labels.get(k) == v for k, v in rule.match.items()):
            return rule
    raise AssertionError("no rule")


def exact_of(row, sh):
    tier = row.group.get("machine_label:tier")
    rule = rule_for(sh, {} if tier is None else {"tier": tier})
    cpu_ms, mem_ms = quantities(row, sh.basis)
    return (Fraction(Decimal(rule.cpu_core_hour)) * Fraction(cpu_ms, HOUR_MS),
            Fraction(Decimal(rule.memory_gib_hour)) * Fraction(mem_ms, 1024 * HOUR_MS),
            Fraction(Decimal(rule.disk_gib_month)) * Fraction(row.disk_mib_ms, 1024 * 730 * HOUR_MS))


def rnd(x: Fraction, digits: int, mode: str) -> Decimal:
    n = x * 10 ** digits
    whole = n.numerator // n.denominator
    rest = n - whole
    if rest > Fraction(1, 2) or (rest == Fraction(1, 2) and (mode == "up" or whole % 2 == 1)):
        whole += 1
    return Decimal(f"{whole}e-{digits}")


def expected_rows(finest, sh, keys):
    """{group tuple: (exact cpu, memory, disk)} summed over the finest rows."""
    out: dict = {}
    for row in finest:
        key = tuple((k, row.group.get(k)) for k in keys)
        parts = exact_of(row, sh)
        old = out.get(key, (Fraction(0),) * 3)
        out[key] = tuple(a + b for a, b in zip(old, parts))
    return out


def snapshot():
    snap = {g: c.usage.query(TODAY, TODAY, group_by=g, labels=LABELS) for g in GROUPS}
    snap["finest"] = c.usage.query(TODAY, TODAY, group_by=FINEST, labels=LABELS)
    return snap


def dump(rows):
    return [{"group": r.group, "day": None if r.day is None else r.day.isoformat(), "currency": r.currency,
             "cpu": str(r.cpu), "memory": str(r.memory), "disk": str(r.disk), "total": str(r.total), "complete": r.complete} for r in rows]


def compare(label, sh, keys, got, finest, record):
    """Every CostRow field against the computation of `sh`. Returns (all equal, details)."""
    digits = DIGITS[sh.currency]
    exp = expected_rows(finest, sh, keys)
    seen = set()
    bad, notes = [], {"rows": len(got), "even_up_differ": 0, "total_reading": set(), "identity_holds": 0, "scale_ok": 0, "max_round": Fraction(0),
                      "off_cent": 0}
    for row in got:
        key = tuple((k, row.group.get(k)) for k in keys)
        seen.add(key)
        if row.group != {k: v for k, v in key}:
            bad.append((key, "group", row.group))
        if key not in exp:
            bad.append((key, "row not in the computation", None))
            continue
        cpu_e, mem_e, disk_e = exp[key]
        cands = {}
        for mode in ("even", "up"):
            parts = [rnd(x, digits, mode) for x in (cpu_e, mem_e, disk_e)]
            cands[mode] = {"cpu": parts[0], "memory": parts[1], "disk": parts[2],
                           "total_a": rnd(cpu_e + mem_e + disk_e, digits, mode), "total_b": parts[0] + parts[1] + parts[2]}
        if cands["even"] != cands["up"]:
            notes["even_up_differ"] += 1
        for field in ("cpu", "memory", "disk"):
            if getattr(row, field) not in (cands["even"][field], cands["up"][field]):
                bad.append((key, field, str(getattr(row, field)), str(cands["even"][field]), str(cands["up"][field])))
        readings = {name for name in ("total_a", "total_b") for mode in cands if row.total == cands[mode][name]}
        if not readings:
            bad.append((key, "total", str(row.total), {m: (str(v["total_a"]), str(v["total_b"])) for m, v in cands.items()}))
        notes["total_reading"] |= readings if cands["even"]["total_a"] != cands["even"]["total_b"] or cands["up"]["total_a"] != cands["up"]["total_b"] else {"(a and b equal)"}
        if row.currency != sh.currency:
            bad.append((key, "currency", row.currency))
        if row.complete is not False:
            bad.append((key, "complete", row.complete))
        if row.day is not None:
            bad.append((key, "day", row.day))
        notes["identity_holds"] += row.total == row.cpu + row.memory + row.disk
        notes["scale_ok"] += all(-getattr(row, f).as_tuple().exponent == digits for f in ("cpu", "memory", "disk", "total"))
        for x, f in zip((cpu_e, mem_e, disk_e), ("cpu", "memory", "disk")):
            diff = abs(x - Fraction(getattr(row, f)))
            notes["max_round"] = max(notes["max_round"], diff)
            notes["off_cent"] += x != Fraction(getattr(row, f))
    missing = set(exp) - seen
    for key in missing:
        bad.append((key, "row missing from the answer", None))
    ok = not bad
    record[label] = {"rows": dump(got), "bad": [str(b) for b in bad], "notes": {k: (sorted(v) if isinstance(v, set) else float(v) if isinstance(v, Fraction) else v) for k, v in notes.items()}}
    check(f"{label}: {len(got)} rows, every field equals the computation ({len(exp)} groups)", ok, bad[:3])
    say(f"      even/up differ in {notes['even_up_differ']} rows; total reading(s) {sorted(notes['total_reading'])}; total == cpu+memory+disk in "
        f"{notes['identity_holds']}/{len(got)}; scale = {digits} digits in {notes['scale_ok']}/{len(got)}; fields not on the minor unit: "
        f"{notes['off_cent']}; largest rounding {float(notes['max_round']):.6f}")
    return ok


def phase(name, calls, results):
    """A valid bracket: usage.query before and after the costs calls must be equal (and then every comparison uses it)."""
    for attempt in range(1, 31):
        before = snapshot()
        answers = {}
        for label, kw in calls:
            for g in GROUPS:
                answers[(label, g)] = c.usage.costs(TODAY, TODAY, group_by=g, labels=LABELS, **kw)
        after = snapshot()
        have = {k: max((r.pod_ms for r in before["finest"] if r.group["app_id"] == k and r.group["kind"] == "app"), default=0) for k in (A, B)}
        if before == after and all(v >= 180000 for v in have.values()):
            say(f"== {name}: valid bracket at attempt {attempt}; load {load()}")
            return before, answers
        say(f"   {name}: bracket {attempt} not valid (pod_ms of A and B {have}, queries equal {before == after}); waiting 20 s")
        time.sleep(20)
    check(f"{name}: a valid bracket within 30 attempts", False)
    return None, None


# ---------------------------------------------------------------------------------------------------------------------
say(f"live PYCOR-030 tag {TAG}, day {TODAY}, load {load()}, SDK {nca.__file__}")
say(f"S1 {S1.to_dict()}")

if AGAIN:
    say('second pass: same apps, same data; deploying S1 first')
    c.deploy(S1).wait_ready(timeout='2m')
else:
    # L0: no sheet, no prices=
    try:
        c.usage.costs(TODAY, TODAY)
        raised = None
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("L0 costs() without a deployed sheet and without prices= raises NotFoundError", raised == "NotFoundError", raised)
    try:
        c.prices.get()
        raised = None
    except Exception as exc:  # noqa: BLE001
        raised = type(exc).__name__
    check("L0 prices.get() raises NotFoundError (no sheet)", raised == "NotFoundError", raised)

    # machine labels, then the apps with S1
    machines = {m.address.split(":")[0].split(".")[-1]: m for m in c.machines.list()}
    say("machines by last octet: " + ", ".join(f"{k}={m.role}" for k, m in sorted(machines.items())))
    c.machines.label(machines["13"].id, {"tier": "gold"})
    c.machines.label(machines["14"].id, {"tier": "std"})
    busy = ["sh", "-c", "while :; do :; done"]
    app_a = App(A, image=IMAGE, port=None, command=busy, labels=LABELS, requires={"tier": "gold"}, reserved_cpu=0.1, max_cpu=0.3,
                reserved_memory="256Mi", volumes={"/v": Volume("v", type="local", size="64Mi", retain=False)})
    app_b = App(B, image=IMAGE, port=None, command=busy, labels=LABELS, requires={"tier": "std"}, reserved_cpu=0.05, max_cpu=0.1,
                reserved_memory="128Mi")
    deployment = c.deploy(app_a, app_b, S1)
    status = deployment.wait_ready(timeout="8m")
    check("setup: apps A and B and sheet S1 deployed and ready", status.state == "ready", status.state)
    ready_at = time.monotonic()
    placed = {A: [(p.machine_id, p.state) for p in c.apps.pods(A)], B: [(p.machine_id, p.state) for p in c.apps.pods(B)]}
    LOG["placement"] = {k: [list(x) for x in v] for k, v in placed.items()}
    check("setup: A runs on the gold machine (m3), B on the std machine (m4)",
          [m for m, _ in placed[A]] == [machines["13"].id] and [m for m, _ in placed[B]] == [machines["14"].id], placed)
    check("setup: prices.get() is S1", c.prices.get().to_dict() == S1.to_dict())
    time.sleep(max(0.0, 185.0 - (time.monotonic() - ready_at)))
    say(f"measured for {time.monotonic() - ready_at:.0f} s since ready; removing A and B; load {load()}")
    c.apps.remove(A)
    c.apps.remove(B)

# S1 and the prices= call with S4
snap, ans = phase("S1 deployed", [("S1 deployed", {}), ("S4 prices=", {"prices": S4})], None)
record: dict = {}
if snap:
    finest = snap["finest"]
    LOG["finest_usage"] = [{"group": r.group, "pod_ms": r.pod_ms, "cpu_reserved_core_ms": r.cpu_reserved_core_ms, "cpu_used_core_ms": r.cpu_used_core_ms,
                            "cpu_burst_core_ms": r.cpu_burst_core_ms, "memory_reserved_mib_ms": r.memory_reserved_mib_ms,
                            "memory_used_mib_ms": r.memory_used_mib_ms, "memory_burst_mib_ms": r.memory_burst_mib_ms,
                            "disk_mib_ms": r.disk_mib_ms, "complete": r.complete} for r in finest]
    for r in finest:
        say(f"   usage {r.group} pod_ms={r.pod_ms} cpu res/used/burst={r.cpu_reserved_core_ms}/{r.cpu_used_core_ms}/{r.cpu_burst_core_ms} "
            f"mem res/used/burst={r.memory_reserved_mib_ms}/{r.memory_used_mib_ms}/{r.memory_burst_mib_ms} disk={r.disk_mib_ms} complete={r.complete}")
    pods = {k: max((r.pod_ms for r in finest if r.group["app_id"] == k and r.group["kind"] == "app"), default=0) for k in (A, B)}
    check("usage: pod_ms of A and of B at least 180000", all(v >= 180000 for v in pods.values()), pods)
    check("usage: every row is of A or B and carries the machine label tier (gold for A, std for B)",
          all(r.group["app_id"] in (A, B) for r in finest)
          and all(r.group["machine_label:tier"] == ("gold" if r.group["app_id"] == A else "std") for r in finest),
          [r.group for r in finest])
    check("usage: complete is False on every row (the range includes today)", all(not r.complete for r in finest))
    for g in GROUPS:  # the three queries agree with the finest one
        sums = {}
        for r in finest:
            key = tuple(r.group.get(k) for k in g)
            sums[key] = sums.get(key, 0) + r.cpu_reserved_core_ms + 3 * r.memory_reserved_mib_ms + 7 * r.disk_mib_ms + 11 * r.cpu_burst_core_ms
        sums2 = {tuple(r.group.get(k) for k in g): r.cpu_reserved_core_ms + 3 * r.memory_reserved_mib_ms + 7 * r.disk_mib_ms
                 + 11 * r.cpu_burst_core_ms for r in snap[g]}
        check(f"usage: query group_by {g} agrees with the finest query", sums == sums2, (sums, sums2))
    for g in GROUPS:
        compare(f"S1 deployed, group_by {g}", S1, g, ans[("S1 deployed", g)], finest, record)
        compare(f"S4 prices= (JPY), group_by {g}", S4, g, ans[("S4 prices=", g)], finest, record)
    check("S4 prices= left the deployed sheet alone (prices.get is S1)", c.prices.get().to_dict() == S1.to_dict())
    s1_rows = {tuple(sorted(r.group.items())): r for r in ans[("S1 deployed", GROUPS[0])]}
    far = {(dict(k)["app_id"], f): float(getattr(r, f)) for k, r in s1_rows.items() for f in ("cpu", "memory")}
    check("S1: every cpu and memory amount of A and B is at least 0.50", all(v >= 0.50 for v in far.values()), far)
    first = [r for r in ans[("S1 deployed", GROUPS[0])]]
    LOG["S1_costs_app_id"] = dump(first)
    check("S1: rounding is visible in at least one field (exact amount not on a cent)", record[f"S1 deployed, group_by {GROUPS[0]}"]["notes"]["off_cent"] > 0)

    # S2
    c.deploy(S2).wait_ready(timeout="2m")
    snap2, ans2 = phase("S2 deployed", [("S2 deployed", {})], None)
    if snap2:
        check("S2: the usage rows are the ones of S1's bracket (nothing metered since)", snap2 == snap)
        for g in GROUPS:
            compare(f"S2 deployed, group_by {g}", S2, g, ans2[("S2 deployed", g)], snap2["finest"], record)
        s2_first = ans2[("S2 deployed", GROUPS[0])]
        check("S2: the costs differ from the S1 costs", dump(s2_first) != dump(first))
        check("S2: prices.get() is S2", c.prices.get().to_dict() == S2.to_dict())
    # S3 with a match rule
    c.deploy(S3).wait_ready(timeout="2m")
    snap3, ans3 = phase("S3 deployed", [("S3 deployed", {}), ("S1 prices=", {"prices": S1})], None)
    if snap3:
        for g in GROUPS:
            compare(f"S3 deployed (match rule), group_by {g}", S3, g, ans3[("S3 deployed", g)], snap3["finest"], record)
            compare(f"S1 prices= while S3 is deployed, group_by {g}", S1, g, ans3[("S1 prices=", g)], snap3["finest"], record)
        check("S3: prices.get() is S3", c.prices.get().to_dict() == S3.to_dict())
    LOG["comparisons"] = record

LOG["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
LOG["failed"] = FAILED
(OUT / "live-result.json").write_text(json.dumps(LOG, indent=1, default=str))
say(f"{len(FAILED)} failed; load {load()}")
for name in FAILED:
    say("  failed: " + name)
sys.exit(1 if FAILED else 0)
