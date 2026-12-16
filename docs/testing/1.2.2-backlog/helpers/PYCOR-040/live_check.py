#!/usr/bin/env python3
"""PYCOR-040, live part: ``usage.query`` against a real cluster (Python SDK 1.2.2).

Run on the WSL host against the Docker cluster of ``~/nca123/bin/live`` (3 controllers m1, m2, m4 and 1 worker m3):

    LIVE_PREFIX=... LIVE_SUBNET_PREFIX=... python3.11 live_check.py [--sdk SRC] [--out DIR]

Fixed before the run.

Setup: one app (``busybox sleep 3600``, no port, 0.1 core, 32 MiB), one deploy. The pod is waited ready
(``Deployment.wait_ready``); the hold starts at that return and lasts 180 s; then ``apps.remove``. Metering shows
only after a settle (5 minutes, or the removal of the container), so the app is removed and the numbers are read after.

How two calls are made comparable. Metering moves between two calls (a settle every 5 minutes, the idle capacity of
every machine with it), so two reads of different calls are compared only inside a bracket: a non-daily read A, then
the daily read D, then the same non-daily read B, with the same range and group_by. Every counter is monotonic, so
if A and B are identical (every group, every field) no commit happened between them and D was read in the same
state: A and D are compared. A bracket that fails is retried, 10 s later, up to 12 times per (group_by, range). Before
the brackets, the app's row is waited for: the by-``app_id`` read over today holds it with ``pod_ms`` >= 175,000 and
the app's row is identical in two reads 10 s apart (900 s at most; the first run waited 300 s and saw no row at all,
so the window was the documented lag and no more, and the one rerun widened it, nothing else). Equal means equal in all 8 counters, ``day`` and
``complete``, as a multiset of rows with their group.

Expectations (judged):
  L1  3 machines are controllers and 1 is a worker; the app has 1 ready pod; the hold lasts at least 180 s.
  L2  after the removal, the by-``app_id`` read over today (UTC) has exactly one row whose group is
      {"app_id": <the app>}, with 175,000 <= pod_ms <= (ms from just before the deploy call to the return of the
      removal) + 15,000.
  L3  each row of each judged read, as the SDK returns it, equals the daemon's raw JSON row: ``day`` None (non-daily)
      or the ``date`` of the raw day (daily); the same group dict; the 8 counters ``int`` and equal; ``complete`` the
      raw bool; same number of rows.
  L4  by ``app_id``, over today: every row's group has exactly the key ``app_id``; every row has complete False.
  L5  by ``kind``, over today: every row's group has exactly the key ``kind``; every row has complete False; there is
      a row ``kind`` "app" and its ``pod_ms`` equals the app's (the app is the only app of the cluster).
  L6  daily=True over today: every row has ``day`` equal to today's date (a ``date``), the requested group keys and
      complete False.
  L7  in a bracket that held, for each group the sum of every counter over the daily rows equals the non-daily row, in
      the groups of both group_by values and for both ranges (today..today, and the 3 days today-2..today); the group
      sets are the same. ``pod_ms`` is the record's; the 7 other counters are reported in their own lines.
  L8  each single group_by key of the record (kind, app_id, job_id, volume, machine_id, instance_type, label:team,
      machine_label:zone) is accepted by the daemon over today, and every row it returns has exactly that key in its
      group.
Not judged, reported: whether a ``kind`` "machine" row (idle capacity) exists; the other counters of the app (reserved
CPU and memory against 0.1 core and 32 MiB); the pre-deploy read; the load.
Exit 0 when all hold.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

ROOT = os.path.abspath(os.path.join(HERE, *[".."] * 5))
ap = argparse.ArgumentParser()
ap.add_argument("--sdk", default=os.environ.get("NCA_SDK_SRC") or os.path.join(ROOT, "sdk", "python", "src"))
ap.add_argument("--out", default=None)
ARGS = ap.parse_args()
sys.path.insert(0, ARGS.sdk)
import nabedra_container_apps as nca  # noqa: E402

OUT = ARGS.out
LOG = open(os.path.join(OUT, "live.log"), "w") if OUT and os.path.isdir(OUT) else None
CHECKS: list[tuple[str, bool, str]] = []
READS: list[dict] = []

COUNTERS = ("pod_ms", "cpu_reserved_core_ms", "cpu_used_core_ms", "cpu_burst_core_ms", "memory_reserved_mib_ms",
            "memory_used_mib_ms", "memory_burst_mib_ms", "disk_mib_ms")
HOLD_S = 180.0
POD_MS_LOW = 175_000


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


def tree_hash() -> str:
    pkg = os.path.dirname(os.path.realpath(nca.__file__))
    h = hashlib.sha256()
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        for name in sorted(filenames):
            if name.endswith(".py"):
                path = os.path.join(dirpath, name)
                h.update(os.path.relpath(path, pkg).encode() + b"\0")
                with open(path, "rb") as fh:
                    h.update(fh.read() + b"\0")
    return h.hexdigest()


TAG = os.urandom(2).hex()
APP = f"p40-usage-{TAG}"
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"
ENDPOINT = f"https://{live.ip_of('m2')}:7400"
PAGES: list[dict] = []


def spy(cluster: object) -> None:
    """Keep the raw answer pages of every ``GET /v3/usage``; the call itself is unchanged."""
    transport = cluster._transport  # type: ignore[attr-defined]
    original = transport.request

    def request(method, path, *args, **kwargs):  # type: ignore[no-untyped-def]
        answer = original(method, path, *args, **kwargs)
        if method == "GET" and path == "/v3/usage":
            PAGES.append(json.loads(json.dumps(answer)))
        return answer

    transport.request = request


def utc_today() -> date:
    return datetime.now(timezone.utc).date()


def read(cluster, start: date, end: date, group_by: tuple, daily: bool, why: str):
    """One ``usage.query``: the SDK rows, the raw rows of the answer and a line in the read log."""
    PAGES.clear()
    t0 = time.monotonic()
    rows = cluster.usage.query(start, end, group_by=group_by, daily=daily)
    took = time.monotonic() - t0
    raw = [item for page in PAGES for item in page["items"]]
    READS.append({"at": datetime.now(timezone.utc).strftime("%H:%M:%S"), "why": why, "range": [start.isoformat(), end.isoformat()],
                  "group_by": list(group_by), "daily": daily, "rows": len(rows), "pages": len(PAGES),
                  "seconds": round(took, 3), "raw": raw})
    return rows, raw


def canon(rows) -> list:
    return sorted(((tuple(sorted(r.group.items())), r.day, tuple(getattr(r, c) for c in COUNTERS), r.complete) for r in rows),
                  key=repr)


def equals_raw(rows, raw, daily: bool) -> list[str]:
    """The ways in which the SDK rows differ from the daemon's raw rows (empty when equal)."""
    if len(rows) != len(raw):
        return [f"{len(rows)} rows, raw {len(raw)}"]
    bad: list[str] = []
    for n, (row, item) in enumerate(zip(rows, raw)):
        if daily:
            if type(row.day) is not date or row.day != date.fromisoformat(item["day"]):
                bad.append(f"row {n} day {row.day!r} raw {item['day']!r}")
        elif row.day is not None or item["day"] is not None:
            bad.append(f"row {n} day {row.day!r} raw {item['day']!r}")
        if row.group != item["group"]:
            bad.append(f"row {n} group {row.group!r} raw {item['group']!r}")
        for name in COUNTERS:
            if type(item[name]) is not int:
                bad.append(f"row {n} raw {name} is {type(item[name]).__name__}")
            if type(getattr(row, name)) is not int or getattr(row, name) != item[name]:
                bad.append(f"row {n} {name} {getattr(row, name)!r} raw {item[name]!r}")
        if row.complete is not item["complete"]:
            bad.append(f"row {n} complete {row.complete!r} raw {item['complete']!r}")
    return bad


def sums_of(rows) -> dict:
    out: dict[tuple, list[int]] = {}
    for r in rows:
        acc = out.setdefault(tuple(sorted(r.group.items())), [0] * 8)
        for i, c in enumerate(COUNTERS):
            acc[i] += getattr(r, c)
    return out


def bracket(cluster, start: date, end: date, group_by: tuple):
    """Reads A (non-daily), D (daily), B (non-daily); returns (A, rawA, D, rawD, tries) when A == B, else None after 12 tries."""
    for attempt in range(1, 13):
        a, raw_a = read(cluster, start, end, group_by, False, f"bracket {attempt} A")
        d, raw_d = read(cluster, start, end, group_by, True, f"bracket {attempt} D")
        b, _ = read(cluster, start, end, group_by, False, f"bracket {attempt} B")
        if canon(a) == canon(b):
            return a, raw_a, d, raw_d, attempt
        say(f"  bracket {attempt} for {group_by} {start}..{end}: A and B differ (metering moved), retrying in 10 s")
        time.sleep(10)
    return None


def main() -> int:
    os.environ["NCA_API_KEY"] = live.api_key()
    cluster = nca.Cluster(ENDPOINT, api_key=live.api_key(), timeout="60s")
    spy(cluster)
    today = utc_today()
    now_utc = datetime.now(timezone.utc)
    say(f"endpoint {ENDPOINT}  app {APP}  python {sys.version.split()[0]}  utc {now_utc:%Y-%m-%d %H:%M:%S}  load {load()}")
    say(f"sdk {os.path.dirname(os.path.realpath(nca.__file__))}  tree sha256 {tree_hash()}")
    if now_utc.hour == 23 and now_utc.minute >= 30:
        say("too close to 00:00 UTC for a range of one day: stop")
        return 2
    try:
        binary = live.mx("m1", "sh", "-c", "sha256sum /usr/local/bin/nca | cut -c1-16; nca --version", check=False).split("\n")
        say(f"binary on m1: sha256 {binary[0]}  version {binary[1] if len(binary) > 1 else '?'}")
    except Exception as exc:  # noqa: BLE001
        say(f"binary read failed: {type(exc).__name__}")
    machines = cluster.machines.list()
    roles = sorted(m.role for m in machines)
    say("machines: " + ", ".join(f"{m.id}:{m.role}:{m.raft_role}" for m in machines))
    check("L1 3 controllers and 1 worker", roles == ["controller", "controller", "controller", "worker"], roles)

    deploy_at = removed_at = None
    try:
        pre, _ = read(cluster, today, today, ("app_id",), False, "before the deploy")
        say(f"before the deploy: {len(pre)} row(s) by app_id: " + ", ".join(f"{r.group}" for r in pre))
        t_deploy = time.monotonic()
        deploy_at = datetime.now(timezone.utc)
        d = cluster.deploy(nca.App(APP, image=IMAGE, port=None, reserved_cpu=0.1, reserved_memory="32Mi", stop_timeout="1s",
                                   command=["sh", "-c", "exec sleep 3600"]))
        d.wait_ready(timeout="150s")
        t_ready = time.monotonic()
        st = cluster.apps.status(APP)
        pods = cluster.apps.pods(APP)
        say(f"ready {t_ready - t_deploy:.1f} s after the deploy call: state {st.state} ready_pods {st.ready_pods} pods {len(pods)}  load {load()}")
        check("L1 the app has 1 pod and it is ready", st.ready_pods == 1 and len(pods) == 1, (st.state, st.ready_pods, len(pods)))
        time.sleep(max(0.0, HOLD_S - (time.monotonic() - t_ready)))
        held = time.monotonic() - t_ready
        removed_call = time.monotonic()
        cluster.apps.remove(APP)
        removed_at = datetime.now(timezone.utc)
        span_ms = (time.monotonic() - t_deploy) * 1000
        say(f"held {held:.1f} s after ready; removed {time.monotonic() - removed_call:.2f} s call; deploy call to removal return {span_ms / 1000:.1f} s")
        check("L1 the hold lasted at least 180 s", held >= HOLD_S, f"{held:.1f} s")

        # wait for the app's row
        say("== waiting for the app's row (settle at removal, report, commit)")
        deadline = time.monotonic() + 900
        last = None
        found = None
        while time.monotonic() < deadline:
            rows, _ = read(cluster, today, today, ("app_id",), False, "wait for the row")
            mine = [r for r in rows if r.group.get("app_id") == APP]
            now = tuple(getattr(mine[0], c) for c in COUNTERS) if mine else None
            say(f"  {datetime.now(timezone.utc):%H:%M:%S} rows {len(rows)} app row pod_ms {mine[0].pod_ms if mine else None}")
            if mine and mine[0].pod_ms >= POD_MS_LOW and now == last:
                found = mine[0]
                break
            last = now
            time.sleep(10)
        if found is None:  # diagnosis only, no verdict: what the daemon itself says
            for cmd in (("nca", "usage", "--start", today.isoformat(), "--end", today.isoformat()),
                        ("sh", "-c", "journalctl --no-pager 2>/dev/null | grep -i usage | tail -8 | cut -c1-240")):
                try:
                    say("diagnosis on m1: " + " ".join(cmd[:4]) + "\n" + live.mx("m1", *cmd, check=False)[:1500])
                except Exception as exc:  # noqa: BLE001
                    say(f"diagnosis failed: {type(exc).__name__}")
        check(f"L2 the app's row appears with pod_ms >= {POD_MS_LOW} and stays the same over 10 s (within 900 s of the removal)",
              found is not None, found.pod_ms if found else "none")

        # the judged reads
        say("== the judged brackets")
        results: dict = {}
        for rng_name, start in (("today", today), ("3 days", today - timedelta(days=2))):
            for group_by in (("app_id",), ("kind",)):
                r = bracket(cluster, start, today, group_by)
                check(f"L7 a bracket held for group_by {list(group_by)} over {rng_name} (A == B, every group and field)",
                      r is not None, f"after {r[4]} bracket(s)" if r else "none of 12")
                if r:
                    results[(rng_name, group_by)] = r
        t_today = utc_today()
        check("the UTC day did not change during the run", t_today == today, f"{today} -> {t_today}")

        for (rng_name, group_by), (a, raw_a, dly, raw_d, tries) in results.items():
            key = group_by[0]
            tag = f"{list(group_by)} over {rng_name}"
            bad = equals_raw(a, raw_a, False) + equals_raw(dly, raw_d, True)
            check(f"L3 {tag}: the SDK rows (non-daily {len(a)}, daily {len(dly)}) equal the daemon's raw rows, types included", not bad, bad[:3] or "equal")
            check(f"L4/L5 {tag}: every row's group has exactly the key {key!r}",
                  all(set(r.group) == {key} for r in a + dly), sorted({tuple(r.group) for r in a + dly}))
            check(f"L4/L5 {tag}: every row (non-daily and daily) has complete False",
                  all(r.complete is False for r in a + dly), sorted({r.complete for r in a + dly}))
            check(f"L6 {tag}: every daily row has day = today ({today}) as a date, no non-daily row has a day",
                  all(type(r.day) is date and r.day == today for r in dly) and all(r.day is None for r in a),
                  sorted({str(r.day) for r in dly}))
            sa, sd = sums_of(a), sums_of(dly)
            check(f"L7 {tag}: the daily rows cover the same groups as the non-daily rows ({len(sa)} groups)", set(sa) == set(sd), (len(sa), len(sd)))
            pod_bad = [g for g in sa if sd.get(g, [None])[0] != sa[g][0]]
            check(f"L7 {tag}: for each of {len(sa)} groups the sum of pod_ms over the daily rows equals the non-daily total", not pod_bad,
                  {str(g): (sa[g][0], sd.get(g, [None])[0]) for g in sa})
            for i, c in enumerate(COUNTERS[1:], 1):
                other_bad = [g for g in sa if sd.get(g, [None] * 8)[i] != sa[g][i]]
                check(f"L7 {tag}: {c}: the sum over the daily rows equals the non-daily total, all groups", not other_bad, other_bad[:2] or "equal")
            if rng_name == "today":
                say(f"  {tag}: {len(dly)} daily rows, {len(a)} non-daily rows; groups " + ", ".join(str(dict(g)) for g in sa))

        # the app, by app_id and by kind
        ra = results.get(("today", ("app_id",)))
        rk = results.get(("today", ("kind",)))
        mine = [r for r in (ra[0] if ra else []) if r.group.get("app_id") == APP]
        upper = span_ms + 15_000
        mine_ok = len(mine) == 1 and POD_MS_LOW <= mine[0].pod_ms <= upper
        check(f"L2 by app_id over today: exactly one row {{'app_id': {APP!r}}}, {POD_MS_LOW} <= pod_ms <= {upper:.0f}", mine_ok,
              [(dict(r.group), r.pod_ms) for r in mine])
        if mine:
            r = mine[0]
            say(f"  app row: pod_ms {r.pod_ms}  cpu_reserved_core_ms {r.cpu_reserved_core_ms} (0.1 core x pod_ms = {r.pod_ms // 10})  "
                f"memory_reserved_mib_ms {r.memory_reserved_mib_ms} (32 MiB x pod_ms = {32 * r.pod_ms})  cpu_used {r.cpu_used_core_ms} "
                f"cpu_burst {r.cpu_burst_core_ms} mem_used {r.memory_used_mib_ms} mem_burst {r.memory_burst_mib_ms} disk {r.disk_mib_ms}")
        kinds = [r for r in (rk[0] if rk else []) if r.group.get("kind") == "app"]
        check("L5 by kind over today: one row kind 'app' and its pod_ms equals the app's",
              len(kinds) == 1 and len(mine) == 1 and kinds[0].pod_ms == mine[0].pod_ms,
              [(dict(r.group), r.pod_ms) for r in kinds])
        say("  kind rows over today: " + ", ".join(f"{r.group['kind']} pod_ms {r.pod_ms}" for r in (rk[0] if rk else [])))
        say("  idle capacity (kind 'machine'): " + ("present" if any(r.group.get("kind") == "machine" for r in (rk[0] if rk else [])) else "absent"))
        by_app_none = [r for r in (ra[0] if ra else []) if r.group.get("app_id") is None]
        say("  by app_id, rows whose app_id is None: " + (", ".join(f"pod_ms {r.pod_ms} cpu_reserved {r.cpu_reserved_core_ms}" for r in by_app_none) or "none"))

        # L8: every single key
        say("== L8: each group_by key of the record, one call each")
        for key in ("kind", "app_id", "job_id", "volume", "machine_id", "instance_type", "label:team", "machine_label:zone"):
            try:
                rows, raw = read(cluster, today, today, (key,), False, f"key {key}")
                raised = None
            except Exception as exc:  # noqa: BLE001
                rows, raw, raised = [], [], exc
            check(f"L8 group_by [{key!r}] accepted over today, every row's group has exactly that key",
                  raised is None and all(set(r.group) == {key} for r in rows) and not equals_raw(rows, raw, False),
                  f"{len(rows)} rows" if raised is None else f"{type(raised).__name__}: {str(raised)[:100]}")
    finally:
        try:
            cluster.apps.remove(APP)
        except Exception as exc:  # noqa: BLE001 - already removed, or tidy-up
            say(f"cleanup: {type(exc).__name__}")
        cluster.close()
    failed = [c for c in CHECKS if not c[1]]
    if OUT and os.path.isdir(OUT):
        with open(os.path.join(OUT, "live_reads.jsonl"), "w") as f:
            for r in READS:
                f.write(json.dumps(r) + "\n")
        with open(os.path.join(OUT, "live_checks.tsv"), "w") as f:
            f.write("\n".join(f"{'ok' if ok else 'FAIL'}\t{n}\t{d}" for n, ok, d in CHECKS) + "\n")
    say(f"deploy {deploy_at}, removal {removed_at}, load {load()}")
    say(f"{'PASS' if not failed else 'FAIL'}: {len(CHECKS) - len(failed)} of {len(CHECKS)} checks hold" +
        ("" if not failed else f"; {len(failed)} failed, first: " + "; ".join(c[0][:80] for c in failed[:3])))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
