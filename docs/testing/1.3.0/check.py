"""Validate the 1.3.0 rubric freeze and evidence ledger without changing them."""
import argparse
import csv
import hashlib
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parent
HEADER = ["id", "type", "functionality", "name", "specification", "pass_criteria"]
COUNTS = {"daemon": 25, "sdk/python": 1, "sdk/typescript": 1}
STATES = {"PENDING", "PARTIAL_PASS", "BLOCKED", "FAIL", "PASS"}


def digest(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def validate(release):
    files = sorted(ROOT.glob("**/rubrics/*.csv"))
    locked = (ROOT / "RUBRIC-FREEZE.sha256").read_text(encoding="utf-8").splitlines()
    current = [f"{digest(p)}  {p.relative_to(ROOT).as_posix()}" for p in files]
    if current != locked:
        for line in sorted(set(current) ^ set(locked)):
            print("Freeze mismatch", line, file=sys.stderr)
        raise ValueError("rubric files, hashes or membership changed")
    ids = set()
    for component, count in COUNTS.items():
        base = ROOT / component
        cases = {}
        for path in sorted((base / "rubrics").glob("*.csv")):
            with path.open(encoding="utf-8", newline="") as stream:
                reader = csv.reader(stream, strict=True)
                if next(reader, None) != HEADER:
                    raise ValueError(f"{path} has an invalid header")
                for row in reader:
                    if len(row) != 6 or not all(field.strip() for field in row):
                        raise ValueError(f"{path} invalid record at line {reader.line_num}")
                    key, kind = row[:2]
                    if not re.fullmatch(r"[A-Z]+-\d{3}", key) or key in ids:
                        raise ValueError(f"invalid or duplicate ID {key}")
                    if kind not in {"use-case", "invariant", "liveness"}:
                        raise ValueError(f"invalid type for {key}")
                    ids.add(key)
                    cases[key] = (path.stem, row[3], kind)
        if len(cases) != count:
            raise ValueError(f"{component} requires {count} records")
        states = {}
        for line in (base / "STATUS.md").read_text(encoding="utf-8").splitlines():
            if not re.match(r"^\|\s*[A-Z]+-\d+", line):
                continue
            key, name, kind, status, note = (s.strip() for s in line.strip("|").split("|"))
            if key not in cases or key in states or status not in STATES or not note:
                raise ValueError(f"invalid status row {line}")
            category, expected_name, expected_kind = cases[key]
            if (name, kind) != (expected_name, expected_kind):
                raise ValueError(f"name or kind mismatch for {key}")
            if status != "PENDING":
                relative = f"evidence/{category}/{key}.md"
                path = base / relative
                if f"({relative})" not in note or not path.is_file() or not path.read_text(encoding="utf-8").strip():
                    raise ValueError(f"{key} needs a linked, nonempty evidence note")
            states[key] = status
        if cases.keys() != states.keys():
            raise ValueError(f"missing verdicts for {cases.keys() - states.keys()}")
        passed = sum(s == "PASS" for s in states.values())
        print(f"{component}: {passed}/{count} PASS")
        if release and passed != count:
            yield from (k for k, s in states.items() if s != "PASS")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", action="store_true", help="also require all passes")
    try:
        outstanding = list(validate(parser.parse_args().release))
    except (OSError, ValueError, csv.Error) as exc:
        sys.exit(f"Invalid 1.3.0 review: {exc}")
    if outstanding:
        sys.exit("Release blocked by " + ", ".join(sorted(outstanding)))
    print("Freeze and status checks passed.")
