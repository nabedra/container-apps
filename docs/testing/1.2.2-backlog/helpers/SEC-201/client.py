#!/usr/bin/env python3
"""SEC-201, SDK part: run inside the client container of the fixture (Python 3.11, the SDK of the clone at /sdk/src).

    NCA_API_KEY=... python3 - '<json spec>' < client.py

The spec is {"cases": [{"name", "endpoint", "expect": "ok"|"fail", "n"}], "key_id": "<cluster id of the key>"}.
For each case it makes n attempts; every attempt builds a new `Cluster(endpoint, api_key=key)` (a new TLS connection)
and calls `status()`. It prints one JSON line per case:

  ok case    ok (attempts that returned), ids_equal_key (returned id == key_id), outcomes (distinct), wire_counts
  fail case  fail (attempts that raised), outcomes (distinct "<class>"), reasons (distinct text after
             "TLS verification of <endpoint> failed: "), wire_counts (distinct numbers of HTTP request lines written
             to a TLS socket before the error; 0 means the refusal was at the handshake)

Nothing prints the key. The expectations are in check.py.
"""

import json
import os
import ssl
import sys

import nabedra_container_apps as nca

WIRE = []
_METHODS = (b"GET ", b"POST ", b"PUT ", b"DELETE ", b"PATCH ", b"HEAD ")
_send = ssl.SSLSocket.send


def _wrapped(self, data, flags=0):
    head = bytes(memoryview(data)[:16])
    if head.startswith(_METHODS):
        WIRE.append(1)
    return _send(self, data, flags)


ssl.SSLSocket.send = _wrapped


def attempt(endpoint, key, key_id):
    del WIRE[:]
    cluster = nca.Cluster(endpoint, api_key=key, timeout="10s")
    try:
        status = cluster.status()
        return {"outcome": "ok", "id_equal": status.id == key_id, "wire": len(WIRE), "reason": None}
    except Exception as exc:  # noqa: BLE001
        text = str(exc)
        marker = f"TLS verification of {endpoint} failed: "
        reason = text[len(marker):] if text.startswith(marker) else f"UNEXPECTED: {text}"
        return {"outcome": type(exc).__name__, "id_equal": False, "wire": len(WIRE), "reason": reason}
    finally:
        cluster.close()


def main():
    spec = json.loads(sys.argv[1])
    key = os.environ["NCA_API_KEY"]
    for case in spec["cases"]:
        rows = [attempt(case["endpoint"], key, spec["key_id"]) for _ in range(case["n"])]
        out = {
            "case": case["name"],
            "endpoint": case["endpoint"],
            "n": case["n"],
            "ok": sum(r["outcome"] == "ok" for r in rows),
            "fail": sum(r["outcome"] != "ok" for r in rows),
            "ids_equal_key": sum(r["id_equal"] for r in rows),
            "outcomes": sorted({r["outcome"] for r in rows}),
            "wire_counts": sorted({r["wire"] for r in rows}),
            "reasons": sorted({r["reason"] for r in rows if r["reason"]}),
            "sdk": nca.__file__,
        }
        print(json.dumps(out, sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
