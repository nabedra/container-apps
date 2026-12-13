#!/usr/bin/env python3
"""Check the rubric CSVs and the blocker lists of docs/testing/BETA-BLOCKERS.md.

Checks, for every file under docs/testing/daemon/rubrics and docs/testing/sdk/python/rubrics:
  - the file parses as CSV and has the header id,type,functionality,name,specification,pass_criteria;
  - every row has 6 cells and no cell is empty;
  - ids are unique inside the daemon set and inside the SDK set (and across both);
  - every id in the "1.1.0 public beta" blocker lists of BETA-BLOCKERS.md exists in its set;
  - the stated totals ("Totals: N daemon records and M SDK records") and every "(N ids" count
    equal the number of distinct ids that are actually listed;
  - no retired id (RETIRED-1.1.0.md of either set) is still a record or a blocker.

With --frozen it also checks the 1.1 rubric freeze (DECISIONS 77): the SHA-256 of every file
in the two original rubric roots must equal its line in docs/testing/RUBRIC-FREEZE.sha256, and no such
file may be added or removed. A difference is reported with the file's name. The lock lists the
files of the merged tree at the commit that froze the rubric; it is changed only by the
orchestrator, together with the record it changes.

Usage: python3 check_rubrics.py [--frozen] [repo-root]    Exit status 0 when every check passes.
"""
import csv
import glob
import hashlib
import os
import re
import sys

HEADER = ["id", "type", "functionality", "name", "specification", "pass_criteria"]
ID = r"[A-Z]+-\d+"
FREEZE = "docs/testing/RUBRIC-FREEZE.sha256"
RUBRIC_GLOBS = ("docs/testing/daemon/rubrics/*.csv", "docs/testing/sdk/python/rubrics/*.csv")


def repo_root(args):
    if args:
        return args[0]
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.abspath(os.path.join(here, "..", "..", "..", "..", ".."))


def sha256_of(path):
    with open(path, "rb") as fh:
        # Hash repository line endings even on a core.autocrlf checkout.
        return hashlib.sha256(fh.read().replace(b"\r\n", b"\n")).hexdigest()


def check_frozen(errors):
    """Compare every rubric CSV with the lock (paths relative to the current directory)."""
    if not os.path.exists(FREEZE):
        errors.append(f"{FREEZE}: the lock file is missing")
        return 0
    lock = {}
    with open(FREEZE, encoding="utf-8") as fh:
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            m = re.fullmatch(r"([0-9a-f]{64})  (\S.*)\n?", line)
            if not m:
                errors.append(f"{FREEZE} line {n}: not '<sha256>  <path>'")
                continue
            if m.group(2) in lock:
                errors.append(f"{FREEZE} line {n}: {m.group(2)} is listed twice")
            lock[m.group(2)] = m.group(1)
    actual = {f.replace(os.sep, "/") for pattern in RUBRIC_GLOBS for f in glob.glob(pattern)}
    for f in sorted(actual - set(lock)):
        errors.append(f"FROZEN: {f} is not in {FREEZE} (a rubric file was added)")
    for f in sorted(set(lock) - actual):
        errors.append(f"FROZEN: {f} is in {FREEZE} but missing (a rubric file was removed)")
    for f in sorted(actual & set(lock)):
        now = sha256_of(f)
        if now != lock[f]:
            errors.append(f"FROZEN: {f} differs from the lock (locked {lock[f][:12]}, now {now[:12]})")
    return len(lock)


def load_set(files, errors):
    ids = {}
    for f in sorted(files):
        name = os.path.relpath(f)
        with open(f, newline="", encoding="utf-8") as fh:
            rows = list(csv.reader(fh))
        if not rows or rows[0] != HEADER:
            errors.append(f"{name}: header is not {','.join(HEADER)}")
            continue
        for n, row in enumerate(rows[1:], 2):
            if len(row) != 6:
                errors.append(f"{name} row {n}: {len(row)} cells instead of 6")
                continue
            for h, cell in zip(HEADER, row):
                if not cell.strip():
                    errors.append(f"{name} {row[0]}: empty {h}")
            if not re.fullmatch(ID, row[0]):
                errors.append(f"{name} row {n}: bad id {row[0]!r}")
            if row[0] in ids:
                errors.append(f"{name}: duplicate id {row[0]} (also in {ids[row[0]]})")
            ids[row[0]] = os.path.basename(f)
    return ids


def retired_ids(path):
    out = set()
    if os.path.exists(path):
        for line in open(path, encoding="utf-8"):
            m = re.match(rf"\|\s*({ID})\s*\|", line)
            if m:
                out.add(m.group(1))
    return out


def blocker_lists(md):
    """Return {'daemon': [(label, ids)], 'sdk': [(label, ids)], 'totals': (d, s)}."""
    start = md.index("## 1.1.0 public beta")
    end = md.index("\n## ", start + 5)
    sec = md[start:end]
    totals = re.search(r"Totals: (\d+) daemon records and (\d+) SDK records", sec)
    d0 = sec.index("### Daemon blockers")
    s0 = sec.index("### Python SDK blockers")
    s1 = sec.index("### Defects of the published 1.0.0")
    result = {"daemon": [], "sdk": [], "totals": tuple(int(x) for x in totals.groups())}
    for key, text in (("daemon", sec[d0:s0]), ("sdk", sec[s0:s1])):
        label, ids, stated = None, [], None
        for line in text.splitlines():
            if re.fullmatch(rf"\s*({ID})(,\s*({ID}))*,?\s*", line):
                ids += re.findall(ID, line)
            elif line.strip():
                if label is not None:
                    result[key].append((label, stated, ids))
                m = re.search(r"\((\d+) ids", line)
                label, stated, ids = line.strip()[:60], (int(m.group(1)) if m else None), []
                if line.startswith("- ") or line.startswith("Records of the 1.0.0"):
                    label = None
        if label is not None:
            result[key].append((label, stated, ids))
    return result


def main(argv):
    flags = [a for a in argv[1:] if a.startswith("--")]
    args = [a for a in argv[1:] if not a.startswith("--")]
    unknown = [a for a in flags if a != "--frozen"]
    if unknown or len(args) > 1:
        print(__doc__)
        print("unknown argument:", " ".join(unknown + args[1:]))
        return 2
    frozen = "--frozen" in flags
    root = repo_root(args)
    os.chdir(root)
    errors = []
    daemon = load_set(glob.glob("docs/testing/daemon/rubrics/*.csv"), errors)
    sdk = load_set(glob.glob("docs/testing/sdk/python/rubrics/*.csv"), errors)
    for i in sorted(set(daemon) & set(sdk)):
        errors.append(f"id {i} is in both the daemon and the SDK set")
    print(f"daemon records: {len(daemon)}; SDK records: {len(sdk)}")

    retired = retired_ids("docs/testing/daemon/RETIRED-1.1.0.md") | retired_ids("docs/testing/sdk/python/RETIRED-1.1.0.md")
    for i in sorted(retired & (set(daemon) | set(sdk))):
        errors.append(f"retired id {i} is still a record")

    md = open("docs/testing/BETA-BLOCKERS.md", encoding="utf-8").read()
    lists = blocker_lists(md)
    counts = {}
    for key, known in (("daemon", daemon), ("sdk", sdk)):
        seen = []
        for label, stated, ids in lists[key]:
            if stated is not None and stated != len(ids):
                errors.append(f"{key} list '{label}': says {stated} ids, lists {len(ids)}")
            seen += ids
        for i in seen:
            if i not in known:
                errors.append(f"{key} blocker {i} is not a record of the {key} rubric")
            if i in retired:
                errors.append(f"{key} blocker {i} is retired")
        dup = sorted({i for i in seen if seen.count(i) > 1})
        for i in dup:
            errors.append(f"{key} blocker {i} is listed twice")
        counts[key] = len(set(seen))
    print(f"blockers: {counts['daemon']} daemon, {counts['sdk']} SDK; BETA-BLOCKERS says {lists['totals'][0]} and {lists['totals'][1]}")
    if (counts["daemon"], counts["sdk"]) != lists["totals"]:
        errors.append(f"totals say {lists['totals']}, the lists hold {(counts['daemon'], counts['sdk'])}")

    if frozen:
        locked = check_frozen(errors)
        print(f"frozen: {locked} rubric files in {FREEZE}")

    for e in errors:
        print("FAIL:", e)
    print("OK" if not errors else f"{len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
