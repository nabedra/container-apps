#!/usr/bin/env python3
"""Searches logs for the credential formats the product uses and lists the hits by file.

  scan_logs.py <out-dir | dir | file>... [--no-info]

An out-dir is scanned under its logs/ folder. Output, one line per file and category:
severity, category, file, hits, the first line numbers, and a sample cut to its first 4 characters
(the value is never printed). `secret` hits make the exit status 1. `info` hits (the throwaway AWS
key id of the handler tests, webhook signatures) are listed unless --no-info.
Formats: see campaign_lib.SECRET_PATTERNS (API keys nca_v1.<meta>.<secret>, join tokens ncaj_..,
bearer tokens nca_tok_.., Authorization headers, NCA_API_KEY=.. and NCA_JOIN_TOKEN=.. assignments,
PEM private keys). The CA fingerprint is not a secret.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import campaign_lib as lib  # noqa: E402


def main() -> None:
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    show_info = "--no-info" not in sys.argv
    if not args:
        sys.exit(__doc__)
    roots, out_dirs = [], []
    for x in args:
        p = Path(x)
        if (p / "results.tsv").exists() or (p / "run.json").exists():
            out_dirs.append(p)
            roots.append(p / "logs")
        else:
            roots.append(p)
    files = []
    for r in roots:
        files += [r] if r.is_file() else sorted(f for f in r.rglob("*") if f.is_file())
    rows, n_secret = [], 0
    for f in files:
        hits: dict[tuple, list] = {}
        try:
            with open(f, "r", encoding="utf-8", errors="replace") as fh:
                for no, line in enumerate(fh, 1):
                    for cat, sev, s, e in lib.find_secrets(line):
                        hits.setdefault((sev, cat), []).append((no, line[s:s + 4]))
        except OSError:
            continue
        for (sev, cat), lst in sorted(hits.items()):
            if sev == "info" and not show_info:
                continue
            n_secret += len(lst) if sev == "secret" else 0
            rows.append([sev, cat, str(f), str(len(lst)), ",".join(str(n) for n, _ in lst[:5]), lst[0][1] + "..."])
    head = ["severity", "category", "file", "hits", "first_lines", "sample"]
    print("\t".join(head))
    for r in rows:
        print("\t".join(r))
    print(f"# scanned {len(files)} files; secret hits: {n_secret}; files with hits: {len({r[2] for r in rows})}", file=sys.stderr)
    for d in out_dirs:
        lib.write_tsv_atomic(d / "scan-logs.tsv", head, rows)
    sys.exit(1 if n_secret else 0)


if __name__ == "__main__":
    main()
