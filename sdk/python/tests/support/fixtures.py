"""The answers of docs/api/v2.md sections 7, 9 and 10, written out as JSON.

Transcribed by hand from the document's examples (never produced by the SDK), so a test that parses
one of them shows that the SDK reads the document's own shapes. ``page()`` wraps items in the list
envelope of section 1; ``catalogue()`` answers any route of section 11 with the matching example,
which lets one fake serve the README programs.
"""

from __future__ import annotations

import copy
import json
import re
from typing import Any

__all__ = [
    "APP_DOC", "APP_STATUS", "CHECK_FAIL", "CHECK_OK", "CLUSTER_STATUS", "CONNECTION_DOC", "COST_ROW", "CRON_DOC",
    "CRON_RUN", "DELIVERY", "DEPLOYMENT", "DEPLOYMENT_NOOP", "DEPLOYMENT_STATUS", "LOG_LINE", "MACHINE", "METRICS",
    "POD", "PRICES_DOC", "QUANTITY", "REGISTRY", "RESOURCES", "REVISION", "SECRET", "TOKEN_ADMIN", "TOKEN_JOIN",
    "TOKEN_LISTED", "USAGE_ROW", "VOLUME_DOC", "VOLUME_STATUS", "WEBHOOK_DOC", "catalogue", "page",
]

QUANTITY = {"cpu": 3.75, "memory": 15032385536, "disk": 96636764160}
RESOURCES = {
    "capacity": dict(QUANTITY),
    "allocatable": {"cpu": 3.5, "memory": 14495514624, "disk": 86973087744},
    "allocated": {"cpu": 1.25, "memory": 1073741824, "disk": 53687091200},
    "available": {"cpu": 2.25, "memory": 13421772800, "disk": 33285996544},
}
CLUSTER_STATUS = {
    "id": "3f0c7a52-0d7e-4c1f-9b59-6a3c1a1e9d10", "name": "prod", "revision": 42, "leader_id": "00000000000000a1",
    "voter_ids": ["00000000000000a1", "00000000000000a2", "00000000000000a3"], "quorum_available": True,
    "machine_count": 5, "app_count": 12, "pod_count": 40,
}
METRICS = {"timestamp": 1765275243000, "cpu_usage": 1.25, "memory_usage": 734003200, "custom": {"queue_depth": 12.0}}
LOG_LINE = {
    "timestamp": 1765275243000, "app_id": "api", "pod_id": "api:0:4711", "stream": "stdout",
    "message": "listening on :8080",
}
CHECK_OK = {"ok": True, "message": None}
CHECK_FAIL = {"ok": False, "message": "authentication failed for ghcr.io"}
APP_STATUS = {
    "app_id": "api", "revision": 17, "generation": 4, "desired_pods": 3, "ready_pods": 2, "running_pods": 3,
    "pending_pods": 0, "stopped": False, "state": "rolling_out", "message": None,
}
POD = {
    "id": "api:0:4711", "app_id": "api", "kind": "app", "machine_id": "00000000000000a1", "generation": 4,
    "image": "ghcr.io/acme/api@sha256:" + "ab" * 32, "status": "ready", "ready": True, "addresses": ["100.64.3.9"],
    "created_at": 1765275243000, "message": None, "cpu_usage": 0.12, "memory_usage": 52428800,
}
MACHINE = {
    "id": "00000000000000a1", "address": "10.0.1.5:7400", "role": "worker", "raft_role": None, "ingress": False,
    "zone": "eu-west-1a", "cloud": "aws", "instance_id": "i-0abc123", "instance_type": "t3.large",
    "labels": {"capacity_type": "spot"}, "architecture": "amd64", "daemon_version": "1.1.0", "status": "active",
    "idle_since": None, "last_seen": 1765275243000, "resources": RESOURCES,
}

# section 7.1, the weather-api example
APP_DOC: dict[str, Any] = {
    "id": "weather-api",
    "pod_spec": {
        "image": "ghcr.io/acme/weather:1.0.0", "port": 8080, "cpu": 0.5, "memory": 536870912, "max_cpu": None,
        "max_memory": None, "env": {"LOG_LEVEL": "info", "DB_PASSWORD": {"secret": "db-password"}},
        "command": None, "health": "/health", "metrics_port": 9100,
    },
    "scale": {
        "min": 1, "max": 100,
        "rules": [
            {"type": "cpu", "target": 70},
            {"type": "memory", "target": 80},
            {"type": "custom", "name": "queue_depth", "target": 100, "aggregation": "total", "source": "external",
             "max_age": 60000},
        ],
        "scale_up_cooldown": 30000, "scale_down_cooldown": 300000,
    },
    "routes": [{"domain": "weather.example.com", "path": "/", "https": True}],
    "volumes": {
        "/var/lib/data": {"name": "data", "type": "persistent", "size": 53687091200, "retain": True},
        "/tmp/scratch": {"name": "scratch", "type": "ephemeral", "size": None, "retain": True},
    },
    "labels": {"team": "weather"},
    "handlers": [
        {"event": "volume.*", "pod_spec": {
            "image": "ghcr.io/acme/infra:1.0", "port": 8080, "cpu": 0.1, "memory": 134217728, "max_cpu": None,
            "max_memory": None, "env": {}, "command": None, "health": None, "metrics_port": None}, "timeout": 300000},
    ],
}
REVISION = {
    "id": 17, "kind": "app", "resource_id": "weather-api", "created_at": 1765275243000, "spec": APP_DOC,
    "resolved_images": {"ghcr.io/acme/weather:1.0.0": "ghcr.io/acme/weather@sha256:" + "cd" * 32},
}
CONNECTION_DOC = {"source": "api", "target": "db", "protocol": "tcp", "bidirectional": False, "name": None}
CRON_DOC = {
    "cron_id": "nightly-report",
    "pod_spec": {"image": "ghcr.io/acme/report:2.1", "port": 8080, "cpu": 0.25, "memory": 268435456, "max_cpu": None,
                 "max_memory": None, "env": {}, "command": ["python", "report.py"], "health": None,
                 "metrics_port": None},
    "schedule": "0 3 * * *", "timezone": "Europe/Madrid", "app_id": "reports", "retries": 2, "timeout": 3600000,
    "labels": {"team": "data"},
}
WEBHOOK_DOC = {"name": "ops-slack", "url": "https://hooks.example.com/nca", "events": ["app.*", "capacity.needed"],
               "secret": {"secret": "ops-webhook-key"}}
PRICES_DOC = {"currency": "USD", "basis": "reserved+burst", "rules": [
    {"match": {"capacity_type": "spot"}, "cpu_core_hour": "0.012", "memory_gib_hour": "0.0016", "disk_gib_month": "0"},
    {"match": {}, "cpu_core_hour": "0.040", "memory_gib_hour": "0.0050", "disk_gib_month": "0.10"}]}
VOLUME_DOC = {"name": "pgdata", "type": "persistent", "size": 1073741824, "retain": True}
VOLUME_STATUS = {
    "volume_id": "v-3f9a0c1e5b7d2a46", "app_id": "postgres", "name": "pgdata", "slot": 0, "backing": "external",
    "external_id": "vol-0def456", "zone": "eu-west-1a", "machine_id": "00000000000000a1", "size_bytes": 1073741824,
    "state": "available", "message": None,
}
CRON_RUN = {
    "id": "r-0001f3", "cron_id": "nightly-report", "revision": 21, "attempt": 1, "state": "succeeded",
    "created_at": 1765275243000, "started_at": 1765275244000, "finished_at": 1765275290000, "exit_code": 0,
    "message": None, "usage": None,
}
DELIVERY = {"id": "ops-slack:1042", "event_id": 1042, "attempts": 2, "state": "delivered",
            "last_attempt_at": 1765275243000, "pod_id": None, "message": None}
USAGE_ROW = {
    "day": None, "group": {"app_id": "api", "label:team": "weather"}, "pod_ms": 1000, "cpu_reserved_core_ms": 2000,
    "cpu_used_core_ms": 3000, "cpu_burst_core_ms": 4000, "memory_reserved_mib_ms": 5000, "memory_used_mib_ms": 6000,
    "memory_burst_mib_ms": 7000, "disk_mib_ms": 9007199254740993, "complete": False,
}
COST_ROW = {"day": None, "group": {"app_id": "api"}, "currency": "USD", "cpu": "0.1", "memory": "0.2",
            "disk": "0.00", "total": "0.30", "complete": True}
SECRET = {"name": "db-password", "version": 3, "updated_at": 1765275243000}
REGISTRY = {"host": "ghcr.io", "username": "acme-bot", "updated_at": 1765275243000}
TOKEN_ADMIN = {"id": "4b1d0c9e7a21", "scope": "read", "value": "nca_v1.META.SECRET-VALUE-0001", "bootstrap": None,
               "expires_at": None, "uses_left": None}
TOKEN_JOIN = {"id": "4b1d0c9e7a22", "scope": "join-as-worker", "value": "ncaj_JOIN-VALUE-0002",
              "bootstrap": "#!/bin/sh\necho join ncaj_JOIN-VALUE-0002\n", "expires_at": 1765276143000, "uses_left": 3}
TOKEN_LISTED = {"id": "4b1d0c9e7a21", "scope": "read", "value": None, "bootstrap": None, "expires_at": None,
                "uses_left": None}
# section 10.1
DEPLOYMENT = {
    "id": "d-1042", "kind": "app", "resource_id": "api", "app_id": "api", "revision": 17, "action": "updated",
    "changes": [
        {"action": "update", "kind": "app", "resource_id": "api", "requires_rollout": True,
         "diff": {"pod_spec.image": {"before": "ghcr.io/acme/api:1.0", "after": "ghcr.io/acme/api:1.1"},
                  "resolved_images[\"ghcr.io/acme/api:1.1\"]": {"before": None, "after": "ghcr.io/acme/api@sha256:" + "ab" * 32},
                  "pod_spec.env[\"LOG_LEVEL\"]": {"before": "sha256:5e8848a1c1f2", "after": "sha256:9b74c9897bac"}}},
        {"action": "create", "kind": "route", "resource_id": "api.example.com/", "requires_rollout": False,
         "diff": {"routes[0]": {"before": None, "after": {"domain": "api.example.com", "path": "/", "https": True}}}},
    ],
}
DEPLOYMENT_NOOP = {"id": "d-1043", "kind": "app", "resource_id": "api", "app_id": "api", "revision": 17,
                   "action": "unchanged", "changes": []}
DEPLOYMENT_STATUS = {"deployment_id": "d-1042", "revision": 17, "state": "rolling_out", "apps": [APP_STATUS],
                     "message": None}


def page(*items: Any, token: str | None = None) -> dict[str, Any]:
    """The list envelope of section 1."""
    return {"items": list(items), "next_page_token": token}


def _dep(kind: str, resource: str, action: str = "created") -> dict[str, Any]:
    return {"id": "d-2000", "kind": kind, "resource_id": resource, "app_id": resource if kind == "app" else None,
            "revision": 43, "action": action, "changes": []}


# (method, path regex) -> body; the first match wins. Used by the README programs and by tests that
# only need "a valid answer".
_CATALOGUE: list[tuple[str, str, Any]] = [
    ("GET", r"/v2/cluster/status", CLUSTER_STATUS),
    ("GET", r"/v2/cluster/resources", RESOURCES),
    ("GET", r"/v2/cluster/metrics", METRICS),
    ("POST", r"/v2/apps:deploy", _dep("batch", "api,db,web")),
    ("GET", r"/v2/deployments/[^/]+", {"deployment_id": "d-2000", "revision": 43, "state": "ready",
                                        "apps": [], "message": None}),
    ("GET", r"/v2/apps", page(APP_DOC)),
    ("PUT", r"/v2/apps/[^/:]+", _dep("app", "weather-api")),
    ("DELETE", r"/v2/apps/[^/:]+", {"revision": 44, "removed": True}),
    ("POST", r"/v2/apps/[^/:]+:(start|stop)", {}),
    ("POST", r"/v2/apps/[^/:]+:(restart|rollback)", _dep("app", "api", "restarted")),
    ("GET", r"/v2/apps/[^/]+/status", APP_STATUS),
    ("GET", r"/v2/apps/[^/]+/metrics", METRICS),
    ("GET", r"/v2/apps/[^/]+/pods", page(POD)),
    ("GET", r"/v2/apps/[^/]+/history", page(REVISION)),
    ("GET", r"/v2/apps/[^/]+/deliveries", page(DELIVERY)),
    ("GET", r"/v2/apps/[^/]+/volumes/[^/]+/status", page(VOLUME_STATUS)),
    ("GET", r"/v2/apps/[^/]+/volumes/[^/]+", {"app_id": "postgres", "path": "/data", "volume": VOLUME_DOC}),
    ("GET", r"/v2/apps/[^/:]+", APP_DOC),
    ("POST", r"/v2/images:resolve", {"image": "ghcr.io/acme/weather@sha256:" + "cd" * 32, "architectures": ["amd64"]}),
    ("GET", r"/v2/machines", page(MACHINE)),
    ("GET", r"/v2/machines/[^/]+/resources", RESOURCES),
    ("GET", r"/v2/machines/[^/]+/metrics", METRICS),
    ("GET", r"/v2/machines/[^/]+/pods", page(POD)),
    ("GET", r"/v2/machines/[^/]+/drain", {"machine_id": "00000000000000a2", "state": "completed", "deadline": None,
                                           "message": None}),
    ("GET", r"/v2/machines/[^/]+", MACHINE),
    ("POST", r"/v2/machines:invite", TOKEN_JOIN),
    ("POST", r"/v2/machines/[^/]+:label", MACHINE),
    ("POST", r"/v2/machines/[^/]+:drain", {"machine_id": "00000000000000a2", "state": "running",
                                            "deadline": 1765275843000}),
    ("DELETE", r"/v2/machines/[^/]+", {"removed": True}),
    ("GET", r"/v2/volumes", page({"app_id": "postgres", "path": "/data", "volume": VOLUME_DOC})),
    ("POST", r"/v2/volumes/[^/]+:(ready|detached|resized|deleted|failed)", {"applied": True}),
    ("POST", r"/v2/tokens", TOKEN_ADMIN),
    ("POST", r"/v2/tokens/[^/]+:confirm", {"id": "4b1d0c9e7a21", "active": True}),
    ("GET", r"/v2/tokens", page(TOKEN_LISTED)),
    ("DELETE", r"/v2/tokens/[^/]+", {"revoked": True}),
    ("GET", r"/v2/secrets", page(SECRET)),
    ("GET", r"/v2/secrets/[^/]+", SECRET),
    ("PUT", r"/v2/secrets/[^/]+", SECRET),
    ("POST", r"/v2/secrets/[^/:]+:rotate", SECRET),
    ("DELETE", r"/v2/secrets/[^/]+", {"removed": True}),
    ("GET", r"/v2/registries", page(REGISTRY)),
    ("GET", r"/v2/registries/[^/]+", REGISTRY),
    ("PUT", r"/v2/registries/[^/]+", REGISTRY),
    ("DELETE", r"/v2/registries/[^/]+", {"removed": True}),
    ("POST", r"/v2/registries/[^/]+:test", CHECK_OK),
    ("GET", r"/v2/connections", page(CONNECTION_DOC)),
    ("GET", r"/v2/connections/[^/]+", CONNECTION_DOC),
    ("PUT", r"/v2/connections/[^/]+", _dep("connection", "web->api/tcp")),
    ("DELETE", r"/v2/connections/[^/]+", {"revision": 44, "removed": True}),
    ("GET", r"/v2/crons", page(CRON_DOC)),
    ("GET", r"/v2/crons/[^/]+", CRON_DOC),
    ("PUT", r"/v2/crons/[^/]+", _dep("cron", "migrate")),
    ("DELETE", r"/v2/crons/[^/]+", {"revision": 44, "removed": True}),
    ("POST", r"/v2/crons/[^/]+:(pause|resume)", {}),
    ("POST", r"/v2/crons/[^/]+/runs", CRON_RUN),
    ("GET", r"/v2/runs", page(CRON_RUN)),
    ("GET", r"/v2/runs/[^/]+", CRON_RUN),
    ("POST", r"/v2/runs/[^/]+:cancel", CRON_RUN),
    ("GET", r"/v2/webhooks", page(WEBHOOK_DOC)),
    ("GET", r"/v2/webhooks/[^/]+/deliveries", page(DELIVERY)),
    ("GET", r"/v2/webhooks/[^/]+", WEBHOOK_DOC),
    ("PUT", r"/v2/webhooks/[^/]+", _dep("webhook", "ops-slack")),
    ("DELETE", r"/v2/webhooks/[^/]+", {"revision": 44, "removed": True}),
    ("POST", r"/v2/webhooks/[^/]+:test", CHECK_OK),
    ("GET", r"/v2/usage", page(USAGE_ROW)),
    ("POST", r"/v2/usage:costs", page(COST_ROW)),
    ("GET", r"/v2/prices", PRICES_DOC),
    ("PUT", r"/v2/prices", _dep("prices", "prices")),
    ("DELETE", r"/v2/prices", {"revision": 44, "removed": True}),
]


def catalogue(request: Any) -> Any:
    """The example answer for ``request`` (a ``support.Request``), or ``None`` for an unknown route.
    NDJSON routes (logs, events) are not answered here."""
    for method, pattern, body in _CATALOGUE:
        if request.method == method and re.fullmatch(pattern, request.path):
            return copy.deepcopy(body)
    return None


def dumps(value: Any) -> bytes:
    return json.dumps(value).encode("utf-8")
