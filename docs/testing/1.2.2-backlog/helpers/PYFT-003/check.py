#!/usr/bin/env python3
"""PYFT-003: resends of a write keep its key (Python SDK, 1.2.2).

    python3 check.py [--out DIR] [--parts rows,probe,writes,reads,leader,entropy,exhaust,watch]

SDK under test: $NCA_SDK_SRC, default sdk/python/src of this clone. Endpoint: shared/endpoint.py.

The rows come from ``docs/api/v2.md`` section 11, read by a parser (every table row with a Kind column:
``read``, ``W`` or ``N``). Each row is mapped by hand (MAP below) to a call of the 1.2.2 SDK with the names of the
reading table of the backlog README, or to a reason why it cannot be exercised. The check fails when the parser
finds a row the map does not know, or the map names a row the document does not have.

Fault script per call (``FAULTS``): the connection is closed after the request was read, then ``504
unknown_outcome``, then ``503 unavailable``, then success. The success answer and the warm-up answers say
``Connection: close`` so every attempt starts on a connection of its own (a kept-alive connection that dies
before an answer byte is resent for free, which would hide the closed attempt).

  writes   (W and N rows)  every request of a call carries one Idempotency-Key, the same on all attempts of the
                           call; two calls with identical arguments, and all calls of the run, never share a key;
                           the two requests of a two-step token issue each have their own key
  reads    (read rows)     none of the requests carries an Idempotency-Key header, whatever the attempt
  leader   a connection loss followed by a reconnect to a second endpoint (a name that resolves to another
           controller), and a redirect answer: the key is kept, or nothing is sent anywhere else
  entropy  the keys of 1,000 calls are all different
  exhaust  retries run out (closed / 504 / 503 on every attempt): the keys are in no result, repr, str, args,
           attribute, __cause__ or __context__ of the exception, and in no result of the successful calls
  watch    GET /v3/events through the sync ``for`` and through ``async for``
"""

from __future__ import annotations

import argparse
import asyncio
import gzip
import hashlib
import http
import json
import re
import socket
import sys
import traceback
from collections.abc import Mapping
import time
from datetime import date
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "shared"))
from endpoint import CLUSTER_ID, Endpoint, error, ok, raw, stream, use_sdk  # noqa: E402

nca = use_sdk()
errors = nca.errors
ROOT = Path(__file__).resolve().parents[5]
KEY_HEADER = "idempotency-key"
FAILURES: list[str] = []
NOTES: list[str] = []
LOG_ROWS: list[dict] = []  # every request of the run, headers redacted for Authorization
CASE_ROWS: list[tuple] = []


def fail(where, why):
    FAILURES.append(f"{where}: {why}")
    print(f"FAIL {where}: {why}", flush=True)


def note(text):
    NOTES.append(text)
    print(f"NOTE {text}", flush=True)


# -- the rows of the document ----------------------------------------------------------------------------------
def parse_rows():
    text = (ROOT / "docs" / "api" / "v2.md").read_text(encoding="utf-8")
    start = text.index("\n## 11. Endpoints")
    end = text.index("\n## 12. Events")
    section, kind_col, rows = None, None, []
    for line in text[start:end].splitlines():
        if line.startswith("### "):
            section, kind_col = line[4:].split(" ", 1)[0], None
            continue
        if not line.startswith("|") or line.startswith("|---"):
            continue
        cells = [c.strip() for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]
        if cells[0].startswith("Method"):
            kind_col = cells.index("Kind") if "Kind" in cells else None
            continue
        rid = cells[0].strip("`")
        kind = cells[kind_col] if kind_col is not None else "local"
        rows.append({"id": rid, "section": section, "sdk": cells[1], "kind": kind})
    return rows


# -- answers ---------------------------------------------------------------------------------------------------
def closing(body, ep, status=200):
    data = json.dumps(body).encode()
    head = (f"HTTP/1.1 {status} {http.HTTPStatus(status).phrase}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\nConnection: close\r\n"
            f"X-NCA-Cluster-Id: {ep.cluster_id}\r\nX-Request-Id: req_script_ok\r\n\r\n").encode()
    return raw(head + data, close=True)


CLOSED = raw(b"", close=True)  # the request is read completely, then the connection is dropped


def faults(success):
    return [CLOSED, error(504, "unknown_outcome"), error(503, "unavailable"), success]


def page(*items):
    return {"items": list(items), "next_page_token": None}


# -- success bodies (valid answers of the 1.2.2 admin API; they only have to be decodable) ---------------------
Q = {"cpu": 3.75, "memory": 15032385536, "disk": 96636764160}
RESOURCES = {"capacity": dict(Q), "allocatable": dict(Q), "allocated": dict(Q), "available": dict(Q)}
STATUS = {"id": CLUSTER_ID, "name": "t", "revision": 1, "leader_id": None, "voter_ids": [], "quorum_available": True,
          "machine_count": 0, "app_count": 0, "pod_count": 0}
METRICS = {"timestamp": 1765275243000, "cpu_usage": 1.25, "memory_usage": 734003200, "custom": {}}
DEPLOYMENT = {"id": "dep-1", "kind": "batch", "resource_id": "web", "app_id": None, "revision": 3, "action": "created",
              "changes": []}
DEPLOYMENT_APP = dict(DEPLOYMENT, kind="app", app_id="web", action="restarted")
DEPLOYMENT_STATUS = {"deployment_id": "dep-1", "revision": 3, "state": "ready", "apps": [], "message": None}
APP_STATUS = {"app_id": "web", "revision": 17, "generation": 4, "desired_pods": 1, "ready_pods": 1, "running_pods": 1,
              "pending_pods": 0, "stopped": False, "state": "ready", "message": None}
POD = {"id": "web:0:4711", "app_id": "web", "slot": 0, "job_id": None, "run_id": None, "reserved_cpu": 0.25,
       "max_cpu": 0.5, "reserved_memory": 134217728, "max_memory": 268435456, "machine_id": "00000000000000a1",
       "generation": 4, "image": "nginx@sha256:" + "ab" * 32, "state": "ready", "ready": True,
       "addresses": ["100.64.3.9"], "created_at": 1765275243000, "message": None, "cpu_usage": 0.12,
       "memory_usage": 52428800}
MACHINE = {"id": "00000000000000a1", "address": "10.0.1.5:7400", "role": "worker", "raft_role": None, "ingress": False,
           "zone": "z", "cloud": "aws", "instance_id": "i-0abc123", "instance_type": "t3.large", "labels": {},
           "architecture": "amd64", "daemon_version": "1.2.2", "state": "active", "idle_since": None,
           "last_seen": 1765275243000, "resources": RESOURCES}
DRAIN_DONE = {"machine_id": "00000000000000a1", "state": "completed", "deadline": None, "message": None, "reason": None}
SECRET = {"name": "db-password", "version": 1, "updated_at": 1765275243000}
TOKEN = {"id": "4b1d0c9e7a21", "scope": "read", "value": "nca_v1.META.SECRET-VALUE-0001", "bootstrap": None,
         "expires_at": None, "uses_left": None}
JOIN = {"id": "4b1d0c9e7a22", "scope": "join-as-worker", "value": "ncaj_JOIN-VALUE-0002",
        "bootstrap": "#!/bin/sh\necho join\n", "expires_at": 1765276143000, "uses_left": 1}
TOKEN_LISTED = dict(TOKEN, value=None)
RUN = {"id": "report:1", "job_id": "report", "trigger": "manual", "revision": 2, "attempt": 1, "state": "pending",
       "created_at": 1765275243000, "attempts": []}
REVISION = {"id": 17, "kind": "app", "resource_id": "web", "created_at": 1765275243000,
            "spec": {"id": "web", "image": "nginx", "port": 80}, "resolved_images": {}}
LOG_LINE = {"timestamp": 1765275243000, "app_id": "web", "pod_id": "web:0:4711", "stream": "stdout", "message": "hi"}
VOLUME = {"volume_id": "v-3f9a0c1e5b7d2a46", "app_id": "pg", "name": "pgdata", "slot": 0, "backing": "external",
          "external_id": "vol-0def456", "zone": "z", "machine_id": "00000000000000a1", "size_bytes": 1073741824,
          "state": "available", "message": None}
WEBHOOK_DOC = {"id": "ops", "url": "https://hooks.example.com/nca", "events": ["app.*"], "secret": {"secret": "k"}}
DELIVERY = {"id": "ops:1042", "event_id": 1042, "attempts": 2, "state": "delivered", "last_attempt_at": 1765275243000,
            "pod_id": None, "message": None}
CHECK = {"ok": True, "message": None}
PRICES = {"currency": "USD", "basis": "reserved+burst", "rules": [{"match": {}, "cpu_core_hour": "0.04",
                                                                    "memory_gib_hour": "0.005", "disk_gib_month": "0.1"}]}
USAGE_ROW = {"day": None, "group": {"app_id": "web"}, "pod_ms": 1, "cpu_reserved_core_ms": 2, "cpu_used_core_ms": 3,
             "cpu_burst_core_ms": 4, "memory_reserved_mib_ms": 5, "memory_used_mib_ms": 6, "memory_burst_mib_ms": 7,
             "disk_mib_ms": 8, "complete": True}
CERT = {"id": "0123456789ab", "domains": ["a.example.com"], "issuer": "x", "key_type": "ec",
        "not_before": 1765275243000, "expires_at": 1796811243000, "created_at": 1765275243000, "routes": []}
SCALE = {"min": 0, "max": 3, "workers": 0, "joining": 0, "version": 1}
JOB_DOC = {"id": "report", "image": "busybox", "command": ["echo", "x"]}
APP_DOC = {"id": "web", "image": "nginx", "port": 80}


class Case:
    """One call of the SDK. ``steps``: the requests it makes in order, (http method, path, success body)."""

    def __init__(self, name, rows, kind, steps, call, setup=None, stream_lines=None, group="v2"):
        self.name, self.rows, self.kind, self.steps, self.call, self.setup = name, rows, kind, steps, call, setup
        self.stream_lines, self.group = stream_lines, group


def _drain(c, ctx):
    return c.machines.drain("00000000000000a1", timeout="1m")


def _logs(c, ctx):
    with c.apps.logs("web") as lines:
        return list(lines)


def _run_logs(c, ctx):
    with c.jobs.runs.logs("report:1") as lines:
        return list(lines)


def _deploy_setup(ep, cluster):
    ep.on("POST", "/v3/deploy", closing(DEPLOYMENT, ep))
    return cluster.deploy(nca.App("web", image="nginx", port=80))


def _private(c, http_method, path):
    return c._transport.request(http_method, path)


APP = lambda: nca.App("web", image="nginx", port=80)  # noqa: E731
JOB = lambda: nca.Job("report", image="busybox", command=["echo", "x"])  # noqa: E731
M1 = "00000000000000a1"
V1 = "v-3f9a0c1e5b7d2a46"
R1 = "req-3f9a0c1e5b7d"
DAY1, DAY2 = date(2026, 12, 1), date(2026, 12, 2)

CASES = [
    # -- writes (W and N rows) ---
    Case("cluster.deploy(batch: App, Job, Webhook)", ["POST /v2/apps:deploy", "PUT /v2/apps/{app_id}",
                                                      "PUT /v2/crons/{cron_id}", "PUT /v2/webhooks/{name}"], "W",
         [("POST", "/v3/deploy", DEPLOYMENT)],
         lambda c, x: c.deploy(nca.App("web", image="nginx", port=80, connects_to=["db"]), nca.App("db", image="postgres"),
                               nca.Job("report", image="busybox", command=["echo", "x"]),
                               nca.Webhook("ops", url="https://hooks.example.com/nca", events=["app.*"],
                                           secret=nca.Secret("hook-key")))),
    Case("cluster.deploy(PriceSheet)", ["PUT /v2/prices"], "W", [("POST", "/v3/deploy", DEPLOYMENT)],
         lambda c, x: c.deploy(nca.PriceSheet(rules=[nca.Price(cpu_core_hour="0.04")]))),
    Case("apps.remove", ["DELETE /v2/apps/{app_id}"], "W", [("DELETE", "/v3/apps/web", {"revision": 18, "removed": True})],
         lambda c, x: c.apps.remove("web")),
    Case("apps.start", ["POST /v2/apps/{app_id}:start"], "W", [("POST", "/v3/apps/web:start", {})],
         lambda c, x: c.apps.start("web")),
    Case("apps.stop", ["POST /v2/apps/{app_id}:stop"], "W", [("POST", "/v3/apps/web:stop", {})],
         lambda c, x: c.apps.stop("web")),
    Case("apps.restart", ["POST /v2/apps/{app_id}:restart"], "N", [("POST", "/v3/apps/web:restart", DEPLOYMENT_APP)],
         lambda c, x: c.apps.restart("web")),
    Case("apps.rollback", ["POST /v2/apps/{app_id}:rollback"], "N", [("POST", "/v3/apps/web:rollback", DEPLOYMENT_APP)],
         lambda c, x: c.apps.rollback("web", 2)),
    Case("apps.metrics_push", ["POST /v2/apps/{app_id}/metrics"], "W", [("POST", "/v3/apps/web/metrics", {})],
         lambda c, x: c.apps.metrics_push("web", "queue_depth", 12.0)),
    Case("machines.invite", ["POST /v2/machines:invite", "POST /v2/tokens/{id}:confirm"], "W",
         [("POST", "/v3/machines:invite", JOIN), ("POST", "/v3/tokens/4b1d0c9e7a22:confirm", {})],
         lambda c, x: c.machines.invite()),
    Case("machines.label", ["POST /v2/machines/{id}:label"], "W", [("POST", f"/v3/machines/{M1}:label", MACHINE)],
         lambda c, x: c.machines.label(M1, {"tier": "gold"})),
    Case("machines.drain", ["POST /v2/machines/{id}:drain"], "W", [("POST", f"/v3/machines/{M1}:drain", DRAIN_DONE)],
         _drain),
    Case("machines.remove", ["DELETE /v2/machines/{id}"], "W", [("DELETE", f"/v3/machines/{M1}", {"removed": True})],
         lambda c, x: c.machines.remove(M1)),
    Case("volumes.done", ["POST /v2/volumes/{volume_id}:ready", "POST /v2/volumes/{volume_id}:detached",
                          "POST /v2/volumes/{volume_id}:resized", "POST /v2/volumes/{volume_id}:deleted"], "W",
         [("POST", f"/v3/volumes/{R1}:done", {})], lambda c, x: c.volumes.done(R1)),
    Case("volumes.failed", ["POST /v2/volumes/{volume_id}:failed"], "W", [("POST", f"/v3/volumes/{R1}:failed", {})],
         lambda c, x: c.volumes.failed(R1, "no capacity")),
    Case("tokens.create", ["POST /v2/tokens", "POST /v2/tokens/{id}:confirm"], "W",
         [("POST", "/v3/tokens", TOKEN), ("POST", "/v3/tokens/4b1d0c9e7a21:confirm", {})],
         lambda c, x: c.tokens.create(scope="read")),
    Case("tokens.revoke", ["DELETE /v2/tokens/{id}"], "W", [("DELETE", "/v3/tokens/4b1d0c9e7a21", {})],
         lambda c, x: c.tokens.revoke("4b1d0c9e7a21")),
    Case("secrets.set", ["PUT /v2/secrets/{name}"], "W", [("PUT", "/v3/secrets/db-password", SECRET)],
         lambda c, x: c.secrets.set("db-password", "s3cret-value")),
    Case("secrets.remove", ["DELETE /v2/secrets/{name}"], "W", [("DELETE", "/v3/secrets/db-password", {})],
         lambda c, x: c.secrets.remove("db-password")),
    Case("jobs.remove", ["DELETE /v2/crons/{cron_id}"], "W", [("DELETE", "/v3/jobs/report", {})],
         lambda c, x: c.jobs.remove("report")),
    Case("jobs.pause", ["POST /v2/crons/{cron_id}:pause"], "W", [("POST", "/v3/jobs/report:pause", {})],
         lambda c, x: c.jobs.pause("report")),
    Case("jobs.resume", ["POST /v2/crons/{cron_id}:resume"], "W", [("POST", "/v3/jobs/report:resume", {})],
         lambda c, x: c.jobs.resume("report")),
    Case("jobs.run", ["POST /v2/crons/{cron_id}/runs"], "N", [("POST", "/v3/jobs/report/runs", RUN)],
         lambda c, x: c.jobs.run("report")),
    Case("jobs.runs.cancel", ["POST /v2/runs/{run_id}:cancel"], "W", [("POST", "/v3/runs/report%3A1:cancel", {})],
         lambda c, x: c.jobs.runs.cancel("report:1")),
    Case("webhooks.remove", ["DELETE /v2/webhooks/{name}"], "W", [("DELETE", "/v3/webhooks/ops", {})],
         lambda c, x: c.webhooks.remove("ops")),
    Case("prices.remove", ["DELETE /v2/prices"], "W", [("DELETE", "/v3/prices", {})], lambda c, x: c.prices.remove()),
    # the writes of v3.md that have no row in v2.md section 11 (same transport path; listed apart)
    Case("apps.set_max_runtime", [], "W", [("POST", "/v3/apps/web:set-max-runtime", {})],
         lambda c, x: c.apps.set_max_runtime("web", "2h"), group="v3 only"),
    Case("certificates.remove", [], "W", [("DELETE", "/v3/certificates/0123456789ab", {})],
         lambda c, x: c.certificates.remove("0123456789ab"), group="v3 only"),
    Case("certificates.add", [], "W", [("POST", "/v3/certificates", CERT)],
         lambda c, x: c.certificates.add(b"-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"),
         group="v3 only"),
    Case("machine_scale.remove", [], "W", [("DELETE", "/v3/machine-scale", {})], lambda c, x: c.machine_scale.remove(),
         group="v3 only"),
    Case("volumes.remove", [], "W", [("DELETE", f"/v3/volumes/{V1}", {})], lambda c, x: c.volumes.remove(V1),
         group="v3 only"),
    # -- reads ---
    Case("cluster.status", ["GET /v2/cluster/status"], "read", [("GET", "/v3/cluster/status", STATUS)],
         lambda c, x: c.status()),
    Case("cluster.resources", ["GET /v2/cluster/resources"], "read", [("GET", "/v3/cluster/resources", RESOURCES)],
         lambda c, x: c.resources()),
    Case("cluster.metrics", ["GET /v2/cluster/metrics"], "read", [("GET", "/v3/cluster/metrics", METRICS)],
         lambda c, x: c.metrics()),
    Case("deployment.status", ["GET /v2/deployments/{id}"], "read", [("GET", "/v3/deployments/dep-1", DEPLOYMENT_STATUS)],
         lambda c, x: x.status(), setup=_deploy_setup),
    Case("apps.list", ["GET /v2/apps"], "read", [("GET", "/v3/apps", page(APP_DOC))], lambda c, x: c.apps.list()),
    Case("apps.get", ["GET /v2/apps/{app_id}"], "read", [("GET", "/v3/apps/web", APP_DOC)], lambda c, x: c.apps.get("web")),
    Case("apps.status", ["GET /v2/apps/{app_id}/status"], "read", [("GET", "/v3/apps/web/status", APP_STATUS)],
         lambda c, x: c.apps.status("web")),
    Case("apps.metrics", ["GET /v2/apps/{app_id}/metrics"], "read", [("GET", "/v3/apps/web/metrics", METRICS)],
         lambda c, x: c.apps.metrics("web")),
    Case("apps.pods", ["GET /v2/apps/{app_id}/pods"], "read", [("GET", "/v3/apps/web/pods", page(POD))],
         lambda c, x: c.apps.pods("web")),
    Case("apps.history", ["GET /v2/apps/{app_id}/history"], "read", [("GET", "/v3/apps/web/history", page(REVISION))],
         lambda c, x: c.apps.history("web")),
    Case("apps.sources", [], "read", [("GET", "/v3/apps/web/sources", page())], lambda c, x: c.apps.sources("web"),
         group="v3 only"),
    Case("apps.logs", ["GET /v2/apps/{app_id}/logs"], "read", [("GET", "/v3/apps/web/logs", None)], _logs,
         stream_lines=[LOG_LINE]),
    Case("volumes.get", ["GET /v2/apps/{app_id}/volumes/{name}", "GET /v2/apps/{app_id}/volumes/{name}/status"], "read",
         [("GET", f"/v3/volumes/{V1}", VOLUME)], lambda c, x: c.volumes.get(V1)),
    Case("volumes.list", ["GET /v2/volumes"], "read", [("GET", "/v3/volumes", page(VOLUME))],
         lambda c, x: c.volumes.list()),
    Case("machines.list", ["GET /v2/machines"], "read", [("GET", "/v3/machines", page(MACHINE))],
         lambda c, x: c.machines.list()),
    Case("machines.get", ["GET /v2/machines/{id}"], "read", [("GET", f"/v3/machines/{M1}", MACHINE)],
         lambda c, x: c.machines.get(M1)),
    Case("machines.metrics", ["GET /v2/machines/{id}/metrics"], "read", [("GET", f"/v3/machines/{M1}/metrics", METRICS)],
         lambda c, x: c.machines.metrics(M1)),
    Case("machines.pods", ["GET /v2/machines/{id}/pods"], "read", [("GET", f"/v3/machines/{M1}/pods", page(POD))],
         lambda c, x: c.machines.pods(M1)),
    Case("machines.drain_status", ["GET /v2/machines/{id}/drain"], "read", [("GET", f"/v3/machines/{M1}/drain", DRAIN_DONE)],
         lambda c, x: c.machines.drain_status(M1)),
    Case("tokens.list", ["GET /v2/tokens"], "read", [("GET", "/v3/tokens", page(TOKEN_LISTED))],
         lambda c, x: c.tokens.list()),
    Case("secrets.list", ["GET /v2/secrets"], "read", [("GET", "/v3/secrets", page(SECRET))], lambda c, x: c.secrets.list()),
    Case("secrets.get", ["GET /v2/secrets/{name}"], "read", [("GET", "/v3/secrets/db-password", SECRET)],
         lambda c, x: c.secrets.get("db-password")),
    Case("jobs.list", ["GET /v2/crons"], "read", [("GET", "/v3/jobs", page(JOB_DOC))], lambda c, x: c.jobs.list()),
    Case("jobs.get", ["GET /v2/crons/{cron_id}"], "read", [("GET", "/v3/jobs/report", JOB_DOC)],
         lambda c, x: c.jobs.get("report")),
    Case("jobs.runs.list", ["GET /v2/runs"], "read", [("GET", "/v3/runs", page(RUN))], lambda c, x: c.jobs.runs.list()),
    Case("jobs.runs.get", ["GET /v2/runs/{run_id}"], "read", [("GET", "/v3/runs/report%3A1", RUN)],
         lambda c, x: c.jobs.runs.get("report:1")),
    Case("jobs.runs.logs", ["GET /v2/runs/{run_id}/logs"], "read", [("GET", "/v3/runs/report%3A1/logs", None)], _run_logs,
         stream_lines=[LOG_LINE]),
    Case("webhooks.list", ["GET /v2/webhooks"], "read", [("GET", "/v3/webhooks", page(WEBHOOK_DOC))],
         lambda c, x: c.webhooks.list()),
    Case("webhooks.get", ["GET /v2/webhooks/{name}"], "read", [("GET", "/v3/webhooks/ops", WEBHOOK_DOC)],
         lambda c, x: c.webhooks.get("ops")),
    Case("webhooks.test (read POST)", ["POST /v2/webhooks/{name}:test"], "read", [("POST", "/v3/webhooks/ops:test", CHECK)],
         lambda c, x: c.webhooks.test("ops")),
    Case("webhooks.deliveries", ["GET /v2/webhooks/{name}/deliveries"], "read",
         [("GET", "/v3/webhooks/ops/deliveries", page(DELIVERY))], lambda c, x: c.webhooks.deliveries("ops")),
    Case("usage.query", ["GET /v2/usage"], "read", [("GET", "/v3/usage", page(USAGE_ROW))],
         lambda c, x: c.usage.query(DAY1, DAY2)),
    Case("usage.costs (read POST)", ["POST /v2/usage:costs"], "read", [("POST", "/v3/usage:costs", page())],
         lambda c, x: c.usage.costs(DAY1, DAY2)),
    Case("prices.get", ["GET /v2/prices"], "read", [("GET", "/v3/prices", PRICES)], lambda c, x: c.prices.get()),
    Case("certificates.list", [], "read", [("GET", "/v3/certificates", page(CERT))], lambda c, x: c.certificates.list(),
         group="v3 only"),
    Case("certificates.get", [], "read", [("GET", "/v3/certificates/0123456789ab", CERT)],
         lambda c, x: c.certificates.get("0123456789ab"), group="v3 only"),
    Case("machine_scale.get", [], "read", [("GET", "/v3/machine-scale", SCALE)], lambda c, x: c.machine_scale.get(),
         group="v3 only"),
    # the two rows with no SDK method (CLI only), through the SDK's own transport
    Case("transport GET /v3/backup", ["GET /v2/backup"], "read", [("GET", "/v3/backup", {})],
         lambda c, x: _private(c, "GET", "/v3/backup"), group="private transport"),
    Case("transport GET /v3/restore-authority", ["GET /v2/restore-authority"], "read",
         [("GET", "/v3/restore-authority", {})], lambda c, x: _private(c, "GET", "/v3/restore-authority"),
         group="private transport"),
]

# rows handled outside CASES: row id -> how
SPECIAL = {
    "GET /v2/info": "the handshake: every GET /v3/info of the run is checked for the absence of a key",
    "GET /v2/events": "the watch part: cluster.watch() through for and async for",
}
# rows that cannot be exercised on 1.2.2, with the reason (the README reading table and v3.md)
GONE = {
    "GET /v2/apps/{app_id}/deliveries": "handler deliveries removed (v3.md: 'handler deliveries ... have been removed'; a handler is now a Job)",
    "POST /v2/images:resolve": "image resolution call removed (v3.md); no SDK method, no route",
    "GET /v2/machines/{id}/resources": "machine resource subroute removed (v3.md)",
    "POST /v2/secrets/{name}:rotate": "secret rotation action removed (v3.md); no SDK method",
    "GET /v2/registries": "registries collection removed in 1.2.2: every /v3/registries method answers 404; credentials travel in PrivateImage",
    "GET /v2/registries/{host}": "same: registries removed in 1.2.2",
    "PUT /v2/registries/{host}": "same: registries removed in 1.2.2 (registries.set has no 1.2.2 method)",
    "DELETE /v2/registries/{host}": "same: registries removed in 1.2.2",
    "POST /v2/registries/{host}:test": "same: registries removed in 1.2.2 (registries.test has no 1.2.2 method)",
    "GET /v2/connections": "connections collection removed (v3.md): connects_to on the source app",
    "GET /v2/connections/{id}": "same: connections removed",
    "PUT /v2/connections/{id}": "connections.deploy: connections removed; `connects_to` travels in the body of cluster.deploy(App) (exercised in the batch case)",
    "DELETE /v2/connections/{id}": "same: connections removed",
}


def covered_rows():
    rows = set(SPECIAL) | set(GONE)
    for case in CASES:
        rows.update(case.rows)
    return rows


# -- logging of the requests -----------------------------------------------------------------------------------
def snap(case, call_no, step, reqs):
    for n, r in enumerate(reqs, 1):
        headers = [[k, ("Bearer <redacted>" if k.lower() == "authorization" else v)] for k, v in r.headers]
        LOG_ROWS.append({"case": case, "call": call_no, "attempt": n, "conn": r.conn, "method": r.method,
                         "target": r.target, "headers": headers})


def keys_of(reqs):
    return [[v for k, v in r.headers if k.lower() == KEY_HEADER] for r in reqs]


# -- searching for a key in what the caller can see ------------------------------------------------------------
SKIP_MODULES = ("threading", "socket", "_socket", "ssl", "_ssl", "queue", "_thread", "selectors")


def leaks(obj, needles, limit=20000):
    """Where a needle shows in obj: repr, str, args, attributes, items, __cause__, __context__ (recursively)."""
    found, seen, count = [], set(), [0]

    def hit(text, where):
        for needle in needles:
            if needle in text:
                found.append(f"{where}: {needle[:6]}...")

    def walk(value, where, depth):
        if count[0] > limit or depth > 12:
            return
        count[0] += 1
        if isinstance(value, (str, bytes)):
            hit(value if isinstance(value, str) else value.decode("latin-1"), where)
            return
        if value is None or isinstance(value, (int, float, bool, type, type(lambda: 0))):
            return
        if id(value) in seen:
            return
        seen.add(id(value))
        module = type(value).__module__ or ""
        if module.startswith(SKIP_MODULES):
            return
        try:
            hit(repr(value), f"{where}.repr")
            hit(str(value), f"{where}.str")
        except Exception:  # noqa: BLE001
            pass
        if isinstance(value, BaseException):
            for i, a in enumerate(value.args):
                walk(a, f"{where}.args[{i}]", depth + 1)
            for name in ("__cause__", "__context__"):
                inner = getattr(value, name, None)
                if inner is not None:
                    walk(inner, f"{where}.{name}", depth + 1)
            for note_ in getattr(value, "__notes__", ()) or ():
                walk(note_, f"{where}.__notes__", depth + 1)
            hit("".join(traceback.format_exception(value)), f"{where}.traceback")
        if isinstance(value, Mapping):
            for k, v in value.items():
                walk(k, f"{where}.key", depth + 1)
                walk(v, f"{where}[{k!r}]", depth + 1)
        elif isinstance(value, (list, tuple, set, frozenset)):
            for i, v in enumerate(value):
                walk(v, f"{where}[{i}]", depth + 1)
        names = list(getattr(value, "__dict__", {}).keys())
        for klass in type(value).__mro__:
            slots = getattr(klass, "__slots__", ())
            names += [slots] if isinstance(slots, str) else list(slots)
        for name in names:
            try:
                inner = object.__getattribute__(value, name)
            except AttributeError:
                continue
            walk(inner, f"{where}.{name}", depth + 1)

    walk(obj, "obj", 0)
    return found


# -- running one call -------------------------------------------------------------------------------------------
def make_cluster(ep):
    return nca.Cluster(ep.url, api_key=ep.api_key)


def install_info(ep):
    ep.on("GET", "/v3/info", closing({"cluster_id": ep.cluster_id, "daemon_version": "1.2.2", "api_version": 3}, ep))


def script(ep, case, mode):
    """Install the answers of every step of the case. mode: 'faults' | 'plain' | 'all-closed' | 'all-504' | 'all-503'."""
    for http_method, path, body in case.steps:
        if case.stream_lines is not None:
            success = stream(case.stream_lines)
        else:
            success = closing(body, ep)
        if mode == "faults":
            answers = faults(success)
        elif mode == "plain":
            answers = [success]
        elif mode == "all-closed":
            answers = [CLOSED]
        elif mode == "all-504":
            answers = [error(504, "unknown_outcome")]
        elif mode == "all-503":
            answers = [error(503, "unavailable")]
        ep.on(http_method, path, *answers)


def do_call(ep, cluster, case, ctx, mode, label):
    script(ep, case, mode)
    start = len(ep.log)
    t0 = time.monotonic()
    result = exc = None
    try:
        result = case.call(cluster, ctx)
    except Exception as e:  # noqa: BLE001
        exc = e
    reqs = [r for r in ep.log[start:] if r.path != "/v3/info"]
    return {"result": result, "exc": exc, "reqs": reqs, "secs": time.monotonic() - t0, "label": label}


def exc_name(out):
    return type(out["exc"]).__name__ if out["exc"] else "-"


# -- part: writes and reads ------------------------------------------------------------------------------------
ALL_KEYS: list[tuple[str, int, str]] = []  # (case, call, key)
KEY_RE = re.compile(r"^[0-9a-f]{32}$")


def part_cases(ep, kind_filter, group_filter=None):
    cluster = make_cluster(ep)
    try:
        for case in CASES:
            if (case.kind == "read") != (kind_filter == "read"):
                continue
            ctx = case.setup(ep, cluster) if case.setup else None
            ncalls = 1 if kind_filter == "read" else 2  # a write is called twice with identical arguments
            outs = []
            for call_no in range(1, ncalls + 1):
                out = do_call(ep, cluster, case, ctx, "faults", f"{case.name}#{call_no}")
                outs.append(out)
                snap(case.name, call_no, 0, out["reqs"])
                judge(case, call_no, out)
            if kind_filter != "read":
                judge_pair(case, outs)
            CASE_ROWS.append((case.group, case.kind, case.name, "; ".join(case.rows) or "-",
                              "/".join(str(len(o["reqs"])) for o in outs), "/".join(exc_name(o) for o in outs)))
        # after the run: the client holds none of the keys
        mine = {k for c, n, k in ALL_KEYS}
        if kind_filter != "read":
            found = leaks(cluster, list(mine))
            if found:
                fail("client retention", f"a key of an earlier call is held by the Cluster object: {found[:3]}")
            else:
                note(f"the Cluster object (recursively) holds none of the {len(mine)} keys of its {len(mine)} calls")
    finally:
        cluster.close()


def judge(case, call_no, out):
    name = f"{case.name}#{call_no}"
    reqs, nsteps = out["reqs"], len(case.steps)
    if len(reqs) != 4 * nsteps:
        fail(f"{name} [script]", f"{len(reqs)} requests logged, the script of closed/504/503/success gives {4 * nsteps}")
    if reqs and len(reqs) >= 2 and reqs[0].conn == reqs[1].conn:
        fail(f"{name} [script]", "the closed attempt and the next one share a connection (the close was not seen)")
    if out["exc"] is not None:
        fail(f"{name} [script]", f"the call raised {exc_name(out)}: {str(out['exc'])[:120]} (the script ends in success)")
    keys = keys_of(reqs)
    if case.kind == "read":
        for i, ks in enumerate(keys, 1):
            if ks:
                fail(name, f"attempt {i} carries Idempotency-Key {ks} (a read)")
        for r in reqs:
            odd = [k for k, _ in r.headers if "idempot" in k.lower()]
            if odd:
                fail(name, f"header {odd} on a read")
        return
    # a write: group by step (by path); every request carries exactly one key, the same inside a step
    per_step = {}
    for r, ks in zip(reqs, keys):
        if len(ks) != 1 or not ks[0]:
            fail(name, f"{r.method} {r.path} carries {len(ks)} Idempotency-Key header(s)")
            continue
        per_step.setdefault(r.path, []).append(ks[0])
    step_keys = []
    for path, ks in per_step.items():
        if len(set(ks)) != 1:
            fail(name, f"{path}: {len(ks)} attempts carry {len(set(ks))} different keys")
        step_keys.append(ks[0])
        if not KEY_RE.match(ks[0]):
            note(f"{name}: key of {path} is not 32 lowercase hex characters")
    if len(set(step_keys)) != len(step_keys):
        fail(name, "the two steps of the call share a key")
    for path, ks in per_step.items():
        ALL_KEYS.append((case.name + " " + path, call_no, ks[0]))
    # the key is in no result
    needles = [ks[0] for ks in per_step.values() if ks]
    found = leaks(out["result"], needles)
    if found:
        fail(name, f"a key is visible in the result: {found[:3]}")


def judge_pair(case, outs):
    a = {r.path: k for r, ks in zip(outs[0]["reqs"], keys_of(outs[0]["reqs"])) for k in ks[:1]}
    b = {r.path: k for r, ks in zip(outs[1]["reqs"], keys_of(outs[1]["reqs"])) for k in ks[:1]}
    for path in a:
        if path in b and a[path] == b[path]:
            fail(f"{case.name} [identical arguments]", f"two calls share the key on {path}")


def part_global_keys():
    keys = [k for _, _, k in ALL_KEYS]
    if len(set(keys)) != len(keys):
        dup = {k for k in keys if keys.count(k) > 1}
        fail("all calls", f"{len(keys) - len(set(keys))} keys repeat across {len(keys)} calls: {sorted(dup)[:3]}")
    note(f"{len(keys)} (call, step) keys over the writes of the run, {len(set(keys))} distinct")


# -- part: leader changes ---------------------------------------------------------------------------------------
def sibling(ep):
    """A second controller: its own listener and log, the same test CA and leaf certificate as ``ep``."""
    other = Endpoint(names=["cluster.example.com"])
    other._ctx, other.ca_pem, other.api_key = ep._ctx, ep.ca_pem, ep.api_key
    return other.start()


class Resolver:
    """Makes one host name resolve to ``ports[i]`` at the i-th lookup (the last repeats): DNS round robin."""

    def __init__(self, host, port, ports):
        self.host, self.port, self.ports, self.i = host, port, ports, 0

    def __enter__(self):
        self.real = socket.getaddrinfo

        def fake(h, p, family=0, type=0, proto=0, flags=0):
            if (h, p) != (self.host, self.port):
                return self.real(h, p, family, type, proto, flags)
            if flags & socket.AI_NUMERICHOST:
                raise socket.gaierror(socket.EAI_NONAME, "not numeric")
            port = self.ports[min(self.i, len(self.ports) - 1)]
            self.i += 1
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", port))]

        socket.getaddrinfo = fake
        return self

    def __exit__(self, *_):
        socket.getaddrinfo = self.real


def part_leader(ep):
    b = sibling(ep)
    try:
        for ep_ in (ep, b):
            install_info(ep_)
        by_name = {c.name: c for c in CASES}
        scenarios = [  # (case, answers at the old leader, answers at the new leader)
            ("apps.stop", "old leader drops the connection; the new one: no leader yet, relay lost, success", [CLOSED],
             [error(503, "unavailable"), error(504, "unknown_outcome"), "ok"]),
            ("jobs.run", "old leader answers unavailable (no leader); the new one: unknown_outcome, success",
             [error(503, "unavailable")], [error(504, "unknown_outcome"), "ok"]),
            ("cluster.status", "a read: old drops, new answers unavailable then success", [CLOSED],
             [error(503, "unavailable"), "ok"]),
            ("webhooks.test (read POST)", "a read POST: old drops, new answers unknown_outcome then success", [CLOSED],
             [error(504, "unknown_outcome"), "ok"]),
        ]
        for name, what, at_a, at_b in scenarios:
            case = by_name[name]
            http_method, path, body = case.steps[0]
            ok_answer = closing(body, ep)
            ep.on(http_method, path, *[ok_answer if x == "ok" else x for x in at_a])
            b.on(http_method, path, *[closing(body, b) if x == "ok" else x for x in at_b])
            a0, b0 = len(ep.log), len(b.log)
            host, port = "cluster.example.com", ep.port
            # lookups: 1 handshake (old), 2 the first attempt (old), 3 on (new)
            with Resolver(host, port, [ep.port, ep.port, b.port]):
                cluster = nca.Cluster(f"https://{host}:{port}", api_key=ep.api_key)
                try:
                    exc = res = None
                    try:
                        res = case.call(cluster, None)
                    except Exception as e:  # noqa: BLE001
                        exc = e
                finally:
                    cluster.close()
            ra = [r for r in ep.log[a0:] if r.path != "/v3/info"]
            rb = [r for r in b.log[b0:] if r.path != "/v3/info"]
            allreq = sorted(ra + rb, key=lambda r: r.at)
            snap(f"leader:{name}", 1, 0, allreq)
            where = f"leader change [{name}]"
            expected = len(at_a) + len(at_b)
            if len(ra) != len(at_a) or len(rb) != len(at_b):
                fail(where, f"old leader saw {len(ra)} requests (script {len(at_a)}), new leader {len(rb)} (script {len(at_b)})")
            if exc is not None:
                fail(where, f"raised {type(exc).__name__}: {exc}")
            keys = [ks for ks in keys_of(allreq)]
            if case.kind == "read":
                if any(keys):
                    fail(where, f"a read carries a key across the two controllers: {keys}")
                verdict = f"no key on any of {len(allreq)} requests"
            else:
                flat = [k for ks in keys for k in ks]
                if len(flat) != len(allreq) or len(set(flat)) != 1:
                    fail(where, f"keys across the old and the new controller: {keys}")
                verdict = f"one key on all {len(allreq)} requests ({len(ra)} at the old, {len(rb)} at the new controller)"
            note(f"{where}: {what}: {verdict}; expected {expected} requests")
        # a redirect answer: followed never, so nothing reaches the second controller
        for name in ("apps.stop", "cluster.status"):
            case = by_name[name]
            http_method, path, body = case.steps[0]
            ep.on(http_method, path, raw(
                (f"HTTP/1.1 307 Temporary Redirect\r\nLocation: {b.url}{path}\r\nContent-Length: 0\r\n"
                 f"X-NCA-Cluster-Id: {ep.cluster_id}\r\n\r\n").encode()))
            a0, b0 = len(ep.log), len(b.log)
            cluster = make_cluster(ep)
            try:
                exc = None
                try:
                    case.call(cluster, None)
                except Exception as e:  # noqa: BLE001
                    exc = e
            finally:
                cluster.close()
            ra = [r for r in ep.log[a0:] if r.path != "/v3/info"]
            rb = [r for r in b.log[b0:]]
            snap(f"redirect:{name}", 1, 0, ra)
            where = f"redirect [{name}]"
            if len(ra) != 1 or rb:
                fail(where, f"{len(ra)} request(s) at the first controller, {len(rb)} at the one named by Location")
            if not isinstance(exc, errors.TransportError):
                fail(where, f"raised {type(exc).__name__}, expected TransportError")
            note(f"{where}: {len(ra)} request, {len(rb)} at the Location target, raised {type(exc).__name__}")
    finally:
        b.stop()


# -- part: 1,000 calls ------------------------------------------------------------------------------------------
def part_entropy(ep):
    ep.on("POST", "/v3/apps/web:stop", ok({}))
    cluster = make_cluster(ep)
    start = len(ep.log)
    t0 = time.monotonic()
    try:
        for _ in range(1000):
            cluster.apps.stop("web")
    finally:
        cluster.close()
    reqs = [r for r in ep.log[start:] if r.path != "/v3/info"]
    keys = [ks[0] if len(ks) == 1 else None for ks in keys_of(reqs)]
    bad = sum(1 for k in keys if not k or not KEY_RE.match(k))
    if len(reqs) != 1000:
        fail("entropy", f"{len(reqs)} requests for 1000 calls")
    if len(set(keys)) != 1000:
        fail("entropy", f"{len(set(keys))} distinct keys among 1000 calls")
    if bad:
        note(f"entropy: {bad} keys are not 32 lowercase hex characters")
    version4 = sum(1 for k in keys if k and k[12] == "4")
    note(f"entropy: 1000 calls of apps.stop('web') with identical arguments in {time.monotonic() - t0:.1f} s: "
         f"{len(set(keys))} distinct keys, {1000 - bad} of 1000 match 32 lowercase hex, {version4} have the uuid4 version nibble")
    snap_rows = [{"case": "entropy", "call": i + 1, "attempt": 1, "key": k} for i, k in enumerate(keys)]
    return snap_rows


# -- part: retries run out ---------------------------------------------------------------------------------------
EXHAUST_CASES = ["apps.remove", "apps.stop", "apps.restart", "apps.rollback", "secrets.set", "machines.invite",
                 "tokens.create", "jobs.run", "jobs.pause", "machines.drain", "cluster.deploy(batch: App, Job, Webhook)"]


def part_exhaust(ep):
    by_name = {c.name: c for c in CASES}
    cluster = make_cluster(ep)
    used = []
    try:
        for mode in ("all-closed", "all-504", "all-503"):
            for name in EXHAUST_CASES:
                case = by_name[name]
                out = do_call(ep, cluster, case, None, mode, f"{name}/{mode}")
                reqs = out["reqs"]
                snap(f"exhaust:{mode}:{name}", 1, 0, reqs)
                where = f"exhausted [{name}] {mode}"
                keys = [k for ks in keys_of(reqs) for k in ks]
                if out["exc"] is None:
                    fail(where, "no exception although every attempt failed")
                    continue
                if len(reqs) != 5:
                    fail(where, f"{len(reqs)} requests, the budget is 5 attempts")
                if len(keys) != len(reqs) or len(set(keys)) != 1:
                    fail(where, f"keys across the {len(reqs)} attempts: {len(keys)} present, {len(set(keys))} distinct")
                used += keys
                found = leaks(out["exc"], list(set(keys)))
                if found:
                    fail(where, f"the key is visible in the exception: {found[:3]}")
                note(f"{where}: {len(reqs)} attempts, {len(set(keys))} key, raised {exc_name(out)}, "
                     f"searched repr/str/args/attrs/__cause__/__context__: {'LEAK' if found else 'no key'}")
        found = leaks(cluster, sorted(set(used)))
        if found:
            fail("exhausted", f"the client holds a key: {found[:2]}")
        note(f"after the exhausted calls the Cluster object (recursively) holds none of their {len(set(used))} keys: {not found}")
    finally:
        cluster.close()


# -- part: watch ----------------------------------------------------------------------------------------------------
EVENT = {"id": 1, "cursor": 1, "type": "app.created", "timestamp": 1700000000001, "cluster_id": CLUSTER_ID,
         "app_id": "web", "machine_id": None, "data": {}}


def part_watch(ep):
    cluster = make_cluster(ep)
    try:
        for style in ("for", "async for"):
            ep.on("GET", "/v3/events", CLOSED, error(504, "unknown_outcome"), error(503, "unavailable"),
                  stream([EVENT], end=False, hold=2.0))
            start = len(ep.log)
            exc = got = None
            try:
                w = cluster.watch(cursor=0)
                if style == "for":
                    got = next(iter(w))
                else:
                    async def first():
                        async for event in w:
                            return event
                    got = asyncio.run(first())
                w.close()
            except Exception as e:  # noqa: BLE001
                exc = e
            reqs = [r for r in ep.log[start:] if r.path != "/v3/info"]
            snap(f"watch:{style}", 1, 0, reqs)
            where = f"GET /v3/events [{style}]"
            if len(reqs) != 4 or exc is not None or got is None:
                fail(where, f"{len(reqs)} requests, event {got!r}, exception {exc!r}")
            if any(keys_of(reqs)):
                fail(where, f"a request carries a key: {keys_of(reqs)}")
            note(f"{where}: {len(reqs)} requests (closed, 504, 503, stream), no Idempotency-Key, first event id {getattr(got, 'id', None)}")
    finally:
        cluster.close()


# -- part: the finder finds ---------------------------------------------------------------------------------------
def part_selftest():
    """The search for a key finds a planted key in each place the caller can look, and nothing in a clean object."""
    needle = "0123456789abcdef0123456789abcdef"

    class Holder:
        def __init__(self, value):
            self.inner = {"x": [value]}

    class WithSlots:
        __slots__ = ("hidden",)

        def __init__(self, value):
            self.hidden = value

    class Rep:
        def __repr__(self):
            return f"Rep({needle})"

    cause = RuntimeError("lower")
    cause.detail = needle
    top = ValueError("upper")
    top.__cause__ = cause
    context_only = KeyError("k")
    context_only.__context__ = RuntimeError(f"ctx {needle}")
    arg_exc = TypeError(5, {"k": needle})
    attr_exc = OSError("x")
    attr_exc.meta = [needle]
    planted = {"in a repr": Rep(), "in a nested attribute": Holder(needle), "in a slot": WithSlots(needle),
               "in __cause__ attribute": top, "in __context__ message": context_only, "in args": arg_exc,
               "in an exception attribute": attr_exc, "in a dict key": {needle: 1}, "in bytes": needle.encode()}
    missed = [where for where, obj in planted.items() if not leaks(obj, [needle])]
    clean = [leaks(obj, [needle]) for obj in (Holder("x"), ValueError("y"), WithSlots(1), {"a": [1, 2]})]
    if missed or any(clean):
        fail("selftest", f"the finder missed {missed} or reported a clean object: {clean}")
    note(f"selftest: the finder found a planted key in all {len(planted)} places and reported nothing in 4 clean objects")


# -- part: the rows --------------------------------------------------------------------------------------------------
def part_rows(rows):
    parsed = {r["id"] for r in rows if r["kind"] != "local"}
    known = covered_rows()
    for rid in sorted(parsed - known):
        fail("rows", f"the document has the row `{rid}` and the map does not")
    for rid in sorted(known - parsed):
        fail("rows", f"the map names `{rid}` and the document has no such row")
    kinds = {k: sum(1 for r in rows if r["kind"] == k) for k in ("read", "W", "N", "local")}
    note(f"v2.md section 11: {len(rows)} table rows by the parser: {kinds}")
    for r in rows:
        if r["kind"] == "local":
            continue
        rid = r["id"]
        how = ("not exercised: " + GONE[rid]) if rid in GONE else (SPECIAL[rid] if rid in SPECIAL else
              "exercised by " + ", ".join(sorted({c.name for c in CASES if rid in c.rows})))
        print(f"ROW {r['kind']:4} {rid:55} {how}")


# -- the run ---------------------------------------------------------------------------------------------------------
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", default=str(HERE.parent.parent / "evidence" / "assets" / "PYFT-003"))
    parser.add_argument("--parts", default="rows,writes,reads,leader,entropy,exhaust,watch")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    parts = set(args.parts.split(","))
    src = Path(nca.__file__).parent
    h = hashlib.sha256()
    for path in sorted(src.rglob("*.py")):
        h.update(str(path.relative_to(src)).encode() + b"\0" + path.read_bytes() + b"\0")
    print(f"sdk {nca.__version__} from {src} tree sha256 {h.hexdigest()}  parts {sorted(parts)}", flush=True)
    rows = parse_rows()
    if "rows" in parts:
        part_rows(rows)
        part_selftest()
    entropy_rows = []
    with Endpoint(names=["cluster.example.com"]) as ep:
        install_info(ep)
        if "probe" in parts:
            cluster = make_cluster(ep)
            for case in CASES:
                ctx = case.setup(ep, cluster) if case.setup else None
                out_ = do_call(ep, cluster, case, ctx, "plain", case.name)
                print(f"PROBE {case.name:45} {len(out_['reqs'])} req  {exc_name(out_)} {str(out_['exc'])[:110] if out_['exc'] else ''}")
            cluster.close()
        if "writes" in parts:
            print("== writes ==", flush=True)
            part_cases(ep, "write")
            part_global_keys()
        if "reads" in parts:
            print("== reads ==", flush=True)
            part_cases(ep, "read")
        if "watch" in parts:
            print("== watch ==", flush=True)
            part_watch(ep)
        if "leader" in parts:
            print("== leader changes ==", flush=True)
            part_leader(ep)
        if "entropy" in parts:
            print("== entropy ==", flush=True)
            entropy_rows = part_entropy(ep)
        if "exhaust" in parts:
            print("== retries run out ==", flush=True)
            part_exhaust(ep)
        # every GET /v3/info of the run (the handshake row of the document): no key
        infos = [r for r in ep.log if r.path == "/v3/info"]
        withkey = [r for r in infos if any(k.lower() == KEY_HEADER for k, _ in r.headers)]
        if infos:
            snap("handshake", 1, 0, infos)
            if withkey:
                fail("GET /v3/info", f"{len(withkey)} of {len(infos)} handshake requests carry a key")
            note(f"GET /v3/info: {len(infos)} requests in the run, {len(withkey)} with an Idempotency-Key")
    with gzip.open(out / "requests.jsonl.gz", "wt", encoding="utf-8") as f:
        for row in LOG_ROWS + entropy_rows:
            f.write(json.dumps(row) + "\n")
    with open(out / "cases.tsv", "w", encoding="utf-8") as f:
        f.write("group\tkind\tcall\tv2 rows\trequests per call\texception per call\n")
        for row in CASE_ROWS:
            f.write("\t".join(row) + "\n")
    print(f"\n{len(LOG_ROWS) + len(entropy_rows)} requests logged to {out / 'requests.jsonl.gz'}")
    print(f"{'FAIL: ' + str(len(FAILURES)) + ' failures' if FAILURES else 'PASS: 0 failures'}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
