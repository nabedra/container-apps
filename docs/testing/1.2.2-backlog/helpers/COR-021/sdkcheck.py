"""COR-021, the SDK sentence: every `list()` method follows the pages and returns every item.

Run inside the client container of the live cluster (the SDK of the clone is installed there; NCA_ENDPOINT and NCA_API_KEY are set):

    live client m2 python3 - [forced] < sdkcheck.py            # forced: also run with 10 items per page
    live client m2 python3 - noforce < sdkcheck.py

Against each of the 3 controllers, each list method of the SDK is called with no argument and must return the expected number of items,
each with a different `id`. Then the same again with a wrapper around the SDK's own request method that adds `limit=10` to every list
request that has no limit: the real paging loop of the SDK (`Transport.iter_pages`) then fetches 4 pages (1 for the machines) and the
wrapper counts them. Nothing is printed of the key. Exit 1 on any failure.
"""
import json
import os
import re
import sys

from nabedra_container_apps import Cluster
from nabedra_container_apps import _transport

KEY = os.environ["NCA_API_KEY"]
BASE = re.match(r"https://(\d+\.\d+\.\d+)\.", os.environ["NCA_ENDPOINT"]).group(1)
FORCED = "noforce" not in sys.argv[1:]

CALLS = {
    "apps.list": (lambda c: c.apps.list(), 37),
    "machines.list": (lambda c: c.machines.list(), 4),
    "volumes.list": (lambda c: c.volumes.list(), 37),
    "jobs.list": (lambda c: c.jobs.list(), 37),
    "jobs.runs.list": (lambda c: c.jobs.runs.list(), 37),
    "secrets.list": (lambda c: c.secrets.list(), 37),
    "tokens.list": (lambda c: c.tokens.list(), 37),
    "webhooks.list": (lambda c: c.webhooks.list(), 37),
    "apps.pods(pods37)": (lambda c: c.apps.pods("pods37"), 37),
    "apps.history(hist37)": (lambda c: c.apps.history("hist37"), 37),
    "webhooks.deliveries(wh01)": (lambda c: c.webhooks.deliveries("wh01"), 37),
    "certificates.list": (lambda c: c.certificates.list(), 37),
}

pages = {"n": 0, "requests": 0}
_orig = _transport.Transport.request


def forcing(self, method, path, body=None, *, query=None, **kw):
    # Only the list requests of the paging loop pass a list of pairs as `query`; add the page size 10 to them.
    if method == "GET" and isinstance(query, list) and not any(k == "limit" for k, _ in query):
        query = list(query) + [("limit", 10)]
        pages["requests"] += 1
    return _orig(self, method, path, body, query=query, **kw)


def run(machine, forced):
    c = Cluster(f"https://{BASE}.1{machine[1:]}:7400", api_key=KEY)
    out = {}
    for name, (call, expect) in CALLS.items():
        pages["requests"] = 0
        items = call(c)
        ids = [str(i.id) for i in items]
        out[name] = {"items": len(items), "unique_ids": len(set(ids)), "expected": expect,
                     "ok": len(items) == expect and len(set(ids)) == len(ids), "paged_requests": pages["requests"]}
    c.close()
    return out


def main():
    results, fails = {}, []
    for forced in ([False, True] if FORCED else [False]):
        _transport.Transport.request = forcing if forced else _orig
        for m in ("m1", "m2", "m4"):
            r = run(m, forced)
            key = f"{'forced-limit-10' if forced else 'default'}:{m}"
            results[key] = r
            for name, v in r.items():
                if not v["ok"]:
                    fails.append(f"{key} {name}: {v['items']} items ({v['unique_ids']} unique), expected {v['expected']}")
                if forced and v["paged_requests"] != -(-v["expected"] // 10):
                    fails.append(f"{key} {name}: {v['paged_requests']} page requests, expected {-(-v['expected'] // 10)}")
    _transport.Transport.request = _orig
    print(json.dumps({"results": results, "failures": fails}, indent=1))
    sys.exit(1 if fails else 0)


main()
