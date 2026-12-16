"""PYCOR-017: the attribute-to-wire-field table of every result class of the Python SDK, written from the documents
(not from ``sdk/python/src/nabedra_container_apps/status.py``) before the first run, and the rules that turn a wire value
into the value an attribute must carry.

Sources, by the abbreviation in the last column:
  V2   docs/api/v2.md, section 9 "Result DTOs" and 10 (still the DTO reference; v3.md says "keep the previous rules")
  V3   docs/api/v3.md (line numbers are those of the file at the head of this branch)
  PC   plans/1.2.0/cluster.md      PJ  plans/1.2.0/jobs.md      PS  plans/1.2.0/networking-and-storage.md
  NAME the documents name the datum but no wire field: the attribute name is taken as the wire name (an assumption of
       this check, listed in expectations.md; the live part shows the real daemon's field where a route is read)
The reading tables of the ledger (README of the backlog): `Pod.kind` is gone, `status` is `state` for pods and machines
("Pod and machine lifecycle use `state`", V3 line 83), crons are jobs (`CronRun` is `JobRun`), registries are gone
(`RegistryInfo` has no class), a handler delivery is gone (no `Delivery.pod_id`).

Every row is (attribute, wire field, kind, argument, source). The kinds:
  id / oid        server-issued identifier (string; o = nullable)        text / otext   free text (o = nullable)
  enum / oenum    state string, returned as given (argument: its documented values); stream: stdout or stderr
  int / oint      integer count, revision, generation                    big / obig     byte count or millisecond counter
  float / ofloat  number of cores (an int on the wire still reads as float)   bool       true or false
  time / otime    integer Unix ms -> timezone-aware UTC datetime         day / oday     "YYYY-MM-DD" -> date
  money           decimal string -> Decimal                               dur / odur     integer ms -> the largest exact unit string
  json / ojson    JSON object, unchanged                                  incarn         int, string or null
  texts           list of strings                                         optlist        list of strings, absent or null reads empty
  attempts        list of JSON objects, absent or null reads empty        tmap / otmap   string map (o: values may be null)
  nmap            name -> number                                          imgmap         name -> (name -> string)
  obj / oobj      a nested result object (argument: class)                objs           a list of nested result objects
"""

from __future__ import annotations

import datetime as dt
import json
from decimal import Decimal

EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
T0, T1 = 0, 1_700_000_000_123
BIG1, BIG2 = 2**53 + 1, 2**62

ENUMS = {
    "pod_state": ["pending", "pulling", "starting", "running", "ready", "draining", "stopped", "failed", "unknown"],  # V2 §9
    "machine_state": ["joining", "active", "suspect", "unreachable", "draining", "left"],  # V2 §9
    "machine_role": ["worker", "controller"],  # V2 §9
    "raft_role": ["leader", "follower", "learner"],  # V2 §9
    "volume_state": ["pending", "creating", "attaching", "available", "detaching", "detached", "resizing", "retained",
                     "deleting", "failed", "unknown"],  # V2 §9
    "volume_backing": ["local", "external"],  # V2 §9
    "run_state": ["pending", "running", "succeeded", "failed", "cancelled", "skipped"],  # V2 §9 + PJ line 41 (skip)
    "delivery_state": ["pending", "delivered", "failed"],  # V2 §9
    "deployment_state": ["pending", "rolling_out", "ready", "failed", "superseded", "stopped"],  # V2 §9
    "app_state": ["pending", "rolling_out", "ready", "failed", "stopped", "degraded"],  # V2 §9
    "token_scope": ["admin", "read", "infrastructure", "deploy", "join-as-worker", "join-as-controller"],  # V3 + V2 §9
    "change_action": ["create", "update", "remove"],  # V2 §10.1
    "deployment_action": ["created", "updated", "unchanged", "restarted"],  # V2 §10.1
    "source_kind": ["app", "job"],  # NAME (V3 line 36: connects_to entries name apps; sources list apps and jobs)
    "source_protocol": ["tcp", "udp"],  # V3 line 36
}

# class -> rows (attribute, wire field, kind, argument, source)
CLASSES: dict[str, list[tuple]] = {
    "Quantity": [
        ("cpu", "cpu", "float", None, "V2 §9; record: cpu as a float"),
        ("memory", "memory", "big", None, "V2 §9; record: bytes as int"),
        ("disk", "disk", "big", None, "V2 §9; record: bytes as int"),
    ],
    "ClusterResources": [
        ("capacity", "capacity", "obj", "Quantity", "V2 §9"),
        ("allocatable", "allocatable", "obj", "Quantity", "V2 §9"),
        ("allocated", "allocated", "obj", "Quantity", "V2 §9"),
        ("available", "available", "obj", "Quantity", "V2 §9"),
        ("responder_reserved", "responder_reserved", "oobj", "Quantity", "V3 line 91"),
        ("responder_allocated", "responder_allocated", "oobj", "Quantity", "V3 line 91"),
    ],
    "ClusterStatus": [
        ("id", "id", "id", None, "V2 §9"),
        ("name", "name", "text", None, "V2 §9"),
        ("revision", "revision", "int", None, "V2 §9"),
        ("leader_id", "leader_id", "oid", None, "V2 §9"),
        ("voter_ids", "voter_ids", "texts", None, "V2 §9"),
        ("quorum_available", "quorum_available", "bool", None, "V2 §9"),
        ("machine_count", "machine_count", "int", None, "V2 §9"),
        ("app_count", "app_count", "int", None, "V2 §9"),
        ("pod_count", "pod_count", "int", None, "V2 §9"),
    ],
    "Metrics": [
        ("timestamp", "timestamp", "time", None, "V2 §9; V3 line 79"),
        ("cpu_usage", "cpu_usage", "ofloat", None, "V2 §9"),
        ("memory_usage", "memory_usage", "obig", None, "V2 §9"),
        ("custom", "custom", "nmap", None, "V2 §9"),
    ],
    "Log": [
        ("timestamp", "timestamp", "otime", None, "V2 §9"),
        ("app_id", "app_id", "oid", None, "V2 §9"),
        ("pod_id", "pod_id", "oid", None, "V2 §9"),
        ("stream", "stream", "stream", None, "V2 §9 (stdout or stderr; no rule for another value)"),
        ("message", "message", "text", None, "V2 §9"),
        ("job_id", "job_id", "oid", None, "V3 line 83 (a pod has job_id and run_id)"),
        ("run_id", "run_id", "oid", None, "V3 line 83"),
        ("attempt", "attempt", "oint", None, "V3 line 59 (`/v3/runs/{id}/logs?attempt=1`) NAME"),
    ],
    "CheckResult": [
        ("ok", "ok", "bool", None, "V2 §9"),
        ("message", "message", "otext", None, "V2 §9"),
    ],
    "AppStatus": [
        ("id", "app_id", "id", None, "V2 §9 (wire `app_id`); PC line 127 (top-level resource `.id`)"),
        ("max_runtime", "max_runtime", "odur", None, "V3 line 83; V2 §1 Durations"),
        ("started_at", "started_at", "otime", None, "V3 line 83"),
        ("expires_at", "expires_at", "otime", None, "V3 line 83"),
        ("reason", "reason", "otext", None, "V3 line 83"),
        ("revision", "revision", "int", None, "V2 §9"),
        ("generation", "generation", "int", None, "V2 §9"),
        ("desired_pods", "desired_pods", "int", None, "V2 §9"),
        ("ready_pods", "ready_pods", "int", None, "V2 §9"),
        ("running_pods", "running_pods", "int", None, "V2 §9"),
        ("pending_pods", "pending_pods", "int", None, "V2 §9"),
        ("stopped", "stopped", "bool", None, "V2 §9"),
        ("state", "state", "enum", "app_state", "V2 §9"),
        ("message", "message", "otext", None, "V2 §9"),
    ],
    "Source": [
        ("kind", "kind", "enum", "source_kind", "NAME"),
        ("id", "id", "id", None, "NAME"),
        ("protocol", "protocol", "enum", "source_protocol", "NAME"),
    ],
    "Pod": [
        ("id", "id", "id", None, "V2 §9"),
        ("app_id", "app_id", "oid", None, "V3 line 83"),
        ("slot", "slot", "oint", None, "V3 line 83; PS line 28"),
        ("job_id", "job_id", "oid", None, "V3 line 83"),
        ("run_id", "run_id", "oid", None, "V3 line 83"),
        ("reserved_cpu", "reserved_cpu", "float", None, "PC line 57"),
        ("max_cpu", "max_cpu", "float", None, "PC line 57"),
        ("reserved_memory", "reserved_memory", "big", None, "PC line 57"),
        ("max_memory", "max_memory", "big", None, "PC line 57"),
        ("machine_id", "machine_id", "oid", None, "V2 §9"),
        ("generation", "generation", "int", None, "V2 §9"),
        ("image", "image", "text", None, "V2 §9"),
        ("state", "state", "enum", "pod_state", "V3 line 83; PC line 127 (wire `status` is `state`)"),
        ("ready", "ready", "bool", None, "V2 §9"),
        ("addresses", "addresses", "texts", None, "V2 §9"),
        ("created_at", "created_at", "time", None, "V2 §9"),
        ("message", "message", "otext", None, "V2 §9"),
        ("cpu_usage", "cpu_usage", "ofloat", None, "V2 §9"),
        ("memory_usage", "memory_usage", "obig", None, "V2 §9"),
    ],
    "Machine": [
        ("id", "id", "id", None, "V2 §9"),
        ("address", "address", "text", None, "V2 §9"),
        ("role", "role", "enum", "machine_role", "V2 §9"),
        ("raft_role", "raft_role", "oenum", "raft_role", "V2 §9"),
        ("ingress", "ingress", "bool", None, "V2 §9"),
        ("zone", "zone", "otext", None, "V2 §9"),
        ("cloud", "cloud", "otext", None, "V2 §9"),
        ("instance_id", "instance_id", "otext", None, "V2 §9"),
        ("instance_type", "instance_type", "otext", None, "V2 §9"),
        ("labels", "labels", "tmap", None, "V2 §9"),
        ("architecture", "architecture", "text", None, "V2 §9"),
        ("daemon_version", "daemon_version", "text", None, "V2 §9"),
        ("state", "state", "enum", "machine_state", "V3 line 83; PC line 127 (wire `status` is `state`)"),
        ("idle_since", "idle_since", "otime", None, "V2 §9"),
        ("last_seen", "last_seen", "otime", None, "V2 §9"),
        ("resources", "resources", "obj", "ClusterResources", "V2 §9"),
    ],
    "VolumeStatus": [
        ("id", "volume_id", "id", None, "V2 §9 (wire `volume_id`); PS line 65 (opaque ID)"),
        ("type", "type", "otext", None, "PS line 65 NAME"),
        ("app_incarnation", "app_incarnation", "incarn", None, "PS line 65 NAME"),
        ("request_id", "request_id", "oid", None, "PS line 89"),
        ("app_id", "app_id", "id", None, "V2 §9"),
        ("name", "name", "id", None, "V2 §9"),
        ("slot", "slot", "oint", None, "V2 §9"),
        ("backing", "backing", "enum", "volume_backing", "V2 §9"),
        ("external_id", "external_id", "otext", None, "V2 §9"),
        ("zone", "zone", "otext", None, "V2 §9"),
        ("machine_id", "machine_id", "oid", None, "V2 §9"),
        ("size_bytes", "size_bytes", "obig", None, "V2 §9"),
        ("state", "state", "enum", "volume_state", "V2 §9"),
        ("message", "message", "otext", None, "V2 §9"),
    ],
    "UsageRow": [
        ("day", "day", "oday", None, "V2 §9"),
        ("group", "group", "otmap", None, "V2 §9"),
        ("pod_ms", "pod_ms", "big", None, "V2 §9; record: millisecond counters"),
        ("cpu_reserved_core_ms", "cpu_reserved_core_ms", "big", None, "V2 §9"),
        ("cpu_used_core_ms", "cpu_used_core_ms", "big", None, "V2 §9"),
        ("cpu_burst_core_ms", "cpu_burst_core_ms", "big", None, "V2 §9"),
        ("memory_reserved_mib_ms", "memory_reserved_mib_ms", "big", None, "V2 §9"),
        ("memory_used_mib_ms", "memory_used_mib_ms", "big", None, "V2 §9"),
        ("memory_burst_mib_ms", "memory_burst_mib_ms", "big", None, "V2 §9"),
        ("disk_mib_ms", "disk_mib_ms", "big", None, "V2 §9"),
        ("complete", "complete", "bool", None, "V2 §9"),
    ],
    "CostRow": [
        ("day", "day", "oday", None, "V2 §9"),
        ("group", "group", "otmap", None, "V2 §9"),
        ("currency", "currency", "text", None, "V2 §9"),
        ("cpu", "cpu", "money", None, "V2 §9"),
        ("memory", "memory", "money", None, "V2 §9"),
        ("disk", "disk", "money", None, "V2 §9"),
        ("total", "total", "money", None, "V2 §9"),
        ("complete", "complete", "bool", None, "V2 §9"),
    ],
    "JobRun": [
        ("id", "id", "id", None, "V2 §9 (CronRun)"),
        ("job_id", "job_id", "id", None, "PC line 127 (`job_id` is a kept foreign key)"),
        ("trigger", "trigger", "text", None, "PJ line 43 NAME"),
        ("job_incarnation", "job_incarnation", "oint", None, "PJ line 41, 43 NAME"),
        ("image", "image", "otext", None, "PJ line 42 NAME (resolved image of the run)"),
        ("event_id", "event_id", "oint", None, "PJ line 43 NAME"),
        ("scheduled_at", "scheduled_at", "otime", None, "PJ line 43 NAME"),
        ("attempts", "attempts", "attempts", None, "PJ line 42, 43 NAME"),
        ("reason", "reason", "otext", None, "PJ line 41, 43 NAME"),
        ("revision", "revision", "int", None, "V2 §9 (CronRun)"),
        ("attempt", "attempt", "int", None, "V2 §9 (CronRun)"),
        ("state", "state", "enum", "run_state", "V2 §9"),
        ("created_at", "created_at", "time", None, "V2 §9"),
        ("started_at", "started_at", "otime", None, "V2 §9"),
        ("finished_at", "finished_at", "otime", None, "V2 §9"),
        ("exit_code", "exit_code", "oint", None, "V2 §9"),
        ("message", "message", "otext", None, "V2 §9"),
        ("usage", "usage", "oobj", "UsageRow", "V2 §9"),
    ],
    "Delivery": [
        ("id", "id", "id", None, "V2 §9"),
        ("event_id", "event_id", "int", None, "V2 §9"),
        ("attempts", "attempts", "int", None, "V2 §9"),
        ("state", "state", "enum", "delivery_state", "V2 §9"),
        ("last_attempt_at", "last_attempt_at", "otime", None, "V2 §9"),
        ("message", "message", "otext", None, "V2 §9"),
    ],
    "SecretInfo": [
        ("id", "name", "id", None, "V2 §9 (wire `name`); PC line 127 (top-level resource `.id`)"),
        ("version", "version", "int", None, "V2 §9"),
        ("updated_at", "updated_at", "time", None, "V2 §9"),
    ],
    "MachineScaleStatus": [
        ("min", "min", "int", None, "V3 line 316-326"),
        ("max", "max", "int", None, "V3 line 316-326"),
        ("workers", "workers", "int", None, "V3 line 316-326"),
        ("joining", "joining", "int", None, "V3 line 316-326"),
        ("version", "version", "oint", None, "V3 line 316-326"),
    ],
    "Certificate": [
        ("id", "id", "id", None, "V3 line 190-203"),
        ("domains", "domains", "texts", None, "V3 line 190-203"),
        ("issuer", "issuer", "text", None, "V3 line 190-203"),
        ("key_type", "key_type", "text", None, "V3 line 190-203"),
        ("not_before", "not_before", "time", None, "V3 line 190-203"),
        ("expires_at", "expires_at", "time", None, "V3 line 190-203"),
        ("created_at", "created_at", "time", None, "V3 line 190-203"),
        ("routes", "routes", "optlist", None, "V3 line 190-203"),
    ],
    "Token": [
        ("id", "id", "id", None, "V2 §9"),
        ("scope", "scope", "enum", "token_scope", "V2 §9; V3 line 75"),
        ("value", "value", "otext", None, "V2 §9"),
        ("bootstrap", "bootstrap", "otext", None, "V2 §9"),
        ("expires_at", "expires_at", "otime", None, "V2 §9"),
        ("uses_left", "uses_left", "oint", None, "V2 §9"),
        ("workloads", "workloads", "optlist", None, "V3 line 75"),
    ],
    "Revision": [
        ("id", "id", "int", None, "V2 §9"),
        ("kind", "kind", "text", None, "V2 §9"),
        ("resource_id", "resource_id", "id", None, "V2 §9"),
        ("created_at", "created_at", "time", None, "V2 §9"),
        ("spec", "spec", "json", None, "V2 §9"),
        ("resolved_images", "resolved_images", "tmap", None, "V2 §9"),
    ],
    "Change": [
        ("action", "action", "enum", "change_action", "V2 §10.1"),
        ("kind", "kind", "text", None, "V2 §10.1"),
        ("resource_id", "resource_id", "id", None, "V2 §10.1"),
        ("diff", "diff", "json", None, "V2 §10.1"),
        ("requires_rollout", "requires_rollout", "bool", None, "V2 §10.1"),
    ],
    "DeploymentStatus": [
        ("id", "deployment_id", "id", None, "V2 §10.2 (wire `deployment_id`); PC line 127"),
        ("revision", "revision", "int", None, "V2 §10.2"),
        ("state", "state", "enum", "deployment_state", "V2 §10.2"),
        ("apps", "apps", "objs", "AppStatus", "V2 §10.2"),
        ("message", "message", "otext", None, "V2 §10.2"),
    ],
    "Event": [
        ("id", "id", "int", None, "V2 §12.1"),
        ("cursor", "cursor", "int", None, "V2 §12.1 (equal to `id` on a real daemon; the scripted answer separates them)"),
        ("type", "type", "text", None, "V2 §12.1"),
        ("timestamp", "timestamp", "time", None, "V2 §12.1"),
        ("cluster_id", "cluster_id", "text", None, "V2 §12.1"),
        ("app_id", "app_id", "oid", None, "V2 §12.1"),
        ("machine_id", "machine_id", "oid", None, "V2 §12.1"),
        ("data", "data", "json", None, "V2 §12.1"),
        ("job_id", "job_id", "oid", None, "V3 line 83 NAME"),
        ("run_id", "run_id", "oid", None, "V3 line 83 NAME"),
    ],
    "Deployment": [
        ("id", "id", "id", None, "V2 §10.1; V3 line 25"),
        ("kind", "kind", "text", None, "V2 §10.1"),
        ("resource_id", "resource_id", "id", None, "V2 §10.1"),
        ("app_id", "app_id", "oid", None, "V2 §10.1"),
        ("revision", "revision", "int", None, "V2 §10.1; V3 line 25"),
        ("action", "action", "enum", "deployment_action", "V2 §10.1"),
        ("changes", "changes", "objs", "Change", "V2 §10.1; V3 line 25"),
    ],
    "Preview": [
        ("changes", "changes", "objs", "Change", "V3 line 25"),
        ("resolved_images", "resolved_images", "imgmap", None, "V3 line 25 (`resolved_images` by workload)"),
        ("review_token", "review_token", "text", None, "V3 line 25"),
    ],
}

NULLABLE = {"oid", "otext", "oint", "obig", "ofloat", "otime", "oday", "odur", "oenum", "oobj", "incarn", "otmap", "ojson"}
OPTLISTS = {"optlist", "attempts"}  # absent or null reads as an empty list
TIMES = {"time", "otime"}
BIGS = {"big", "obig"}
FLOATS = {"float", "ofloat"}
SCALARS_IDLIKE = {"id", "oid"}


def duration_text(ms: int) -> str:
    """V2 §1 Durations: the largest exact unit (d h m s ms) of an integer millisecond count."""
    for unit, size in (("d", 86_400_000), ("h", 3_600_000), ("m", 60_000), ("s", 1000), ("ms", 1)):
        if ms % size == 0:
            return f"{ms // size}{unit}"
    raise AssertionError(ms)


class Builder:
    """Builds the wire object of one class for a pass. ``n`` numbers every field, so every sentinel is distinct."""

    PASSES = ("A", "A2", "T0", "T1", "N", "X", "B1", "B2", "H", "F")
    DOC = {
        "A": "distinct sentinels, states unlisted",
        "A2": "distinct sentinels, states listed, event id equal to cursor",
        "T0": "as A, every timestamp 0",
        "T1": "as A, every timestamp 1700000000123",
        "N": "as A, every nullable field null",
        "X": "as A, every nullable field absent",
        "B1": "as A, every byte count and millisecond counter 2**53+1",
        "B2": "as A, every byte count and millisecond counter 2**62",
        "H": "as A, every flag inverted, durations 5m",
        "F": "as A, every core count an integer on the wire, durations 2h",
    }

    def __init__(self, pass_id: str):
        self.p = pass_id
        self.n = 0

    def wire(self, cls: str, path: str) -> dict:
        out: dict = {}
        for attr, name, kind, arg, _src in CLASSES[cls]:
            self.n += 1
            there = f"{path}.{attr}"
            present, value = self.value(kind, arg, there, cls, attr)
            if present:
                out[name] = value
        if cls == "Event" and self.p == "A2":
            out["cursor"] = out["id"]
        return out

    def value(self, kind: str, arg, path: str, cls: str, attr: str):
        p, n = self.p, self.n
        if kind in NULLABLE or kind in OPTLISTS:
            if p == "N":
                return True, None
            if p == "X":
                return False, None
        if kind in ("id", "oid"):
            return True, f"sntl.{path}"
        if kind in ("text", "otext"):
            return True, f"sntl text é {path}"
        if kind in ("enum", "oenum"):
            if p == "A2":
                values = ENUMS[arg]
                return True, values[n % len(values)]
            return True, f"unlisted.{path}"
        if kind == "stream":
            return True, ("stdout", "stderr")[n % 2]
        if kind in ("int", "oint"):
            return True, 10_000 + n
        if kind in BIGS:
            return True, BIG1 if p == "B1" else BIG2 if p == "B2" else BIG1 + 2 * n
        if kind in FLOATS:
            return True, (100 + n) if p == "F" else float(100 + n) + 0.375
        if kind == "bool":
            return True, p != "H"
        if kind in TIMES:
            if p == "T0":
                return True, T0
            if p == "T1":
                return True, T1
            return True, T1 + 86_400_123 * n
        if kind in ("day", "oday"):
            return True, (dt.date(2026, 1, 1) + dt.timedelta(days=n)).isoformat()
        if kind == "money":
            return True, f"{n}0123456789.0123456789"
        if kind in ("dur", "odur"):
            return True, 7_200_000 if p == "F" else 300_000 if p == "H" else 90_061_001 + n
        if kind in ("json", "ojson"):
            return True, {"sntl": path, "big": BIG1, "huge": BIG2, "list": [1, None, {"a": True}], "f": 1.5, "t": "é"}
        if kind == "incarn":
            return True, f"sntl.{path}" if p == "A2" else 40 + n
        if kind in ("texts", "optlist"):
            return True, [f"sntl.{path}.0", f"sntl.{path}.1"]
        if kind == "attempts":
            return True, [
                {"attempt": 1, "state": f"unlisted.{path}.1", "machine_id": f"sntl.{path}.m", "pod_id": None,
                 "created_at": T1 + n, "started_at": None, "pending_ms": BIG1, "finished_at": T0,
                 "message": f"sntl.{path}.msg", "exit_code": 137, "newer_field": {"x": 1}},
                {"attempt": 2, "state": "running", "machine_id": None, "pod_id": f"sntl.{path}.p",
                 "created_at": T1 + 2 * n, "started_at": T1 + 3 * n, "pending_ms": BIG2, "finished_at": None,
                 "message": None, "exit_code": None},
            ]
        if kind == "tmap":
            return True, {f"sntl.{path}.a": f"sntl text é {path}", "sntl.b": ""}
        if kind == "otmap":
            return True, {"app_id": f"sntl.{path}", "label:team": None}
        if kind == "nmap":
            return True, {"queue_depth": 12.5, f"sntl.{path}": float(100 + n) + 0.25}
        if kind == "imgmap":
            return True, {"app/a": {f"ghcr.io/a:{n}": f"ghcr.io/a@sha256:{n:064x}"}, "job/j": {}}
        if kind in ("obj", "oobj"):
            return True, self.wire(arg, path)
        if kind == "objs":
            return True, [self.wire(arg, f"{path}.0"), self.wire(arg, f"{path}.1")]
        raise AssertionError(kind)


def expected(kind: str, arg, present: bool, value):
    """What an attribute must carry for a wire value, from the table's rules alone. Returns ("none",), ("value", v) for a
    scalar to compare strictly, or a tag for a structure the checker walks."""
    if kind in NULLABLE and (not present or value is None):
        return ("none",)
    if kind in OPTLISTS and (not present or value is None):
        return ("list", [])
    if kind in TIMES or kind == "otime":
        return ("time", EPOCH + dt.timedelta(milliseconds=value))
    if kind in BIGS or kind in ("int", "oint"):
        return ("int", value)
    if kind in FLOATS:
        return ("float", float(value))
    if kind == "bool":
        return ("bool", value)
    if kind in ("day", "oday"):
        return ("day", dt.date.fromisoformat(value))
    if kind == "money":
        return ("money", Decimal(value))
    if kind in ("dur", "odur"):
        return ("str", duration_text(value))
    if kind in ("json", "ojson"):
        return ("json", value)
    if kind == "incarn":
        return ("int", value) if isinstance(value, int) else ("str", value)
    if kind in ("texts", "optlist", "attempts"):
        return ("list", value)
    if kind in ("tmap", "otmap", "nmap", "imgmap"):
        return ("json", value)
    if kind in ("obj", "oobj"):
        return ("obj", arg, value)
    if kind == "objs":
        return ("objs", arg, value)
    return ("str", value)  # id, text, enum, stream


def canon(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False)
