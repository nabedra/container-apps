"""The list calls of the Python SDK and a wire item for each, shared by the scripted and the live check.

``found(cluster)`` finds the list calls by introspection: every public method of the cluster's collections whose
source follows pages (``paginate(``, ``iter_pages(`` or ``next_page_token``). ``CALLS`` says how to call each of them,
which request it sends, and how to generate item ``i`` of its answer. The scripted check refuses to run when the
introspected set and the table differ.
"""

from __future__ import annotations

import datetime as dt
import inspect
from dataclasses import dataclass
from typing import Any, Callable

MS = 1765275243000
DAY1, DAY2 = dt.date(2026, 12, 1), dt.date(2026, 12, 9)
APP, MACHINE, HOOK = "web", "00000000000000a1", "hook"


@dataclass
class Call:
    name: str  # "secrets.list"
    path: str  # the request path (query ignored)
    method: str  # GET, or POST for usage.costs
    invoke: Callable[..., list]  # invoke(cluster, **kw)
    item: Callable[[int, Any], dict]  # item(i, nca): wire item i
    key_wire: Callable[[dict], Any]  # the identity of a wire item
    key_obj: Callable[[Any], Any]  # the identity of the parsed item
    takes_limit: bool = False  # the method has a ``limit=`` parameter


def _app(i, nca):
    return nca.App(f"a{i:05d}", image="busybox").to_dict() | {"version": 1}


def _job(i, nca):
    return nca.Job(f"j{i:05d}", image="busybox").to_dict() | {"version": 1, "paused": False, "incarnation": 1}


def _hook(i, nca):
    return nca.Webhook(f"h{i:05d}", url="https://hooks.example.com/nca", events=["app.*"],
                       secret=nca.Secret("hook-key")).to_dict() | {"version": 1}


RESOURCES = {"capacity": {"cpu": 2.0, "memory": 3221225472, "disk": 53687091200},
             "allocatable": {"cpu": 2.0, "memory": 3221225472, "disk": 53687091200},
             "allocated": {"cpu": 0.0, "memory": 0, "disk": 0},
             "available": {"cpu": 2.0, "memory": 3221225472, "disk": 53687091200}}


def _machine(i, nca):
    return {"id": f"{i:016x}", "address": f"10.0.{i // 250}.{i % 250}:7400", "role": "worker", "raft_role": None,
            "ingress": False, "zone": None, "cloud": None, "instance_id": None, "instance_type": None, "labels": {},
            "architecture": "amd64", "daemon_version": "1.2.2", "state": "active", "idle_since": None,
            "last_seen": MS, "resources": RESOURCES}


def _pod(i, nca):
    return {"id": f"{APP}:{i}:1", "app_id": APP, "slot": i, "job_id": None, "run_id": None, "reserved_cpu": 0.25,
            "max_cpu": 0.25, "reserved_memory": 268435456, "max_memory": 268435456, "machine_id": MACHINE,
            "generation": 1, "image": "busybox", "state": "running", "ready": True, "addresses": ["100.64.0.1"],
            "created_at": MS, "message": None, "cpu_usage": None, "memory_usage": None}


def _source(i, nca):
    return {"kind": "app", "id": f"s{i:05d}", "protocol": "tcp"}


def _revision(i, nca):
    return {"id": 100000 - i, "kind": "app", "resource_id": APP, "created_at": MS,
            "spec": {"id": APP, "image": "busybox"}, "resolved_images": {}}


def _secret(i, nca):
    return {"name": f"s{i:05d}", "version": 1, "updated_at": MS}


def _cert(i, nca):
    return {"id": f"{i:012x}", "domains": [f"d{i}.example.com"], "issuer": "CN=test", "key_type": "ecdsa-p256",
            "not_before": MS, "expires_at": MS + 86400000, "created_at": MS, "routes": []}


def _delivery(i, nca):
    return {"id": f"{HOOK}:{100000 - i}", "event_id": 100000 - i, "attempts": 1, "state": "delivered",
            "last_attempt_at": MS, "message": None}


def _volume(i, nca):
    return {"volume_id": f"v{i:05d}", "app_id": APP, "name": "data", "slot": i, "backing": "local", "external_id": None,
            "zone": None, "machine_id": MACHINE, "size_bytes": 1073741824, "state": "available", "message": None}


def _usage(i, nca):
    return {"day": None, "group": {"app_id": f"a{i:05d}"}, "pod_ms": 1000, "cpu_reserved_core_ms": 1,
            "cpu_used_core_ms": 1, "cpu_burst_core_ms": 1, "memory_reserved_mib_ms": 1, "memory_used_mib_ms": 1,
            "memory_burst_mib_ms": 1, "disk_mib_ms": 1, "complete": True}


def _cost(i, nca):
    return {"day": None, "group": {"app_id": f"a{i:05d}"}, "currency": "USD", "cpu": "0.1", "memory": "0.2",
            "disk": "0.00", "total": "0.30", "complete": True}


def _token(i, nca):
    return {"id": f"t{i:011x}", "scope": "read", "value": None, "bootstrap": None, "expires_at": None,
            "uses_left": None, "workloads": []}


def _run(i, nca):
    return {"id": f"r-{100000 - i:08x}", "job_id": "nightly", "trigger": "manual", "job_incarnation": 1,
            "image": "busybox", "event_id": None, "scheduled_at": None, "attempts": [], "reason": None, "revision": 1,
            "attempt": 1, "state": "pending", "created_at": MS + i, "started_at": None, "finished_at": None,
            "exit_code": None, "message": None, "usage": None}


def _k(field):
    return lambda wire: wire[field]


def _attr(field):
    return lambda obj: getattr(obj, field)


def _group(wire):
    return wire["group"]["app_id"]


CALLS: list[Call] = [
    Call("secrets.list", "/v3/secrets", "GET", lambda c, **kw: c.secrets.list(), _secret, _k("name"), _attr("id")),
    Call("certificates.list", "/v3/certificates", "GET", lambda c, **kw: c.certificates.list(), _cert, _k("id"), _attr("id")),
    Call("webhooks.list", "/v3/webhooks", "GET", lambda c, **kw: c.webhooks.list(), _hook, _k("id"), _attr("id")),
    Call("webhooks.deliveries", f"/v3/webhooks/{HOOK}/deliveries", "GET", lambda c, **kw: c.webhooks.deliveries(HOOK, **kw),
         _delivery, _k("id"), _attr("id"), takes_limit=True),
    Call("volumes.list", "/v3/volumes", "GET", lambda c, **kw: c.volumes.list(), _volume, _k("volume_id"), _attr("id")),
    Call("machines.list", "/v3/machines", "GET", lambda c, **kw: c.machines.list(), _machine, _k("id"), _attr("id")),
    Call("machines.pods", f"/v3/machines/{MACHINE}/pods", "GET", lambda c, **kw: c.machines.pods(MACHINE), _pod,
         _k("id"), _attr("id")),
    Call("apps.list", "/v3/apps", "GET", lambda c, **kw: c.apps.list(), _app, _k("id"), _attr("id")),
    Call("apps.pods", f"/v3/apps/{APP}/pods", "GET", lambda c, **kw: c.apps.pods(APP), _pod, _k("id"), _attr("id")),
    Call("apps.sources", f"/v3/apps/{APP}/sources", "GET", lambda c, **kw: c.apps.sources(APP), _source, _k("id"),
         _attr("id")),
    Call("apps.history", f"/v3/apps/{APP}/history", "GET", lambda c, **kw: c.apps.history(APP, **kw), _revision,
         _k("id"), _attr("id"), takes_limit=True),
    Call("usage.query", "/v3/usage", "GET", lambda c, **kw: c.usage.query(DAY1, DAY2), _usage, _group,
         lambda o: o.group["app_id"]),
    Call("usage.costs", "/v3/usage:costs", "POST", lambda c, **kw: c.usage.costs(DAY1, DAY2), _cost, _group,
         lambda o: o.group["app_id"]),
    Call("tokens.list", "/v3/tokens", "GET", lambda c, **kw: c.tokens.list(), _token, _k("id"), _attr("id")),
    Call("jobs.list", "/v3/jobs", "GET", lambda c, **kw: c.jobs.list(), _job, _k("id"), _attr("id")),
    Call("jobs.runs.list", "/v3/runs", "GET", lambda c, **kw: c.jobs.runs.list(**kw), _run, _k("id"), _attr("id"),
         takes_limit=True),
]
BY_NAME = {call.name: call for call in CALLS}


def found(cluster: Any) -> dict[str, dict]:
    """The list calls found by introspection: ``{"secrets.list": {"limit_parameter": bool}}``. A call is a public
    method of the cluster or of one of its collections whose source follows pages."""
    out: dict[str, dict] = {}

    def walk(prefix: str, obj: Any, depth: int) -> None:
        for name in sorted(dir(obj)):
            if name.startswith("_"):
                continue
            member = getattr(obj, name)
            label = f"{prefix}.{name}" if prefix else name
            if inspect.ismethod(member):
                try:
                    source = inspect.getsource(member)
                except (OSError, TypeError):
                    continue
                if "paginate(" in source or "iter_pages(" in source or "next_page_token" in source:
                    out[label] = {"limit_parameter": "limit" in inspect.signature(member).parameters}
            elif depth < 3 and not callable(member) and type(member).__module__.startswith("nabedra_container_apps"):
                walk(label, member, depth + 1)

    walk("", cluster, 0)
    return out
