#!/usr/bin/env python3
"""For every record of the rubric CSVs: the tests that belong to it and their results.

  by_record.py <out-dir> <rubric-dir>... [--repo DIR] [--commit SHA]

Reads <out-dir>/results.tsv, the plans (plan-daemon.tsv, plan-sdk.tsv, plan-handler.tsv: tests
that have no row yet count as "not-run") and live.tsv; reads the test sources of the repository.
Writes <out-dir>/by-record.tsv and <out-dir>/by-record.md (and unattributed.tsv).

A test belongs to a record when
  name   its name starts with the record's id as tests write it (cor217_, ft301_, edge204_,
         pycor_006, pysec_010: lower case, hyphen or underscore optional; a leading test_ is skipped)
  inner  the id appears inside its name between underscores, or
  doc    the id appears in the doc comment, the attributes or the comment lines just above the
         test function (a Python test's docstring counts), or
  class  (Python only, and only for a test that has no match of its own) the id appears in the
         docstring or comment of its class.
The `via` column says which.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_lib as lib  # noqa: E402

NAME_TOKEN = re.compile(r"(?<![a-z0-9])([a-z]{2,7})_?(\d{2,3})(?!\d)")
DOC_TOKEN = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]{2,7})[-_ ]?(\d{2,3})(?!\d)")
SEVERITY = ["fail", "timeout", "unexpected-success", "not-run", "expected-failure", "skipped", "ignored", "pass"]


def source_info(repo: Path, suite: str, file: str, test: str, cache: dict) -> dict:
    """{"doc": text, "class_doc": text} of a test, from its source."""
    if suite == "daemon":
        path = repo / "daemon" / "tests" / f"{file}.rs"
        if (suite, file) not in cache:
            cache[(suite, file)] = lib.scan_rust(path) if path.exists() else {}
        scan = cache[(suite, file)]
        short = test.rsplit("::", 1)[-1]
        e = scan.get(short)
        if e is None:  # tests of the support modules, or of the library itself
            for p in sorted((repo / "daemon" / "tests" / "support").glob("*.rs")):
                if (suite, str(p)) not in cache:
                    cache[(suite, str(p))] = lib.scan_rust(p)
                e = cache[(suite, str(p))].get(short)
                if e:
                    break
        return {"doc": e["above"] if e else "", "class_doc": ""}
    base = repo / ("sdk/python/tests" if suite == "sdk" else "aws-handler/tests")
    path = base / file
    if (suite, file) not in cache:
        cache[(suite, file)] = lib.scan_python(path) if path.exists() else {}
    e = cache[(suite, file)].get(test)
    return {"doc": e["doc"] if e else "", "class_doc": e["class_doc"] if e else ""}


def records_of(test: str, suite: str, info: dict, known: dict[str, str]) -> dict[str, str]:
    """{record id: via} for a test."""
    found: dict[str, str] = {}
    name = test.rsplit("::", 1)[-1].rsplit(".", 1)[-1].lower()
    stem = name[5:] if name.startswith("test_") else (name[4:] if name.startswith("test") and not name.startswith("test_") else name)
    for m in NAME_TOKEN.finditer(name):
        key = f"{m.group(1).upper()}-{m.group(2)}"
        rid = known.get(key)
        if rid and rid not in found:
            at_start = m.start() == 0 or name[: m.start()] in ("test_", "test")
            found[rid] = "name" if at_start else "inner"
    for m in DOC_TOKEN.finditer(info["doc"]):
        rid = known.get(f"{m.group(1).upper()}-{m.group(2)}")
        if rid and rid not in found:
            found[rid] = "doc"
    if not found and info["class_doc"]:
        for m in DOC_TOKEN.finditer(info["class_doc"]):
            rid = known.get(f"{m.group(1).upper()}-{m.group(2)}")
            if rid and rid not in found:
                found[rid] = "class"
    return found


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("out")
    ap.add_argument("rubric_dirs", nargs="+")
    ap.add_argument("--repo", default=str(lib.REPO))
    ap.add_argument("--commit", default="")
    a = ap.parse_args()
    out, repo = Path(a.out).resolve(), Path(a.repo).resolve()
    records = lib.load_rubrics([Path(d) for d in a.rubric_dirs])
    if not records:
        sys.exit("by_record: no rubric record found in " + " ".join(a.rubric_dirs))
    blockers = lib.load_blockers(repo)
    # key "COR-217" -> record id; ids are written with a zero-padded number of the same width
    known = {}
    for r in records:
        m = re.fullmatch(r"([A-Z]+)-(\d+)", r["id"])
        if m:
            known[f"{m.group(1)}-{m.group(2)}"] = r["id"]
    run = json.loads((out / "run.json").read_text()) if (out / "run.json").exists() else {}
    commit = a.commit or run.get("commit", "")

    # ---- the universe of tests: the plans plus every row of results.tsv
    tests: dict[tuple, dict] = {}
    for plan in sorted(out.glob("plan-*.tsv")):
        for r in lib.read_tsv(plan):
            tests.setdefault((r["suite"], r["file"], r["test"]), {"ignored": r.get("ignored") == "1", "reason": r.get("reason", "")})
    rows = [r for r in lib.read_rows(out) if r["suite"] != "live"]
    stale = [r for r in rows if commit and r["commit"].split("+")[0] != commit]
    rows = [r for r in rows if not commit or r["commit"].split("+")[0] == commit]
    by_key: dict[tuple, list[dict]] = defaultdict(list)
    for r in rows:
        by_key[(r["suite"], r["file"], r["test"])].append(r)
        tests.setdefault((r["suite"], r["file"], r["test"]), {"ignored": False, "reason": ""})

    def entries(key) -> list[dict]:
        """One entry per (full, variant): the last attempt, with the first attempt's result."""
        group: dict[tuple, list[dict]] = defaultdict(list)
        for r in by_key.get(key, []):
            group[(r["full"], r.get("variant", ""))].append(r)
        res = []
        for (full, variant), lst in sorted(group.items()):
            lst.sort(key=lambda r: int(r["attempt"]))
            last = lst[-1]
            res.append({"full": full, "variant": variant, "attempt": last["attempt"], "result": last["result"],
                        "first_result": lst[0]["result"], "seconds": last["seconds"], "log": last["log"], "reason": last["reason"]})
        if not res:
            info = tests[key]
            res.append({"full": "", "variant": "", "attempt": "", "result": "ignored" if info["ignored"] else "not-run",
                        "first_result": "", "seconds": "", "log": "", "reason": info["reason"]})
        return res

    # ---- attribute every test to records
    cache: dict = {}
    per_record: dict[str, list[tuple]] = defaultdict(list)  # record -> [(key, via)]
    unattributed = []
    for key in sorted(tests):
        suite, file, test = key
        info = source_info(repo, suite, file, test, cache)
        recs = records_of(test, suite, info, known)
        if not recs:
            unattributed.append(key)
        for rid, via in recs.items():
            per_record[rid].append((key, via))

    # ---- live lines
    live = lib.read_tsv(out / "live.tsv")
    live_by = defaultdict(lambda: {"pass": 0, "fail": 0, "note": 0})
    for r in live:
        if r["record"] in known.values():
            live_by[r["record"]][r["result"]] += 1

    # ---- by-record.tsv
    head = ["record", "suite", "file", "test", "result", "seconds", "log", "full", "attempt", "first_result", "variant", "via"]
    lines = ["\t".join(head)]
    effective: dict[tuple, str] = {}
    for key in tests:
        res = [e["result"] for e in entries(key)]
        effective[key] = min(res, key=lambda x: SEVERITY.index(x) if x in SEVERITY else 0)
    for r in records:
        rid = r["id"]
        if not per_record.get(rid):
            lines.append("\t".join([rid, "", "", "", "no-test", "", "", "", "", "", "", ""]))
            continue
        for key, via in per_record[rid]:
            for e in entries(key):
                lines.append("\t".join(lib.clean(x) for x in [rid, key[0], key[1], key[2], e["result"], e["seconds"], e["log"],
                                                              e["full"], e["attempt"], e["first_result"], e["variant"], via]))
    (out / "by-record.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")

    with open(out / "unattributed.tsv", "w", encoding="utf-8") as fh:
        fh.write("suite\tfile\ttest\tresult\n")
        for key in unattributed:
            fh.write("\t".join([*key, effective[key]]) + "\n")

    # ---- by-record.md
    no_test = [r for r in records if not per_record.get(r["id"])]
    nb = [r for r in no_test if r["id"] in blockers]
    total_b = [r for r in records if r["id"] in blockers]
    md = [f"# Results by rubric record", "",
          f"- commit: `{commit or 'unknown'}`; index: `{out / 'results.tsv'}`; generated by `by_record.py`.",
          f"- records: {len(records)} ({len(total_b)} launch blockers); tests in the index and plans: {len(tests)}.",
          f"- records that no test names: {len(no_test)}, of which launch blockers {len(nb)} and others {len(no_test) - len(nb)}.",
          f"- tests that name no record: {len(unattributed)} (listed in `unattributed.tsv`).",
          ]
    if stale:
        md.append(f"- rows of other commits ignored: {len(stale)}.")
    notrun = sum(1 for k in tests if effective[k] == "not-run")
    md.append(f"- tests with no result row (not run): {notrun} of {len(tests)}.")
    live_commits = sorted({r.get("commit", "") for r in live})
    if live:
        md.append(f"- live lines imported: {len(live)} from commit(s) {', '.join(live_commits)}.")
    md += ["", "Columns: tests per effective result (the worst across settings, interpreters and attempts: fail, timeout, "
           "unexpected-success, not-run, expected-failure, skipped, ignored, pass). Live: PASS and FAIL lines of imported live logs.", "",
           "| Record | Blocker | Pass | Fail | Timeout | Ignored | Skipped | XFail | Not run | Live pass | Live fail | Notes |",
           "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in records:
        rid = r["id"]
        c: dict[str, int] = defaultdict(int)
        notes = []
        for key, via in per_record.get(rid, []):
            c[effective[key]] += 1
            if effective[key] in ("ignored", "expected-failure", "skipped"):
                why = (entries(key)[0]["reason"] or "")[:90].replace("|", "/")
                notes.append(f"{effective[key]} `{key[2].rsplit('::', 1)[-1]}`: {why}")
        if not per_record.get(rid):
            notes.insert(0, "no test names this record")
        lv = live_by.get(rid, {"pass": 0, "fail": 0})
        md.append("| {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} | {} |".format(
            rid, "yes" if rid in blockers else "no", c["pass"], c["fail"], c["timeout"] + c["unexpected-success"], c["ignored"],
            c["skipped"], c["expected-failure"], c["not-run"], lv["pass"], lv["fail"], "; ".join(notes)))
    (out / "by-record.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(f"by_record: {len(records)} records ({len(total_b)} blockers); no test names {len(no_test)} "
          f"(blockers {len(nb)}, others {len(no_test) - len(nb)}); {len(unattributed)} tests name no record -> {out / 'by-record.md'}")


if __name__ == "__main__":
    main()
