#!/usr/bin/env python3
"""Part A: compares the table of each scripted check run today with the table its evidence note recorded.

Usage: compare.py ASSETS_DIR NEW_DIR   (NEW_DIR = assets/unexercised-changes-2026-12-20/scripted-<tag>)
A row is the same when every column except the ignored ones (times, host-specific values) is equal. Rows are matched by
their key columns; a row on one side only is a difference. Also prints the last PASS/FAIL line of both run logs.
"""
from __future__ import annotations

import csv
import gzip
import io
import re
import sys
from pathlib import Path

ASSETS = Path(sys.argv[1])
NEW = Path(sys.argv[2])

# id: (recorded file, new file, key columns, ignored columns)
TABLES = {
    "PYFT-002": ("PYFT-002/cases.tsv", "PYFT-002/cases.tsv", ["fault", "call", "timeout"], ["elapsed_s", "attempt_starts_s", "problems"]),
    "PYFT-003": ("PYFT-003/cases.tsv", "PYFT-003/cases.tsv", ["group", "kind", "call"], []),
    "PYFT-006": ("PYFT-006/cases.tsv", "PYFT-006/cases.tsv", ["case"], ["elapsed_s"]),
    "PYFT-011": ("PYFT-011/cases.tsv", "PYFT-011/cases.tsv", ["case"], ["elapsed_s", "connects", "carried"]),
    "PYEDGE-007 corpus": ("PYEDGE-007/corpus.tsv", "PYEDGE-007/corpus.tsv", ["key"], []),
    "PYEDGE-007 sizes": ("PYEDGE-007/sizes.tsv", "PYEDGE-007/sizes.tsv", ["entry_bytes"], []),
    "PYEDGE-008": ("PYEDGE-008/scripted/cases.tsv", "PYEDGE-008/cases.tsv", ["family", "call", "params"], []),
    "PYCOR-016": ("PYCOR-016/table.tsv.gz", "PYCOR-016/table.tsv.gz", ["method", "variant", "phase", "mode"], []),
    "PYSEC-009": ("PYSEC-009/cases.tsv+PYSEC-009/rerun-s3/cases.tsv", "PYSEC-009/cases.tsv", ["case"], []),
}
LOGS = {
    "PYFT-002": ("PYFT-002/run.log", "PYFT-002/run.log"),
    "PYFT-003": ("PYFT-003/run.log", "PYFT-003/run.log"),
    "PYFT-006": ("PYFT-006/run.log", "PYFT-006/run.log"),
    "PYFT-011": ("PYFT-011/run.log", "PYFT-011/run.log"),
    "PYEDGE-007": ("PYEDGE-007/run-real.log", "PYEDGE-007/run.log"),
    "PYEDGE-008": ("PYEDGE-008/scripted/run.log", "PYEDGE-008/run.log"),
    "PYCOR-016": ("PYCOR-016/check.log", "PYCOR-016/check.log"),
    "PYSEC-009": ("PYSEC-009/run.log", "PYSEC-009/run.log"),
    "PYSEC-009 rerun of S3": ("PYSEC-009/rerun-s3/run.log", "PYSEC-009/run.log"),
}


def rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    raw = path.read_bytes()
    if path.suffix == ".gz":
        raw = gzip.decompress(raw)
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8", "replace")), delimiter="\t")
    return list(reader.fieldnames or []), list(reader)


def verdict_lines(path: Path) -> list[str]:
    out = []
    for line in path.read_text(errors="replace").splitlines():
        if re.match(r"^(PASS|FAIL|RESULT|exit code|summary:|scripted exit)", line) or line.startswith("PASS:") or "failures of" in line:
            out.append(line.strip()[:200])
    return out[-4:]


def main() -> int:
    differences = 0
    for name, (old_rel, new_rel, key, ignore) in TABLES.items():
        new_path = NEW / new_rel
        if not new_path.exists():
            print(f"{name}: new table missing ({new_path})")
            differences += 1
            continue
        old_cols, old = [], []
        for part in old_rel.split("+"):
            cols_, rows_ = rows(ASSETS / part)
            old_cols = old_cols or cols_
            old += [r for r in rows_ if (r.get(key[0]) not in {x.get(key[0]) for x in old})]
        new_cols, new = rows(new_path)
        cols = [c for c in old_cols if c not in ignore]

        def index(rs: list[dict[str, str]]) -> dict[tuple, list[dict[str, str]]]:
            d: dict[tuple, list[dict[str, str]]] = {}
            for r in rs:
                d.setdefault(tuple(r.get(k, "") for k in key), []).append(r)
            return d

        oi, ni = index(old), index(new)
        only_old = [k for k in oi if k not in ni]
        only_new = [k for k in ni if k not in oi]
        changed = []
        for k in oi:
            if k in ni:
                for a, b in zip(oi[k], ni[k]):
                    delta = {c: (a.get(c, ""), b.get(c, "")) for c in cols if a.get(c, "") != b.get(c, "")}
                    if delta:
                        changed.append((k, delta))
                if len(oi[k]) != len(ni[k]):
                    changed.append((k, {"row count": (len(oi[k]), len(ni[k]))}))
        print(f"{name}: recorded {len(old)} rows, today {len(new)} rows; columns compared {[c for c in cols if c not in key]}; "
              f"only recorded {len(only_old)}, only today {len(only_new)}, changed {len(changed)}")
        for k in only_old[:5]:
            print(f"   only recorded: {k}")
        for k in only_new[:5]:
            print(f"   only today: {k}")
        for k, delta in changed[:8]:
            print(f"   changed {k}: {delta}")
        differences += len(only_old) + len(only_new) + len(changed)
    print()
    for name, (old_rel, new_rel) in LOGS.items():
        for label, path in (("recorded", ASSETS / old_rel), ("today", NEW / new_rel)):
            lines = verdict_lines(path) if path.exists() else ["(missing)"]
            print(f"{name} {label}: " + " | ".join(lines))
    print(f"\ndifferences in tables: {differences}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
