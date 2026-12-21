#!/usr/bin/env python3
"""PYFT-010: record what a real daemon answers to GET /v3/events?follow=true&cursor=C when C is older
than the oldest retained event. Run inside the client container of a live cluster (the SDK source is
on PYTHONPATH; NCA_ENDPOINT, NCA_API_KEY and NCA_FIXTURE_IMAGE are set), after the daemon trimmed its
log (a daemon built with a short event retention, see the evidence note):

    live client m2 python3 - < record.py > daemon-recording.json

The requests are raw HTTPS (http.client, TLS verified against the key's CA) so that the status, the
headers and the exact body bytes are recorded, not what the SDK makes of them. The key is used in
memory only and never printed. To have a real event line to copy the shape from, one app is deployed
with the SDK while a from-now stream is open. Output: one JSON document on stdout.
"""

import http.client
import json
import os
import re
import sys
import time
from urllib.parse import urlsplit

from nabedra_container_apps import App, Cluster
from nabedra_container_apps._key import ApiKey

key = ApiKey.parse(os.environ["NCA_API_KEY"])
parts = urlsplit(os.environ["NCA_ENDPOINT"])
KEPT = ("content-type", "x-nca-event-cursor", "x-nca-cluster-id", "x-request-id")


def open_get(path, wait):
    conn = http.client.HTTPSConnection(parts.hostname, parts.port, context=key.tls_context(), timeout=wait)
    conn.request("GET", path, headers={"Authorization": f"Bearer {key.bearer()}"})
    resp = conn.getresponse()
    headers = {k: v for k, v in ((k.lower(), v) for k, v in resp.getheaders()) if k in KEPT}
    return conn, resp, {"path": path, "status": resp.status, "reason": resp.reason, "headers": headers}


def read_lines(resp, count, wait):
    lines, end = [], time.monotonic() + wait
    try:
        while len(lines) < count and time.monotonic() < end:
            line = resp.readline()
            if not line:
                break
            if line.strip():
                lines.append(line.decode())
    except (TimeoutError, OSError):
        pass
    return lines


def get(path, lines=0, wait=3.0):
    conn, resp, out = open_get(path, wait)
    if lines and resp.status == 200:
        out["first_stream_lines"] = read_lines(resp, lines, wait)
    else:
        out["body"] = resp.read().decode()
    conn.close()
    return out


doc = {"daemon_version": json.loads(get("/v3/info")["body"]), "taken_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}

# 1. a from-now stream is open while one app is deployed: its first event line is a real event
conn, resp, opened = open_get("/v3/events?follow=true", 12.0)
doc["head_cursor_from_now"] = opened["headers"].get("x-nca-event-cursor")
with Cluster.from_env() as cluster:
    cluster.deploy(App("rec-sample", image=os.environ["NCA_FIXTURE_IMAGE"], port=None))
doc["sample_event_lines"] = read_lines(resp, 1, 10.0)
conn.close()

# 2. the oldest retained event: a cursor 0 probe names it when it is expired, the first page otherwise
page = json.loads(get("/v3/events?limit=3")["body"])
zero = get("/v3/events?follow=true&cursor=0", lines=1, wait=2.0)
if zero["status"] == 410:
    oldest = int(re.search(r"oldest retained event (\d+)", zero["body"]).group(1))
else:
    oldest = page["items"][0]["id"] if page["items"] else 1
doc["oldest_retained_event"] = oldest
doc["first_page_ids"] = [e["id"] for e in page["items"]]

# 3. the answers around the floor
doc["answers"] = []
for cursor in sorted({0, max(oldest - 3, 0), max(oldest - 2, 0), max(oldest - 1, 0), oldest}):
    answer = get(f"/v3/events?follow=true&cursor={cursor}", lines=1, wait=2.0)
    answer["cursor"] = cursor
    doc["answers"].append(answer)
json.dump(doc, sys.stdout, indent=1)
print()
