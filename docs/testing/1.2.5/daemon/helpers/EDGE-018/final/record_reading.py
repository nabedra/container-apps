#!/usr/bin/env python3
"""EDGE-018, beside the committed analyze.py (EXPECTED.md, reading 3): judge "DNS returns no address record"
by the record's words on the raw.json that collect.py wrote.

Usage: record_reading.py OUT_DIR      (exit 1 when a lookup holds an address or was not answered)
"""
import json
import os
import sys

RAW = json.load(open(os.path.join(sys.argv[1], "raw.json")))


def answered(d):
    """The resolver gave a DNS answer about the name: NXDOMAIN, or success (with or without an address).
    A timeout, SERVFAIL or a refusal is none."""
    out = d["stdout"]
    return "NXDOMAIN" in out or "No answer" in out or d["rc"] == 0


def show(d):
    lines = [line for line in d["stdout"].splitlines() if line.strip()]
    return f"{d['name']} {d['type']}: rc {d['rc']}, addresses {d['addresses']}, last line {lines[-1] if lines else ''!r}"


zero = RAW["stages"]["zero"]["dns"]
bad = [d for d in zero if d["addresses"] or not answered(d)]
for d in zero:
    print(("ok  " if d not in bad else "BAD ") + show(d))
ok = len(zero) == 6 and not bad
print(("PASS" if ok else "FAIL") + f" record reading: {len(zero) - len(bad)} of {len(zero)} lookups at zero pods "
      "were answered and hold no address")
print("not judged, the fresh app asked from the calling pod (no connection to it):")
for d in RAW["fresh"]["dns"]:
    print("    " + show(d))
sys.exit(0 if ok else 1)
