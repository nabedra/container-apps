#!/usr/bin/env python3
"""COR-080, outside the judgement: what the `https` field of a route accepts on 1.2.2.

Sends dry-run deploys (`POST /v3/deploy` with `dry_run` true: nothing is committed) of one app with one route whose
`https` is each value below, and prints the status and the error. Also the string shorthand for a route and a route with
no `https` at all. Usage: accepts.py OUT_FILE   (LIVE_PREFIX, LIVE_SUBNET_PREFIX). The admin key is never printed.
"""
import http.client
import json
import os
import ssl
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "shared"))
import live  # noqa: E402

VALUES = [True, False, "internal", "INTERNAL", "Internal", "acme", "true", "false", "yes", "local", 1, 0, None, "", [], {"mode": "internal"}]
IMAGE = f"{live.SUBNET}.29:5000/live/busybox:stable"


def post(body):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=live.ca_pem())
    ctx.check_hostname = False
    c = http.client.HTTPSConnection(live.ip_of("m2"), 7400, context=ctx, timeout=30)
    c.request("POST", "/v3/deploy", json.dumps(body), {"Authorization": f"Bearer {live.api_key()}", "X-NCA-API-Version": "3",
                                                       "Content-Type": "application/json"})
    r = c.getresponse()
    data = r.read()
    c.close()
    try:
        data = json.loads(data)
    except ValueError:
        pass
    return r.status, data


def spec(route):
    return {"kind": "app", "spec": {"id": "probe", "image": IMAGE, "routes": [route]}}


def main():
    lines = []
    cases = [("string shorthand 'x.test'", "x.test")]
    cases += [("object, https omitted", {"domain": "x.test"})]
    cases += [(f"object, https={json.dumps(v)}", {"domain": "x.test", "https": v}) for v in VALUES]
    for label, route in cases:
        status, data = post({"resources": [spec(route)], "dry_run": True})
        err = data.get("error") if isinstance(data, dict) else data
        if status == 200 and isinstance(data, dict):
            # the preview's own account of the route, when it has one
            seen = json.dumps(data.get("changes", data))[:200]
            lines.append(f"{label}: {status} accepted | {seen}")
        else:
            lines.append(f"{label}: {status} | {json.dumps(err)[:300]}")
    out = "\n".join(lines)
    print(out)
    open(sys.argv[1], "w").write(out + "\n")


main()
