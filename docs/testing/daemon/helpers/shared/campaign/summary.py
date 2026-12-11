#!/usr/bin/env python3
"""Prints the summary of a campaign out-dir: totals per suite and result, the failed and timed-out
tests with their logs, the twenty slowest tests, the ignored tests by reason, and the tests with
no row. Uses the last attempt of each test, setting and interpreter (the first attempts of the
tests that needed a rerun are counted separately).

  summary.py <out-dir>
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_lib as lib  # noqa: E402

ORDER = ["pass", "fail", "timeout", "ignored", "skipped", "expected-failure", "unexpected-success", "not-run"]


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    out = Path(sys.argv[1]).resolve()
    rows = lib.read_rows(out)
    run = json.loads((out / "run.json").read_text()) if (out / "run.json").exists() else {}
    print(f"Campaign summary of {out}")
    print(f"commit {run.get('commit', '?')}, created {run.get('created', '?')}, rows {len(rows)}")
    m = run.get("machine", {})
    print(f"machine: {m.get('cpus', '?')} CPUs, {m.get('memory_gib', '?')} GiB; rustc: {run.get('rustc', '?')}; cargo: {run.get('cargo', '?')}")
    for r in run.get("runs", []):
        print(f"  run: {r.get('suite')} {r.get('kind', '')} full={r.get('full', '-')} lanes={r.get('lanes', '-')} {r.get('started', '')} -> "
              f"{r.get('finished', 'NOT FINISHED')} counts={r.get('counts', '')}")
    last: dict[tuple, dict] = {}
    first: dict[tuple, dict] = {}
    for r in rows:
        k = lib.key_of(r)
        if k not in last or int(r["attempt"]) >= int(last[k]["attempt"]):
            last[k] = r
        if k not in first or int(r["attempt"]) < int(first[k]["attempt"]):
            first[k] = r
    suites = sorted({k[0] for k in last})

    print("\n== Totals per suite and result (last attempt) ==")
    present = [x for x in ORDER if any(r["result"] == x for r in last.values())]
    print("suite".ljust(9) + "".join(x.rjust(19) for x in present) + "total".rjust(8))
    for s in suites:
        c = Counter(r["result"] for k, r in last.items() if k[0] == s)
        print(s.ljust(9) + "".join(str(c.get(x, 0)).rjust(19) for x in present) + str(sum(c.values())).rjust(8))
    again = [k for k, r in last.items() if int(r["attempt"]) >= 2]
    if again:
        print(f"\ntests that needed attempt 2: {len(again)}; first attempt -> last attempt: " +
              ", ".join(f"{a} -> {b} x{n}" for (a, b), n in Counter((first[k]["result"], last[k]["result"]) for k in again).items()))
    fulls = Counter((k[0], k[3]) for k in last)
    print("rows by suite and full flag: " + ", ".join(f"{s} full={f}: {n}" for (s, f), n in sorted(fulls.items())))

    print("\n== Failed and timed-out tests (last attempt) ==")
    bad = [r for r in last.values() if r["result"] in lib.FAILED]
    if not bad:
        print("none")
    for r in sorted(bad, key=lambda r: (r["suite"], r["file"], r["test"])):
        v = f" [{r['variant']}]" if r.get("variant") else ""
        secs = f"{r['seconds']}s" if r["seconds"] else "-"
        print(f"{r['result'].upper():8} {r['suite']} {r['file']}::{r['test']}{v} full={r['full']} attempt {r['attempt']} {secs}\n"
              f"         log {r['log']}  {r['reason']}")

    print("\n== Unexpected successes (marked expectedFailure, but passed; unittest counts them as a failed run) ==")
    unexp = [r for r in last.values() if r["result"] == "unexpected-success"]
    if not unexp:
        print("none")
    for r in sorted(unexp, key=lambda r: (r["file"], r["test"])):
        print(f"{r['suite']} {r['file']}::{r['test']} [{r.get('variant', '')}] log {r['log']}")

    print("\n== Twenty slowest tests ==")
    timed = [r for r in last.values() if r["seconds"] not in ("", None) and r["result"] not in ("ignored",)]
    for r in sorted(timed, key=lambda r: -float(r["seconds"]))[:20]:
        v = f" [{r['variant']}]" if r.get("variant") else ""
        print(f"{float(r['seconds']):10.1f}s  {r['result']:8} {r['suite']} {r['file']}::{r['test']}{v} full={r['full']}")

    for title, res in (("Ignored tests by reason", "ignored"), ("Skipped tests by reason", "skipped"),
                       ("Expected failures by reason", "expected-failure")):
        print(f"\n== {title} ==")
        g: dict[str, list] = defaultdict(list)
        for k, r in last.items():
            if r["result"] == res:
                g[r["reason"]].append(r)
        if not g:
            print("none")
        for reason, lst in sorted(g.items(), key=lambda kv: -len(kv[1])):
            names = sorted({f"{r['file']}::{r['test']}" for r in lst})
            print(f"{len(names):4}  {reason}\n        " + ", ".join(names[:6]) + (f", ... (+{len(names) - 6})" if len(names) > 6 else ""))

    planned = set()
    for plan in sorted(out.glob("plan-*.tsv")):
        planned |= {(r["suite"], r["file"], r["test"]) for r in lib.read_tsv(plan)}
    have = {(k[0], k[1], k[2]) for k in last}
    missing = sorted(planned - have)
    print(f"\n== Planned tests with no row (not run) ==\n{len(missing)}" + ("" if len(missing) > 15 else ": " + ", ".join(f"{s} {f}::{t}" for s, f, t in missing)))
    live = lib.read_tsv(out / "live.tsv")
    if live:
        c = Counter((r["script"], r["result"]) for r in live)
        print("\n== Live lines ==\n" + ", ".join(f"{s} {res}: {n}" for (s, res), n in sorted(c.items())))


if __name__ == "__main__":
    main()
