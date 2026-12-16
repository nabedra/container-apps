#!/usr/bin/env python3
"""Print one line per CHECK of the run.log files given, and the numbers the evidence note quotes.

    python3 summarize.py DIR [DIR...]      (each DIR holds a run.log written by run.py)
"""
import json
import re
import sys


def load(path):
    rows = []
    for line in open(path):
        m = re.match(r"(\d\d:\d\d:\d\d) (\S+)(?: (.*))?$", line.rstrip("\n"))
        if not m:
            continue
        try:
            data = json.loads(m.group(3)) if m.group(3) else None
        except ValueError:
            data = None
        rows.append((m.group(1), m.group(2), data))
    return rows


def main():
    for d in sys.argv[1:]:
        print("=====", d)
        for t, tag, data in load(d.rstrip("/") + "/run.log"):
            if tag == "CHECK":
                keys = ("first_zero_after_s", "first_closed_after_s", "first_gone_after_boot_cmd_s", "answered_410", "answered_403", "watched_s", "samples",
                        "samples_with_nca_container", "nonzero_count", "max_gap_s", "nonzero_after", "quorum_available", "voter_ids", "bound_s", "stays_zero")
                short = {k: data[k] for k in keys if k in data}
                print(("OK   " if data["ok"] else "FALSE"), data["run"], "|", data["check"][:130], "|", json.dumps(short, default=str)[:300])
            elif tag in ("EXIT_CODES", "REJOIN", "RESUME", "CUT_LIFTED", "CONTROL_REF"):
                print("     ", tag, json.dumps(data, default=str)[:400])


if __name__ == "__main__":
    main()
