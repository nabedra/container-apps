#!/usr/bin/env python3
"""Verify fixed and wildcard recurrence across real timezone transitions."""

import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import subprocess


def millis(date):
    return int(datetime.fromisoformat(date).timestamp() * 1000)


def emit(**data):
    print(json.dumps(data, sort_keys=True), flush=True)


def check(binary, name, schedule, timezone, start, end, expected):
    response = subprocess.run(
        [binary, schedule, timezone, str(start), str(end)], check=True, capture_output=True, text=True,
    )
    observed = [int(line) for line in response.stdout.splitlines()]
    assert observed == expected, (name, len(observed), len(expected), observed[:4], observed[-4:])
    emit(check=name, schedule=schedule, timezone=timezone, from_inclusive_ms=start, until_exclusive_ms=end,
         count=len(observed), first_ms=observed[0], last_ms=observed[-1],
         ordered_list_sha256=hashlib.sha256(response.stdout.encode()).hexdigest())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("calendar_binary", type=Path)
    args = parser.parse_args()
    binary = args.calendar_binary.resolve()
    for zone, transition in (("Europe/Madrid", "2026-03-29T01:00+00:00"),
                             ("America/New_York", "2026-11-01T06:00+00:00")):
        at = millis(transition)
        start, end = at - 6 * 3_600_000, at + 6 * 3_600_000
        for expression, step in (("* * * * *", 1), ("*/15 * * * *", 15), ("0 * * * *", 60)):
            expected = list(range(start, end, step * 60_000))
            check(binary, "wildcard DST recurrence", expression, zone, start, end, expected)

    for name, spec, zone, start, end, wanted in (
        ("spring gap first valid instant", "30 2 * * *", "Europe/Madrid",
         "2026-03-29T00:00+00:00", "2026-03-29T05:00+00:00", "2026-03-29T01:00+00:00"),
        ("autumn fold first occurrence", "30 1 * * *", "America/New_York",
         "2026-11-01T04:00+00:00", "2026-11-01T09:00+00:00", "2026-11-01T05:30+00:00"),
        ("default UTC", "0 0 * * *", "",
         "2026-11-01T23:00+00:00", "2026-11-02T01:00+00:00", "2026-11-02T00:00+00:00"),
        ("non-hour UTC offset", "0 0 * * *", "Asia/Kathmandu",
         "2026-11-01T17:00+00:00", "2026-11-01T20:00+00:00", "2026-11-01T18:15+00:00"),
        ("leap day", "0 0 29 2 *", "UTC",
         "2027-01-01T00:00+00:00", "2029-01-01T00:00+00:00", "2028-02-29T00:00+00:00"),
        ("epoch anchoring", "5m", "",
         "2026-11-01T17:07+00:00", "2026-11-01T17:13+00:00", "2026-11-01T17:10+00:00"),
    ):
        check(binary, name, spec, zone, millis(start), millis(end), [millis(wanted)])


if __name__ == "__main__":
    main()
