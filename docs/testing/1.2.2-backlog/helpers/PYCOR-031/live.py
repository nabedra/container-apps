#!/usr/bin/env python3
"""PYCOR-031, live part: usage.costs(prices=) persists nothing, against a real cluster. Expectations: EXPECTATIONS.txt.

Needs NCA_ENDPOINT (controller m2), NCA_API_KEY, NCA_FIXTURE_IMAGE, LIVE_PREFIX and LIVE_SUBNET_PREFIX in the environment (set by run.sh;
the key is never printed). Usage:
    python3 live.py OUT_DIR                  the whole run: setup, usage, wait until the window is settled, P1 to P4
    python3 live.py OUT_DIR --control TAG    the negative control: remove the sheet, then P1 again (run with the SDK mutant);
                                             TAG is the tag of the whole run (OUT of the real run holds it in live-result.json)
Exit 0 only when every expectation holds. The raw rows of the usage are read from controller m2's state.db with sqlite3 -readonly.
"""
import json
import os
import subprocess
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
CONTROL = len(sys.argv) > 2 and sys.argv[2] == "--control"
PREFIX = os.environ["LIVE_PREFIX"]
SUBNET = os.environ["LIVE_SUBNET_PREFIX"]
KEY = os.environ["NCA_API_KEY"]
IMAGE = os.environ["NCA_FIXTURE_IMAGE"]
CL = {name: Cluster(f"https://{SUBNET}.{octet}:7400", api_key=KEY) for name, octet in (("m1", 11), ("m2", 12), ("m4", 14))}
c = CL["m2"]  # NCA_ENDPOINT
TAG = sys.argv[3] if CONTROL else os.urandom(3).hex()
A, B = f"c31{TAG}-a", f"c31{TAG}-b"
TODAY = datetime.now(timezone.utc).date()
DAY = TODAY.isoformat()
HOUR_MS = 3_600_000
MEASURE_S = 120
MIN_POD_MS = 100_000
MAX_WAIT_S = 30 * 60
DIGITS = 2
ML_KEYS = ("capacity_type", "tier", "zone")
G_A = ("kind", "machine_id")
G_B = ("kind",)
G_C = ("machine_label:capacity_type",)
G_D = ("kind", "app_id", "machine_id")
FINEST_Q = ("kind", "app_id", "machine_id") + tuple(f"machine_label:{k}" for k in ML_KEYS)
FAILED: list[str] = []
LOG: dict = {"tag": TAG, "today": DAY, "control": CONTROL, "started": datetime.now(timezone.utc).isoformat(timespec="seconds")}
COUNT = {"prices_calls": 0, "ok": 0}


def say(text=""):
    print(text, flush=True)


def check(name, cond, detail=""):
    if cond:
        COUNT["ok"] += 1
    say(("ok    " if cond else "FAIL  ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAILED.append(name)
    return bool(cond)


def load():
    return " ".join(open("/proc/loadavg").read().split()[:3])


def now():
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def sheet(basis, *rules):
    return PriceSheet(currency="USD", basis=basis, rules=[Price(**r) for r in rules])


def rate(cpu, memory, disk, **match):
    return dict(match=match, cpu_core_hour=cpu, memory_gib_hour=memory, disk_gib_month=disk)


S1 = sheet("reserved+burst", rate("11111.111111", "22222.222222", "3333333.333333", capacity_type="spot"),
           rate("12345.678901", "23456.789012", "7654321.123456"))
S2 = sheet("used", rate("321.987654", "654.321098", "98765.432101", tier="gold"), rate("111.222333", "222.333444", "33333.444555"))
RX = rate("999999.999999", "888888.888888", "777777.777777", capacity_type="spot", zone="z9")
RSPOT = rate("4000.111111", "8000.222222", "120000.333333", capacity_type="spot")
RGOLD = rate("700.444444", "1400.555555", "21000.666666", tier="gold")
RDEF = rate("50.777777", "100.888888", "3000.999999")
SA = sheet("reserved", RX, RSPOT, RGOLD, RDEF)
SB = sheet("reserved", RX, RGOLD, RSPOT, RDEF)


# ---- raw usage and the state of the cluster -----------------------------------------------------------------------------------------
def sql(machine, db, query):
    done = subprocess.run(["docker", "exec", f"{PREFIX}-{machine}", "sqlite3", "-readonly", "-json", f"/var/lib/nca/{db}", query],
                          capture_output=True, text=True, timeout=60)
    if done.returncode:
        raise RuntimeError(f"sqlite3 on {machine}: {done.stderr.strip()}")
    return json.loads(done.stdout) if done.stdout.strip() else []


RAW_COLUMNS = ("day,kind,resource_id,machine_id,labels,machine_labels,pod_ms,cpu_reserved_core_ms,cpu_used_core_ms,cpu_burst_core_ms,"
               "memory_reserved_mib_ms,memory_used_mib_ms,memory_burst_mib_ms,disk_mib_ms")


def raw_usage(machine="m2"):
    return sql(machine, "state.db", f"select {RAW_COLUMNS} from usage_days where day='{DAY}' "
                                    "order by kind,resource_id,machine_id,labels,machine_labels")


def pod_ms_of(rows, app):
    return sum(r["pod_ms"] for r in rows if r["kind"] == "app" and r["resource_id"] == app)


def qrows(rows):
    return [(tuple(sorted(r.group.items())), r.pod_ms, r.cpu_reserved_core_ms, r.cpu_used_core_ms, r.cpu_burst_core_ms,
             r.memory_reserved_mib_ms, r.memory_used_mib_ms, r.memory_burst_mib_ms, r.disk_mib_ms, r.complete) for r in rows]


def reads():
    """The usage as the controller m2 holds it: raw rows and the usage.query rows at the finest grouping."""
    return {"raw": raw_usage(), "query": qrows(c.usage.query(TODAY, TODAY, group_by=FINEST_Q))}


def tables(machine):
    return {"deployment": sql(machine, "state.db", "select seq,kind,resource_id,revision from deployment order by seq"),
            "revision_v2": sql(machine, "state.db", "select kind,resource_id,revision from revision_v2 order by kind,resource_id,revision"),
            "decl": sql(machine, "state.db", "select kind,id,revision,declared from decl order by kind,id"),
            "cluster_revision": sql(machine, "state.db", "select value from state_meta where key='cluster_revision'")}


def state():
    """status().revision and prices.get() through each controller, the histories of the two apps, the tables of two controllers."""
    snap: dict = {}
    for name, cl in CL.items():
        snap[f"revision {name}"] = cl.status().revision
        try:
            got = cl.prices.get()
            snap[f"prices {name}"] = {"sheet": got.to_dict(), "version": got.version}
        except E.NotFoundError:
            snap[f"prices {name}"] = "NotFoundError"
    for app in (A, B):
        try:
            snap[f"history {app}"] = [(r.id, r.kind, r.resource_id) for r in c.apps.history(app)]
        except Exception as exc:  # noqa: BLE001
            snap[f"history {app}"] = type(exc).__name__
    for name in ("m2", "m4"):
        snap[f"tables {name}"] = tables(name)
    return snap


def state_when(predicate, seconds=20):
    """The state, read again every second for up to `seconds` until predicate(state) holds (a follower may lag the leader)."""
    end = time.monotonic() + seconds
    while True:
        snap = state()
        if predicate(snap) or time.monotonic() >= end:
            return snap
        time.sleep(1)


def revisions(snap):
    return {k: v for k, v in snap.items() if k.startswith("revision ")}


def prices_of(snap):
    return {k: v for k, v in snap.items() if k.startswith("prices ")}


def same_state(a, b, what):
    ok = check(f"{what}: status().revision, prices.get() on m1 m2 m4, app histories and the tables of m2 and m4 are unchanged", a == b)
    if not ok:
        for key in a:
            if a[key] != b.get(key):
                say(f"      differs: {key}: before {str(a[key])[:300]} after {str(b.get(key))[:300]}")
    return ok


# ---- the independent computation ---------------------------------------------------------------------------------------------------
def finest_query(rows):
    out = []
    for (group, pod_ms, cr, cu, cb, mr, mu, mb, disk, _complete) in rows:
        g = dict(group)
        out.append({"kind": g["kind"], "app_id": g.get("app_id"), "machine_id": g["machine_id"], "pod_ms": pod_ms,
                    "ml": {k: g[f"machine_label:{k}"] for k in ML_KEYS if g.get(f"machine_label:{k}") is not None},
                    "cpu_res": cr, "cpu_used": cu, "cpu_burst": cb, "mem_res": mr, "mem_used": mu, "mem_burst": mb, "disk": disk})
    return out


def finest_raw(rows):
    """My own idle rule: a machine row is capacity minus the reserved quantities of the app and cron rows of the same machine and the
    same stored machine_labels, never below zero. Other kinds are taken as stored."""
    reserved: dict = {}
    for r in rows:
        if r["kind"] in ("app", "cron"):
            acc = reserved.setdefault((r["machine_id"], r["machine_labels"]), [0, 0])
            acc[0] += r["cpu_reserved_core_ms"]
            acc[1] += r["memory_reserved_mib_ms"]
    out = []
    for r in rows:
        row = {"kind": r["kind"], "app_id": None, "machine_id": r["machine_id"], "ml": json.loads(r["machine_labels"]), "pod_ms": r["pod_ms"],
               "cpu_res": r["cpu_reserved_core_ms"], "cpu_used": r["cpu_used_core_ms"], "cpu_burst": r["cpu_burst_core_ms"],
               "mem_res": r["memory_reserved_mib_ms"], "mem_used": r["memory_used_mib_ms"], "mem_burst": r["memory_burst_mib_ms"],
               "disk": r["disk_mib_ms"]}
        if r["kind"] == "machine":
            taken = reserved.get((r["machine_id"], r["machine_labels"]), [0, 0])
            row["cpu_res"] = max(0, r["cpu_reserved_core_ms"] - taken[0])
            row["mem_res"] = max(0, r["memory_reserved_mib_ms"] - taken[1])
        out.append(row)
    return out


NUMBERS = ("pod_ms", "cpu_res", "cpu_used", "cpu_burst", "mem_res", "mem_used", "mem_burst", "disk")


def usage_agrees(label, before):
    """usage.query rows (idle rows as the daemon returns them) against the raw rows with my idle rule, per (kind, machine, machine labels)."""
    def fold(finest):
        out: dict = {}
        for row in finest:
            key = (row["kind"], row["machine_id"], tuple((k, row["ml"].get(k)) for k in ML_KEYS))
            acc = out.setdefault(key, [0] * len(NUMBERS))
            for i, name in enumerate(NUMBERS):
                acc[i] += row[name]
        return out

    raw, query = fold(finest_raw(before["raw"])), fold(finest_query(before["query"]))
    diff = [(k, raw.get(k), query.get(k)) for k in sorted(set(raw) | set(query), key=str) if raw.get(k) != query.get(k)]
    check(f"{label}: usage.query rows equal the raw rows with my idle rule in all 8 quantities ({len(raw)} groups of kind, machine, machine labels)",
          not diff, diff[:3])


def gkey(row, key):
    if key.startswith("machine_label:"):
        return row["ml"].get(key.split(":", 1)[1])
    return row[key]


def exact_of(row, sh):
    rule = next(r for r in sh.rules if all(row["ml"].get(k) == v for k, v in r.match.items()))
    if row["kind"] == "machine" or sh.basis == "reserved":  # idle rows: capacity minus reservations under every basis
        cpu_ms, mem_ms = row["cpu_res"], row["mem_res"]
    elif sh.basis == "used":
        cpu_ms, mem_ms = row["cpu_used"], row["mem_used"]
    else:
        cpu_ms, mem_ms = row["cpu_res"] + row["cpu_burst"], row["mem_res"] + row["mem_burst"]
    return (Fraction(Decimal(rule.cpu_core_hour)) * Fraction(cpu_ms, HOUR_MS),
            Fraction(Decimal(rule.memory_gib_hour)) * Fraction(mem_ms, 1024 * HOUR_MS),
            Fraction(Decimal(rule.disk_gib_month)) * Fraction(row["disk"], 1024 * 730 * HOUR_MS))


def rnd(x: Fraction, mode: str) -> Decimal:
    n = x * 10 ** DIGITS
    whole = n.numerator // n.denominator
    rest = n - whole
    if rest > Fraction(1, 2) or (rest == Fraction(1, 2) and (mode == "up" or whole % 2 == 1)):
        whole += 1
    return Decimal(f"{whole}e-{DIGITS}")


def expected_groups(finest, sh, keys):
    out: dict = {}
    for row in finest:
        key = tuple((k, gkey(row, k)) for k in keys)
        old = out.get(key, (Fraction(0),) * 3)
        out[key] = tuple(a + b for a, b in zip(old, exact_of(row, sh)))
    return out


def dump(rows):
    return [{"group": r.group, "day": None if r.day is None else r.day.isoformat(), "currency": r.currency, "cpu": str(r.cpu),
             "memory": str(r.memory), "disk": str(r.disk), "total": str(r.total), "complete": r.complete} for r in rows]


def compare(label, sh, keys, got, finest, source):
    """Every CostRow field against the computation of `sh` over `finest`. True when all equal."""
    exp = expected_groups(finest, sh, keys)
    bad, notes = [], {"even_up_differ": 0, "total_reading": set(), "identity": 0, "scale": 0}
    seen = set()
    for row in got:
        key = tuple((k, row.group.get(k)) for k in keys)
        seen.add(key)
        if row.group != dict(key):
            bad.append((key, "group", row.group))
        if key not in exp:
            bad.append((key, "row not in the computation"))
            continue
        cpu_e, mem_e, disk_e = exp[key]
        cands = {}
        for mode in ("even", "up"):
            parts = [rnd(x, mode) for x in (cpu_e, mem_e, disk_e)]
            cands[mode] = {"cpu": parts[0], "memory": parts[1], "disk": parts[2], "total_a": rnd(cpu_e + mem_e + disk_e, mode),
                           "total_b": parts[0] + parts[1] + parts[2]}
        notes["even_up_differ"] += cands["even"] != cands["up"]
        for field in ("cpu", "memory", "disk"):
            if getattr(row, field) not in (cands["even"][field], cands["up"][field]):
                bad.append((key, field, str(getattr(row, field)), str(cands["even"][field]), str(cands["up"][field])))
        readings = {n for n in ("total_a", "total_b") for m in cands if row.total == cands[m][n]}
        if not readings:
            bad.append((key, "total", str(row.total), {m: (str(v["total_a"]), str(v["total_b"])) for m, v in cands.items()}))
        if all(cands[m]["total_a"] == cands[m]["total_b"] for m in cands):
            notes["total_reading"].add("a=b")
        else:
            notes["total_reading"] |= readings
        if row.currency != "USD":
            bad.append((key, "currency", row.currency))
        if row.complete is not False:
            bad.append((key, "complete", row.complete))
        if row.day is not None:
            bad.append((key, "day", row.day))
        notes["identity"] += row.total == row.cpu + row.memory + row.disk
        notes["scale"] += all(-getattr(row, f).as_tuple().exponent == DIGITS for f in ("cpu", "memory", "disk", "total"))
    for key in set(exp) - seen:
        bad.append((key, "row missing from the answer"))
    check(f"{label} [{source}]: {len(got)} rows, every field equals the computation ({len(exp)} groups)", not bad, bad[:3])
    say(f"      even/up differ in {notes['even_up_differ']} rows; total reading {sorted(notes['total_reading'])}; total == cpu+memory+disk in "
        f"{notes['identity']}/{len(got)}; {DIGITS} fraction digits in {notes['scale']}/{len(got)}")
    return not bad


def costs(sh=None, group=G_A):
    if sh is not None:
        COUNT["prices_calls"] += 1
    return c.usage.costs(TODAY, TODAY, group_by=group, prices=sh) if sh is not None else c.usage.costs(TODAY, TODAY, group_by=group)


def compare_all(label, sh, answers, before):
    """answers: {group: rows}; the computation is made from the raw rows and from the query rows of the valid bracket."""
    raw, query = finest_raw(before["raw"]), finest_query(before["query"])
    ok = True
    for group, rows in answers.items():
        if group != G_D:
            ok &= compare(f"{label} group_by {group}", sh, group, rows, raw, "RAW")
        ok &= compare(f"{label} group_by {group}", sh, group, rows, query, "QUERY")
    return ok


def bracket(name, work, attempts=30):
    """work() makes the calls and returns their results; valid when the usage read before equals the usage read after."""
    for attempt in range(1, attempts + 1):
        before = reads()
        result = work()
        after = reads()
        if before == after:
            say(f"== {name}: valid bracket at attempt {attempt}; {now()} UTC; load {load()}")
            return before, result
        say(f"   {name}: bracket {attempt} not valid (the usage changed during the calls); waiting 20 s")
        time.sleep(20)
    check(f"{name}: a valid bracket within {attempts} attempts", False)
    return None, None


def raises(call):
    try:
        call()
        return None
    except Exception as exc:  # noqa: BLE001
        return type(exc).__name__


# ---- phases ------------------------------------------------------------------------------------------------------------------------
def phase_one(machines, label):
    """P1: no sheet deployed; 10 calls of costs(prices=S1)."""
    say(f"\n## {label}: no sheet deployed, 10 calls of costs(prices=S1)")
    h0 = state()
    LOG[f"{label}_state_before"] = h0
    check(f"{label}: prices.get() raises NotFoundError on m1, m2 and m4 before the calls", all(h0[f"prices {m}"] == "NotFoundError" for m in CL), prices_of(h0))
    check(f"{label}: costs() without prices= raises NotFoundError before the calls", raises(lambda: costs()) == "NotFoundError")

    def ten():
        return [costs(S1, G_A) for _ in range(10)]

    before, answers = bracket(f"{label} 10 calls", ten)
    if before is None:
        return None
    LOG[f"{label}_raw_usage"] = before["raw"]
    dumps = [dump(r) for r in answers]
    check(f"{label}: all 10 answers equal each other ({len(answers[0])} rows)", all(d == dumps[0] for d in dumps) and len(answers[0]) > 0)
    kinds = {}
    for r in answers[0]:
        kinds.setdefault(r.group["kind"], []).append(r.group["machine_id"])
    check(f"{label}: the rows are of kind app on m3 and m4, and machine rows of all 4 machines",
          kinds.get("app") and sorted(kinds["app"]) == sorted([machines["13"], machines["14"]]) and sorted(kinds.get("machine", [])) == sorted(machines.values()), kinds)
    say(f"      kinds and machines in the answer: { {k: len(v) for k, v in kinds.items()} }")
    compare_all(f"{label} the 10 equal answers", S1, {G_A: answers[0]}, before)
    usage_agrees(label, before)
    h1 = state()
    same_state(h0, h1, f"{label} after the 10 calls")
    check(f"{label}: prices.get() raises NotFoundError on m1, m2 and m4 after the calls", all(h1[f"prices {m}"] == "NotFoundError" for m in CL), prices_of(h1))
    check(f"{label}: status().revision is {h0['revision m2']} on m1, m2, m4 after the calls (before: {revisions(h0)}; after: {revisions(h1)})",
          set(revisions(h1).values()) == {h0["revision m2"]} and len(set(revisions(h0).values())) == 1)
    check(f"{label}: no new row in deployment, revision_v2 or decl on m2 and m4",
          all(h1[f"tables {m}"] == h0[f"tables {m}"] for m in ("m2", "m4")))
    check(f"{label}: costs() without prices= still raises NotFoundError", raises(lambda: costs()) == "NotFoundError")
    extra_before, extra = bracket(f"{label} 3 more groupings", lambda: {g: costs(S1, g) for g in (G_B, G_C, G_D)})
    if extra_before is not None:
        compare_all(f"{label} S1", S1, extra, extra_before)
    same_state(h0, state(), f"{label} after the 13 calls")
    return h0


def phase_two(machines, h0):
    """P2: deploy S2, then costs(), costs(prices=S1), costs()."""
    say("\n## P2: deploy S2")
    r0 = h0["revision m2"]
    receipt = c.deploy(S2)
    say(f"   receipt: id {receipt.id} kind {receipt.kind} revision {receipt.revision} action {receipt.action} changes {len(receipt.changes)}")
    check(f"P2: the receipt has revision {r0 + 1}, action created and one change", receipt.revision == r0 + 1 and receipt.action == "created" and len(receipt.changes) == 1,
          (receipt.revision, receipt.action, len(receipt.changes)))
    h2 = state_when(lambda s: set(revisions(s).values()) == {r0 + 1} and all(s[f"tables {m}"]["decl"] for m in ("m2", "m4")))
    LOG["P2_state_after_deploy"] = h2
    check(f"P2: status().revision is {r0 + 1} on m1, m2 and m4", set(revisions(h2).values()) == {r0 + 1}, revisions(h2))
    for m in ("m2", "m4"):
        t0, t2 = h0[f"tables {m}"], h2[f"tables {m}"]
        new_dep = [r for r in t2["deployment"] if r not in t0["deployment"]]
        new_rev = [r for r in t2["revision_v2"] if r not in t0["revision_v2"]]
        decl = [r for r in t2["decl"] if r["kind"] == "prices"]
        check(f"P2 {m}: exactly one new deployment row and one new revision_v2 row, both of kind prices at revision {r0 + 1}, and the decl row of the sheet",
              len(new_dep) == 1 and new_dep[0]["kind"] == "prices" and new_dep[0]["revision"] == r0 + 1 and len(new_rev) == 1
              and new_rev[0]["kind"] == "prices" and new_rev[0]["revision"] == r0 + 1 and len(decl) == 1 and decl[0]["revision"] == r0 + 1
              and len(t2["deployment"]) == len(t0["deployment"]) + 1 and len(t2["revision_v2"]) == len(t0["revision_v2"]) + 1,
              (new_dep, new_rev, decl))

    def work():
        return {"s2_first": {g: costs(None, g) for g in (G_A, G_B, G_C, G_D)}, "s1": {g: costs(S1, g) for g in (G_A, G_B, G_C, G_D)},
                "s2_again": {g: costs(None, g) for g in (G_A, G_B, G_C, G_D)}}

    before, got = bracket("P2 costs(), costs(prices=S1), costs()", work)
    if before is None:
        return h2
    compare_all("P2 costs() with S2 deployed", S2, got["s2_first"], before)
    compare_all("P2 costs(prices=S1) with S2 deployed", S1, got["s1"], before)
    compare_all("P2 costs() after the prices=S1 calls", S2, got["s2_again"], before)
    check("P2: the second costs() has the same rows as the first (a prices= call in between changed nothing)",
          all(dump(got["s2_first"][g]) == dump(got["s2_again"][g]) for g in got["s2_first"]))
    check("P2: the S1 rows differ from the S2 rows in every grouping", all(dump(got["s1"][g]) != dump(got["s2_first"][g]) for g in got["s1"]))
    s1k = {r.group["kind"]: r.total for r in got["s1"][G_B]}
    s2k = {r.group["kind"]: r.total for r in got["s2_first"][G_B]}
    ratios = {k: (float(s1k[k] / s2k[k]) if s2k[k] else None) for k in ("app", "machine") if k in s1k and k in s2k}
    check(f"P2: S1 total is at least 10 times the S2 total in the groups of kind app and machine ({ratios})",
          set(ratios) == {"app", "machine"} and all(v is not None and v >= 10 for v in ratios.values()))
    h3 = state()
    for m in CL:
        check(f"P2 {m}: prices.get() equals S2 in the order of its rules and is not S1",
              h3[f"prices {m}"] != "NotFoundError" and h3[f"prices {m}"]["sheet"] == S2.to_dict() and h3[f"prices {m}"]["sheet"] != S1.to_dict(), h3[f"prices {m}"])
    check(f"P2: status().revision is still {r0 + 1} on m1, m2, m4 after the calls", set(revisions(h3).values()) == {r0 + 1}, revisions(h3))
    same_state(h2, h3, "P2 after costs(), costs(prices=S1), costs()")
    return h3


def phase_three(machines, h3):
    """P3: the two orders of the rules, with S2 deployed."""
    say("\n## P3: costs(prices=SA) and costs(prices=SB) with S2 deployed")

    def work():
        return {"SA": {g: costs(SA, g) for g in (G_A, G_B, G_C, G_D)}, "SB": {g: costs(SB, g) for g in (G_A, G_B, G_C, G_D)},
                "S2": {g: costs(None, g) for g in (G_A, G_B, G_C, G_D)}}

    before, got = bracket("P3 SA, SB, costs()", work)
    if before is None:
        return h3
    LOG["P3_rows"] = {k: {str(g): dump(v) for g, v in d.items()} for k, d in got.items()}
    compare_all("P3 costs(prices=SA)", SA, got["SA"], before)
    compare_all("P3 costs(prices=SB)", SB, got["SB"], before)
    compare_all("P3 costs() after them (S2 deployed)", S2, got["S2"], before)
    by = lambda rows: {(r.group["kind"], r.group["machine_id"]): r for r in rows}  # noqa: E731
    sa, sb = by(got["SA"][G_A]), by(got["SB"][G_A])
    m3, m4, others = machines["13"], machines["14"], [machines["11"], machines["12"], machines["14"]]
    differs = lambda key: (sa[key].cpu, sa[key].memory, sa[key].total) != (sb[key].cpu, sb[key].memory, sb[key].total)  # noqa: E731
    check("P3: the machine row of m3 (spot and gold) differs between SA and SB", ("machine", m3) in sa and differs(("machine", m3)))
    check("P3: the app row of A on m3 differs between SA and SB", ("app", m3) in sa and differs(("app", m3)))
    check("P3: the machine rows of m1, m2 and m4 are equal between SA and SB", all(("machine", m) in sa and not differs(("machine", m)) for m in others))
    check("P3: the app row of B on m4 (gold only) is equal between SA and SB", ("app", m4) in sa and not differs(("app", m4)))
    say("      m3 machine row SA " + str((sa[("machine", m3)].cpu, sa[("machine", m3)].memory, sa[("machine", m3)].total)) + " SB "
        + str((sb[("machine", m3)].cpu, sb[("machine", m3)].memory, sb[("machine", m3)].total)))
    ca, cb = {r.group["machine_label:capacity_type"]: r for r in got["SA"][G_C]}, {r.group["machine_label:capacity_type"]: r for r in got["SB"][G_C]}
    check("P3: grouped by machine_label:capacity_type the group spot differs between SA and SB and the group None is equal",
          set(ca) == {"spot", None} == set(cb) and ca["spot"].total != cb["spot"].total and dump([ca[None]]) == dump([cb[None]]), (set(ca), set(cb)))
    same_state(h3, state(), "P3 after the calls with SA and SB")
    return h3


def decl_order(snap, machine="m2"):
    """The cpu prices of the rules in the stored declaration of the sheet, in order."""
    row = next(r for r in snap[f"tables {machine}"]["decl"] if r["kind"] == "prices")
    found = []

    def walk(obj):
        if isinstance(obj, dict):
            if isinstance(obj.get("rules"), list):
                found.append([Decimal(str(r["cpu_core_hour"])) for r in obj["rules"]])
            for v in obj.values():
                walk(v)
        elif isinstance(obj, list):
            for v in obj:
                walk(v)

    walk(json.loads(row["declared"]))
    return found[0] if found else None


def phase_four(machines, h3):
    """P4: deploy SA, then SB; the order is kept by the wire and the store."""
    say("\n## P4: deploy SA, then SB")
    revision = h3["revision m2"]
    previous = None
    for name, sh in (("SA", SA), ("SB", SB)):
        revision += 1
        receipt = c.deploy(sh)
        check(f"P4 {name}: the receipt has revision {revision}, action updated and one change", receipt.revision == revision and receipt.action == "updated" and len(receipt.changes) == 1,
              (receipt.revision, receipt.action, len(receipt.changes)))
        snap = state_when(lambda s: set(revisions(s).values()) == {revision} and all(s[f"prices {m}"] != "NotFoundError" and s[f"prices {m}"]["sheet"] == sh.to_dict() for m in CL))
        check(f"P4 {name}: status().revision is {revision} on m1, m2, m4", set(revisions(snap).values()) == {revision}, revisions(snap))
        want = [r["cpu_core_hour"] for r in sh.to_dict()["rules"]]
        for m in CL:
            got = snap[f"prices {m}"]
            check(f"P4 {name} {m}: prices.get() returns the rules in the deployed order {want}",
                  got != "NotFoundError" and [r["cpu_core_hour"] for r in got["sheet"]["rules"]] == want and got["sheet"] == sh.to_dict(), got)
        for m in ("m2", "m4"):
            order = decl_order(snap, m)
            check(f"P4 {name} {m}: the stored declaration (table decl) lists the rules in the deployed order", order == [Decimal(x) for x in want], order)
        before, got_rows = bracket(f"P4 {name} costs()", lambda: {g: costs(None, g) for g in (G_A, G_B, G_C, G_D)})
        if before is not None:
            compare_all(f"P4 costs() with {name} deployed", sh, got_rows, before)
        if previous is not None:
            check("P4: the order read back after SB differs from the order read back after SA", previous != [r["cpu_core_hour"] for r in snap["prices m2"]["sheet"]["rules"]])
        previous = [r["cpu_core_hour"] for r in snap["prices m2"]["sheet"]["rules"]]
    check("P4: SA != SB (equality sees the order)", SA != SB)


def machines_by_octet():
    return {m.address.split(":")[0].split(".")[-1]: m.id for m in c.machines.list()}


def config_settle():
    out = {}
    for m in ("m1", "m2", "m3", "m4"):
        done = subprocess.run(["docker", "exec", f"{PREFIX}-{m}", "sh", "-c", "grep -A2 usage_settle /etc/nca/config.json | tr -d ' \\n'"],
                              capture_output=True, text=True)
        out[m] = done.stdout.strip()
    return out


def wait_settled():
    """After the removal: poll the raw rows of m2 every 10 s until the app rows of A and B have pod_ms >= MIN_POD_MS and the next tick
    (a change of the rows) leaves the app, cron and volume rows as they were."""
    started = time.monotonic()
    ticks: list[str] = []
    prev = raw_usage()
    base = None
    base_ticks = 0
    last_rows = prev
    while time.monotonic() - started < MAX_WAIT_S:
        rows = raw_usage()
        changed = rows != prev
        stable_part = [r for r in rows if r["kind"] in ("app", "cron", "volume")]
        if changed:
            ticks.append(now())
            say(f"   tick {len(ticks)} at {now()} UTC ({time.monotonic() - started:.0f} s after the removal): pod_ms A {pod_ms_of(rows, A)} B {pod_ms_of(rows, B)}; load {load()}")
        if base is None:
            if pod_ms_of(rows, A) >= MIN_POD_MS and pod_ms_of(rows, B) >= MIN_POD_MS:
                base, base_ticks = stable_part, len(ticks)
                say(f"   the app rows have pod_ms A {pod_ms_of(rows, A)} and B {pod_ms_of(rows, B)} at {now()} UTC; waiting for the next tick")
        elif changed and len(ticks) > base_ticks:
            if stable_part == base:
                LOG["ticks"] = ticks
                LOG["settled_after_s"] = round(time.monotonic() - started)
                say(f"   settled: at tick {len(ticks)} ({now()} UTC) the app and volume rows were equal to those before the tick; {time.monotonic() - started:.0f} s after the removal")
                return True
            base, base_ticks = stable_part, len(ticks)
            say("   the app rows moved at that tick; waiting for the next one")
        prev, last_rows = rows, rows
        time.sleep(10)
    LOG["ticks"] = ticks
    return False


# ---- the run -----------------------------------------------------------------------------------------------------------------------
say(f"live PYCOR-031 tag {TAG}, day {DAY}, load {load()}, SDK {nca.__file__}, control {CONTROL}, {now()} UTC")
machines = machines_by_octet()
say("machines by last octet: " + ", ".join(f"{k}={v}" for k, v in sorted(machines.items())))
LOG["machines"] = machines
settle = config_settle()
LOG["usage_settle_config"] = settle
say(f"usage_settle in /etc/nca/config.json (not changed): {settle}")

if CONTROL:
    say("control: removing the sheet with the product call prices.remove(), then P1 again")
    c.prices.remove()
    h = phase_one(machines, "LC")
else:
    # L0, labels, apps
    h = state()
    check("L0: prices.get() raises NotFoundError on m1, m2 and m4 (no sheet deployed yet)", all(h[f"prices {m}"] == "NotFoundError" for m in CL), prices_of(h))
    check("L0: costs() without prices= raises NotFoundError", raises(lambda: costs()) == "NotFoundError")
    c.machines.label(machines["13"], {"capacity_type": "spot", "tier": "gold", "zone": "a"})
    c.machines.label(machines["14"], {"tier": "gold", "zone": "b"})
    labels = {m.address.split(":")[0].split(".")[-1]: m.labels for m in c.machines.list()}
    LOG["machine_labels"] = labels
    check("setup: machine labels are m3 {capacity_type spot, tier gold, zone a}, m4 {tier gold, zone b}, m1 and m2 only the system label ingress=true",
          labels["13"] == {"capacity_type": "spot", "tier": "gold", "zone": "a"} and labels["14"] == {"tier": "gold", "zone": "b"}
          and set(labels["11"]) <= {"ingress"} and set(labels["12"]) <= {"ingress"}, labels)
    busy = ["sh", "-c", "while :; do :; done"]
    app_a = App(A, image=IMAGE, port=None, command=busy, labels={"pycor031": TAG}, requires={"capacity_type": "spot"}, reserved_cpu=0.1, max_cpu=0.3,
                reserved_memory="256Mi", volumes={"/v": Volume("v", type="local", size="64Mi", retain=False)})
    app_b = App(B, image=IMAGE, port=None, command=busy, labels={"pycor031": TAG}, requires={"zone": "b"}, reserved_cpu=0.05, max_cpu=0.1,
                reserved_memory="128Mi")
    receipt = c.deploy(app_a, app_b)
    status = receipt.wait_ready(timeout="8m")
    check("setup: apps A and B deployed (no sheet) and ready", status.state == "ready", status.state)
    ready_at = time.monotonic()
    placed = {A: [p.machine_id for p in c.apps.pods(A)], B: [p.machine_id for p in c.apps.pods(B)]}
    LOG["placement"] = placed
    check("setup: A runs on m3 (spot) and B on m4", placed[A] == [machines["13"]] and placed[B] == [machines["14"]], placed)
    check("setup: no sheet was deployed by the setup (prices.get() raises NotFoundError)", raises(lambda: c.prices.get()) == "NotFoundError")
    time.sleep(max(0.0, MEASURE_S - (time.monotonic() - ready_at)))
    say(f"measured for {time.monotonic() - ready_at:.0f} s since ready; removing A and B at {now()} UTC; load {load()}")
    c.apps.remove(A)
    c.apps.remove(B)
    settled = check(f"the window is settled (app rows pod_ms >= {MIN_POD_MS}, then a tick that leaves them as they were) within {MAX_WAIT_S // 60} min", wait_settled())
    if settled:
        h0 = phase_one(machines, "P1")
        if h0:
            h3 = phase_two(machines, h0)
            h3 = phase_three(machines, h3)
            phase_four(machines, h3)
    check("W: today (UTC) at the end is the day of the start", datetime.now(timezone.utc).date() == TODAY)

LOG["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
LOG["failed"] = FAILED
LOG["prices_calls"] = COUNT["prices_calls"]
(OUT / "live-result.json").write_text(json.dumps(LOG, indent=1, default=str))
say(f"\n{COUNT['ok']} ok, {len(FAILED)} failed; {COUNT['prices_calls']} calls of costs(prices=...) in all; load {load()}")
for name in FAILED:
    say("  failed: " + name)
sys.exit(1 if FAILED else 0)
