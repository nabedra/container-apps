#!/usr/bin/env python3
"""Filter: copies stdin to stdout and replaces every secret named in the environment by <redacted>.

    NCA_API_KEY, PYCMP5_SECRETS (names of further variables, comma separated) are read from the environment.
The key's three parts are replaced as well, so that no piece of it is left in a copied log.
"""

import os
import sys

secrets: set[str] = set()
names = ["NCA_API_KEY", *[n for n in os.environ.get("PYCMP5_SECRETS", "").split(",") if n]]
for name in names:
    value = os.environ.get(name, "").strip()
    if value:
        secrets.add(value)
        secrets.update(part for part in value.split(".") if len(part) >= 16)
ordered = sorted(secrets, key=len, reverse=True)
for line in sys.stdin:
    for secret in ordered:
        line = line.replace(secret, "<redacted>")
    sys.stdout.write(line)
    sys.stdout.flush()
