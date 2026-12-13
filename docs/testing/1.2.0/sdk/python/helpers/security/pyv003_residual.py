#!/usr/bin/env python3
"""PYV-003 supplementary scan: write-value text and credential text left in the captures of a
pyv003_live.py run, counted by context. It reads the raw capture file the live helper writes
(`OUTPUT_PREFIX.captures.json.gz`, which holds credential material and is never committed) and
prints counts only.

It replaces nothing that the frozen scanner looks for: it is an addition. The frozen
scanner matches the full value and the component of each sentinel in raw, JSON-escaped (ASCII and
Unicode) and percent-encoded form. This one matches the sentinel text itself wherever it occurs, so
it also finds a value that a peer echoed inside a JSON string that was itself escaped (a body
echoed as a quoted string) or in another re-encoding that leaves the `PYV3-<kind>-<hex>` text
readable.

  python3 pyv003_residual.py OUTPUT_PREFIX.captures.json.gz [...]
"""

import collections
import gzip
import json
import re
import sys

WRITE_VALUE = re.compile(r"PYV3-(?:secret-[123]|password-[12]|literal)-[0-9a-f]{32}")
CREDENTIAL = re.compile(r"nca_v1\.[A-Za-z0-9_-]{20,}|ncaj_[A-Za-z0-9_-]{20,}")


def main():
    for path in sys.argv[1:]:
        with gzip.open(path, "rt") as handle:
            rows = json.load(handle)
        writes = collections.Counter()
        credentials = collections.Counter()
        scenarios = collections.Counter()
        for row in rows:
            if WRITE_VALUE.search(row["text"]):
                writes[row["context"]] += 1
                if row["context"] == "echo bundle (write bodies)":
                    scenarios[(row["label"], row["kind"])] += 1
            if CREDENTIAL.search(row["text"]):
                credentials[row["context"]] += 1
        print(json.dumps({
            "file": path.rsplit("/", 1)[-1], "captures": len(rows),
            "write_value_text_by_context": dict(writes),
            "credential_text_by_context": dict(credentials),
            "write_bodies_by_scenario": sorted(f"{label} / {kind}" for label, kind in scenarios),
        }, indent=None))


if __name__ == "__main__":
    main()
