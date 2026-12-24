"""API v3 example responses hand-written independently of the SDK."""

from __future__ import annotations

from typing import Any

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
    "voter_addresses": {f"00000000000000a{i}": f"127.0.0.{i}:7400" for i in range(1, 4)},
    "machine_count": 5, "app_count": 12, "pod_count": 40,
}
METRICS = {"timestamp": 1765275243000, "cpu_usage": 1.25, "memory_usage": 734003200, "custom": {"queue_depth": 12.0}}
LOG_LINE = {
    "timestamp": 1765275243000, "app_id": "api", "pod_id": "api:0:4711", "stream": "stdout",
    "message": "listening on :8080",
}
POD = {
    "id": "api:0:4711", "app_id": "api", "kind": "app", "machine_id": "00000000000000a1", "generation": 4,
    "image": "ghcr.io/acme/api@sha256:" + "ab" * 32, "status": "ready", "ready": True, "addresses": ["100.64.3.9"],
    "created_at": 1765275243000, "message": None, "cpu_usage": 0.12, "memory_usage": 52428800,
}
SECRET = {"name": "db-password", "version": 3, "updated_at": 1765275243000}
TOKEN_ADMIN = {"id": "4b1d0c9e7a21", "scope": "read", "value": "nca_v1.META.SECRET-VALUE-0001", "bootstrap": None,
               "expires_at": None, "uses_left": None}
TOKEN_LISTED = {"id": "4b1d0c9e7a21", "scope": "read", "value": None, "bootstrap": None, "expires_at": None,
                "uses_left": None}


def page(*items: Any, token: str | None = None) -> dict[str, Any]:
    """The list envelope of section 1."""
    return {"items": list(items), "next_page_token": token}
