#!/usr/bin/env python3
"""Turns the PASS / FAIL / NOTE lines of live script logs into rows of the index.

  import_live.py --out DIR [--repo DIR] [--commit SHA] LOG...

The live scripts (scripts/live/*.sh) print `PASS <record> <what was seen>`, `FAIL <record> <what
was seen>` and `NOTE <record> <what is not checked here>`; run.sh prints `STEP <n> <name>: PASS|FAIL
<detail>`. The same lines with an `HH:MM:SS ` prefix are in the scripts' own .log files.

Each log is copied to <out>/logs/live/ with every credential-shaped string replaced by
[REDACTED:<category>] (campaign_lib.SECRET_PATTERNS). Rows: <out>/live.tsv (record, criterion,
script, step, result, measured, log, line, commit, source) and, for PASS and FAIL lines, one
results.tsv row (suite live, file = the script, test = <record>@L<line>, variant = the log's name).
A log with the same content is imported once.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_lib as lib  # noqa: E402

VERDICT = re.compile(r"^(?:\d\d:\d\d:\d\d )?(PASS|FAIL|NOTE) ([A-Z]+-\d+) (.*)$")
STEP = re.compile(r"^(?:\d\d:\d\d:\d\d )?STEP (\S+) ([^:]*): (PASS|FAIL) ?(.*)$")
DONE = re.compile(r"^(?:\d\d:\d\d:\d\d )?DONE .*?\blog (\S+)")
STEPMARK = re.compile(r"^(?:\d\d:\d\d:\d\d )?--- step (\S+)")
MEASURE = re.compile(r"\(limit [^)]*\)|\(want [^)]*\)|\b\d+(?:[.,]\d+)?\s?(?:ms|s|min|%|MiB|GiB|KiB|MB|GB)\b|\b\d+ of \d+\b")
LIVE_HEADER = ["record", "criterion", "script", "step", "result", "measured", "log", "line", "commit", "source"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True)
    ap.add_argument("--repo", default=str(lib.REPO))
    ap.add_argument("--commit", default="unknown", help="the commit the live run was made on (a log does not say)")
    ap.add_argument("logs", nargs="+")
    a = ap.parse_args()
    out = Path(a.out).resolve()
    imports = out / "live-imports.tsv"
    known = {r["sha256"] for r in lib.read_tsv(imports)}
    if a.commit == "unknown":
        print("import_live: WARNING: no --commit given; the rows say commit 'unknown'", file=sys.stderr)
    total = {"pass": 0, "fail": 0, "note": 0}
    for src in a.logs:
        p = Path(src)
        raw = p.read_bytes()
        sha = hashlib.sha256(raw).hexdigest()
        if sha in known:
            print(f"skipped (same content already imported): {src}")
            continue
        text = raw.decode("utf-8", "replace")
        red_lines, redactions = [], 0
        for ln in text.splitlines():
            r, n = lib.redact_line(ln)
            red_lines.append(r)
            redactions += n
        name = p.name
        dest = out / "logs" / "live" / name
        if dest.exists():
            name = f"{p.stem}-{sha[:8]}{p.suffix}"
            dest = out / "logs" / "live" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text("\n".join(red_lines) + "\n", encoding="utf-8")
        rel = f"logs/live/{name}"
        script = ""
        for ln in red_lines:
            m = DONE.match(ln)
            if m:
                script = Path(m.group(1)).stem + ".sh"
        has_step = any(STEP.match(l) for l in red_lines)
        if not script:
            script = "run.sh" if has_step else p.stem + ".sh"
        step, rows = "", []
        for no, ln in enumerate(red_lines, 1):
            sm = STEPMARK.match(ln)
            if sm:
                step = sm.group(1)
                continue
            m = VERDICT.match(ln)
            if m:
                res, rec, rest = m.group(1).lower(), m.group(2), m.group(3)
                rows.append((rec, rest, script, step or rec, res, "; ".join(dict.fromkeys(MEASURE.findall(rest))), no))
                continue
            m = STEP.match(ln)
            if m:
                rows.append(("", f"{m.group(2).strip()}: {m.group(4)}".strip(), script, m.group(1), m.group(3).lower(), "; ".join(dict.fromkeys(MEASURE.findall(m.group(4)))), no))
        with lib.locked(out):
            fresh = not (out / "live.tsv").exists()
            with open(out / "live.tsv", "a", encoding="utf-8") as fh:
                if fresh:
                    fh.write("\t".join(LIVE_HEADER) + "\n")
                for rec, crit, scr, st, res, meas, no in rows:
                    fh.write("\t".join(lib.clean(x, 1500) for x in [rec, crit, scr, st, res, meas, rel, no, a.commit, str(p)]) + "\n")
            fresh_imports = not imports.exists() or imports.stat().st_size == 0
            with open(imports, "a", encoding="utf-8") as fh:
                if fresh_imports:
                    fh.write("sha256\tsource\tcopy\tlines\tverdict_lines\tredactions\tcommit\n")
                fh.write("\t".join([sha, str(p), rel, str(len(red_lines)), str(len(rows)), str(redactions), a.commit]) + "\n")
        for rec, crit, scr, st, res, meas, no in rows:
            total[res] = total.get(res, 0) + 1
            if res in ("pass", "fail"):
                lib.append_row(out, {"suite": "live", "file": scr, "test": f"{rec or 'STEP ' + st}@L{no}", "attempt": 1, "result": res,
                                     "seconds": "", "full": 0, "reason": crit, "log": rel, "commit": a.commit, "variant": Path(name).stem})
        print(f"imported {src}: {len(rows)} lines (script {script}), {redactions} credential-shaped strings redacted -> {rel}")
    print("live lines:", ", ".join(f"{k} {v}" for k, v in total.items()))


if __name__ == "__main__":
    main()
