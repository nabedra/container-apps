"""Status objects: read-only snapshots of what the server returned. Plan: SDK reference.

Each keeps the full answer in ``raw`` so nothing the server sends is lost, and exposes the
fields the reference names as attributes.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
import math
from typing import TYPE_CHECKING, Any, Dict, Iterator, List, Optional

from .errors import TransportError
if TYPE_CHECKING:
    from .specs import Blueprint

__all__ = [
    "Quantity",
    "ClusterStatus",
    "ClusterResources",
    "Change",
    "Plan",
    "Revision",
    "Event",
    "EventType",
    "Token",
    "MachineStatus",
    "CellStatus",
    "AppStatus",
    "PodStatus",
    "InstanceStatus",
    "VolumeStatus",
    "ExecResult",
    "Delivery",
    "CapacityRequest",
    "INSTANCE_STATES",
]

INSTANCE_STATES = (
    "Pending", "Scheduled", "PullingImage", "Starting", "Ready", "Running",
    "Draining", "Stopping", "Stopped", "Failed", "Unknown",
)


def _d(v: Any) -> Dict[str, Any]:
    return v if isinstance(v, dict) else {}


def _first(d: Dict[str, Any], *keys: str, default: Any = None) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return default


def _integer(value: Any, field: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise TransportError(f"invalid {field} in the server answer: expected an integer")
    return value


def _array(value: Any, field: str) -> List[Any]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise TransportError(f"invalid {field} in the server answer: expected a list")
    return value


class _SnapshotFields:
    """Keep JSON-shaped public fields detached from the held response."""

    __slots__ = ()

    def __getattribute__(self, name: str) -> Any:
        value = object.__getattribute__(self, name)
        if name in {"raw", "data", "diff", "voters", "changes"} and isinstance(value, (dict, list)):
            return deepcopy(value)
        return value


def _quantity_cpu(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TransportError("invalid cpu in the server answer: expected a number")
    try:
        cpu = float(value)
    except OverflowError:
        raise TransportError("invalid cpu in the server answer: outside number range") from None
    if not math.isfinite(cpu):
        raise TransportError("invalid cpu in the server answer: expected a finite number")
    return cpu


@dataclass(frozen=True)
class Quantity:
    """Resolved capacity: ``cpu`` in cores, ``memory`` and ``disk`` in bytes."""

    cpu: float = 0.0
    memory: int = 0
    disk: int = 0
    gpu: int = 0

    @classmethod
    def from_dict(cls, v: Any) -> "Quantity":
        d = _d(v)
        cpu = d.get("cpu")
        if cpu is None:
            cpu = _quantity_cpu(d.get("cpu_milli", 0)) / 1000.0
        return cls(
            cpu=_quantity_cpu(cpu),
            memory=_integer(_first(d, "memory_bytes", "memory", default=0), "memory"),
            disk=_integer(_first(d, "disk_bytes", "disk", default=0), "disk"),
            gpu=_integer(d.get("gpu", 0), "gpu"),
        )


@dataclass(frozen=True)
class ClusterStatus(_SnapshotFields):
    id: str
    name: str
    revision: int
    leader: Optional[str]
    voters: List[str]
    machines: int
    pods: int
    instances: int
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, v: Any) -> "ClusterStatus":
        d = _d(v)
        return cls(
            id=str(d.get("id", "")),
            name=str(d.get("name", "")),
            revision=_integer(d.get("revision", 0), "revision"),
            leader=d.get("leader"),
            voters=[str(x) for x in _array(d.get("voters"), "voters")],
            machines=_integer(d.get("machines", 0), "machines"),
            pods=_integer(d.get("pods", 0), "pods"),
            instances=_integer(d.get("instances", 0), "instances"),
            raw=d,
        )


@dataclass(frozen=True)
class ClusterResources(_SnapshotFields):
    capacity: Quantity
    allocatable: Quantity
    allocated: Quantity
    available: Quantity
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, v: Any) -> "ClusterResources":
        d = _d(v)
        return cls(
            capacity=Quantity.from_dict(d.get("capacity")),
            allocatable=Quantity.from_dict(d.get("allocatable")),
            allocated=Quantity.from_dict(d.get("allocated")),
            available=Quantity.from_dict(d.get("available")),
            raw=d,
        )


@dataclass(frozen=True)
class Change(_SnapshotFields):
    action: str  # "create" | "update" | "delete" | ...
    kind: str
    name: str
    diff: Any = None

    @classmethod
    def from_dict(cls, v: Any) -> "Change":
        d = _d(v)
        return cls(action=str(d.get("action", "")), kind=str(d.get("kind", "")),
                   name=str(d.get("name", "")), diff=d.get("diff"))


@dataclass(frozen=True)
class Plan(_SnapshotFields):
    changes: List[Change]
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def empty(self) -> bool:
        return len(self) == 0

    def __iter__(self) -> Iterator[Change]:
        return iter(self.changes)

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "changes"))

    @classmethod
    def from_dict(cls, v: Any) -> "Plan":
        if isinstance(v, list):
            return cls(changes=[Change.from_dict(c) for c in v], raw={"changes": v})
        d = _d(v)
        return cls(changes=[Change.from_dict(c) for c in _array(d.get("changes"), "changes")], raw=d)


@dataclass(frozen=True)
class Revision(_SnapshotFields):
    """A committed blueprint revision. ``created_at`` is Unix milliseconds."""

    revision: int
    created_at: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def id(self) -> int:
        return self.revision

    def __int__(self) -> int:
        return self.revision

    @property
    def blueprint(self) -> Optional[Blueprint]:
        """The revision's blueprint when the server included it (history entries)."""
        from .specs import Blueprint

        bp = object.__getattribute__(self, "raw").get("blueprint")
        if isinstance(bp, str):
            import json

            try:
                bp = json.loads(bp)
            except ValueError:
                return None
        return Blueprint.from_dict(bp) if isinstance(bp, dict) else None

    @classmethod
    def from_dict(cls, v: Any) -> "Revision":
        if isinstance(v, int) and not isinstance(v, bool):
            return cls(revision=v, raw={"revision": v})
        d = _d(v)
        if isinstance(d.get("response"), dict):  # a replayed idempotent write
            d = d["response"]
        rev = _first(d, "revision", "id", default=0)
        return cls(revision=_integer(rev, "revision"), created_at=d.get("created_at"), raw=d)


@dataclass(frozen=True)
class Event(_SnapshotFields):
    """A committed event. ``id`` and ``cursor`` are its sequence number; ``timestamp`` is Unix ms."""

    id: int
    type: str
    cluster_id: Optional[str]
    cell: Optional[str]
    timestamp: int
    data: Any
    cursor: int

    @classmethod
    def from_dict(cls, v: Any) -> "Event":
        d = _d(v)
        seq = _integer(_first(d, "seq", "id", "cursor", default=0), "event sequence")
        return cls(
            id=seq,
            type=str(_first(d, "type", "event_type", default="")),
            cluster_id=d.get("cluster_id"),
            cell=d.get("cell"),
            timestamp=_integer(_first(d, "ts", "timestamp", default=0), "event timestamp"),
            data=d.get("data"),
            cursor=_integer(d.get("cursor", seq), "event cursor"),
        )


_EVENT_TYPES = """
daemon: started ready failed stopping
machine: joined ready suspected lost cordoned drained idle left
cell: created degraded recovered drained deleted
app: created updated ready degraded stopped deleted
pod: scheduled started ready failed draining stopped
capacity: required requested available failed
volume: created attached detached failed deleted
job: started completed failed cancelled
blueprint: applied reconciled failed
route: created ready failed deleted
"""


class EventType:
    """One constant per ``"<scope>.<event>"``: ``EventType.MACHINE_READY == "machine.ready"``."""

    ALL: List[str] = []


for _line in _EVENT_TYPES.strip().splitlines():
    _scope, _names = _line.split(":")
    for _n in _names.split():
        _value = f"{_scope}.{_n}"
        setattr(EventType, f"{_scope}_{_n}".upper(), _value)
        EventType.ALL.append(_value)


@dataclass(frozen=True)
class Token(_SnapshotFields):
    """A token. ``token`` holds the secret only in the answer to ``create`` (shown once)."""

    id: str
    scope: str
    token: Optional[str] = field(default=None, repr=False)
    expires_at: Optional[int] = None
    uses_left: Optional[int] = None
    raw: Dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __str__(self) -> str:
        return self.id

    @classmethod
    def from_dict(cls, v: Any) -> "Token":
        d = _d(v)
        return cls(
            id=str(d.get("id", "")),
            scope=str(_first(d, "scope", "role", default="")),
            token=_first(d, "token", "secret"),
            expires_at=d.get("expires_at"),
            uses_left=d.get("uses_left"),
            raw=d,
        )


class _Snapshot(_SnapshotFields):
    """Read-only attribute view over a JSON object."""

    __slots__ = ("raw",)

    def __init__(self, raw: Any) -> None:
        object.__setattr__(self, "raw", _d(raw))

    def __getattr__(self, name: str) -> Any:
        raw = object.__getattribute__(self, "raw")
        if name in raw:
            return deepcopy(raw[name])
        raise AttributeError(name)

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def __delattr__(self, name: str) -> None:
        raise AttributeError(f"{type(self).__name__} is read-only")

    def get(self, key: str, default: Any = None) -> Any:
        raw = object.__getattribute__(self, "raw")
        return deepcopy(raw[key]) if key in raw else default

    def __eq__(self, other: object) -> bool:
        return (isinstance(other, _Snapshot) and type(self) is type(other)
                and object.__getattribute__(self, "raw") == object.__getattribute__(other, "raw"))

    def __repr__(self) -> str:
        return f"{type(self).__name__}({object.__getattribute__(self, 'raw')!r})"


class MachineStatus(_Snapshot):
    """``status`` is ``ready``, ``joining``, ``unreachable``, ``cordoned``, ``draining`` or ``leaving``."""

    __slots__ = ()

    @property
    def status(self) -> str:
        return machine_status_of(object.__getattribute__(self, "raw"))


class CellStatus(_Snapshot):
    __slots__ = ()


class AppStatus(_Snapshot):
    __slots__ = ()


class PodStatus(_Snapshot):
    __slots__ = ()


class InstanceStatus(_Snapshot):
    __slots__ = ()

    @property
    def status(self) -> str:
        return str(self.get("status", "Unknown"))


class VolumeStatus(_Snapshot):
    __slots__ = ()


class Delivery(_Snapshot):
    __slots__ = ()


class CapacityRequest(_Snapshot):
    __slots__ = ()


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.exit_code == 0

    @classmethod
    def from_dict(cls, v: Any) -> "ExecResult":
        d = _d(v)

        def text(x: Any) -> str:
            if isinstance(x, list):  # Vec<u8> serialised as numbers
                return bytes(int(b) & 0xFF for b in x).decode("utf-8", "replace")
            return "" if x is None else str(x)

        return cls(exit_code=int(d.get("exit_code", -1)), stdout=text(d.get("stdout")),
                   stderr=text(d.get("stderr")))


def machine_status_of(d: Dict[str, Any]) -> str:
    """The SDK's one-word machine status, from the server's own field or the record."""
    s = d.get("status")
    if isinstance(s, str) and s:
        return s
    if d.get("joined") is False:
        return "joining"
    if d.get("reachable") is False:
        return "unreachable"
    state = str(d.get("state", "active")).lower()
    return "ready" if state == "active" else state
