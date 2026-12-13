#!/usr/bin/env python3
"""Read JSON on stdin, write it to stdout with every secret-bearing value replaced.

Join tokens ("token", "value"), bootstrap scripts, API keys and bearers never reach the evidence.
"""
import json
import sys

SECRET_KEYS = {"token", "value", "bootstrap", "api_key", "bearer", "key", "secret", "password"}


def clean(node):
    if isinstance(node, dict):
        return {k: ("[redacted]" if k in SECRET_KEYS and node[k] not in (None, False) else clean(v))
                for k, v in node.items()}
    if isinstance(node, list):
        return [clean(v) for v in node]
    return node


raw = sys.stdin.read()
try:
    data = json.loads(raw)
except ValueError:
    # Not JSON (an error text): keep it unless it looks like a token.
    sys.stdout.write("[non-JSON output withheld]\n" if "ncaj_" in raw or "nca_v1" in raw else raw)
    sys.exit(0)
print(json.dumps(clean(data), indent=2, sort_keys=True))
